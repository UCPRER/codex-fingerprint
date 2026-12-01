#!/usr/bin/env python3
"""Audit official Codex subscription models with the unmodified lmfpd CLI.

Python 3.10+, Node 22+, Codex CLI with ChatGPT login. No Python dependencies.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
FPD_VERSION = "0.0.1795415879338"
EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
CONSOLE_ONLY = False


def now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def lowest_effort(model):
    supported = [x["reasoningEffort"] for x in model.get("supportedReasoningEfforts", [])
                 if isinstance(x, dict) and isinstance(x.get("reasoningEffort"), str)]
    for effort in EFFORT_ORDER:
        if effort in supported:
            return effort
    # New effort names have no known ordering: preserve server order rather than guess.
    return supported[0] if supported else model.get("defaultReasoningEffort") or "default"


def model_dir(model):
    slug = re.sub(r"[^a-zA-Z0-9_.-]+", "_", model).strip(".") or "model"
    return slug + "-" + hashlib.sha256(model.encode()).hexdigest()[:8]


def clean_environment():
    env = os.environ.copy()
    # Never inherit API credentials, routing, or effort settings into subscription requests.
    for name in ("API_KEY", "OPENAI_API_KEY", "BASE_URL", "MODEL", "REASONING_EFFORT"):
        env.pop(name, None)
    env.update(FPD_NO_UPDATE_CHECK="1", NO_COLOR="1", NODE_ENV="production")
    if any(env.get(k) for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")):
        # Node 24+ fetch otherwise ignores the proxy used by Codex/npm on this host.
        env.setdefault("NODE_USE_ENV_PROXY", "1")
    return env


def stop_process(p):
    if p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
            p.wait(timeout=5)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()


class CodexRPC:
    def __init__(self, executable="codex", timeout=90):
        self.timeout = timeout
        self.seq = 0
        self.messages = queue.Queue()
        self.p = subprocess.Popen(
            [executable, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", bufsize=1, start_new_session=True,
        )
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.call("initialize", {"clientInfo": {"name": "codex_fingerprint_audit", "version": "1.0.0"}})
            self.send({"method": "initialized"})
        except BaseException:
            self.close()
            raise

    def _read(self):
        for line in self.p.stdout:
            try:
                self.messages.put(json.loads(line))
            except ValueError:
                pass
        self.messages.put(None)

    def send(self, value):
        self.p.stdin.write(json.dumps(value) + "\n")
        self.p.stdin.flush()

    def call(self, method, params):
        self.seq += 1
        request_id = self.seq
        self.send({"id": request_id, "method": method, "params": params})
        end = time.monotonic() + self.timeout
        while True:
            try:
                value = self.messages.get(timeout=max(0.001, end - time.monotonic()))
            except queue.Empty:
                raise RuntimeError(f"Codex {method} 超时") from None
            if value is None:
                raise RuntimeError("Codex app-server 提前退出；请检查 Codex 登录及 CODEX_HOME 的写入权限")
            if value.get("id") == request_id:
                if "error" in value:
                    raise RuntimeError(f"Codex {method} 失败: {value['error'].get('message', 'RPC error')}")
                return value["result"]

    def close(self):
        stop_process(self.p)
        for stream in (self.p.stdin, self.p.stdout):
            if stream:
                stream.close()


def discover_models(rpc, include_hidden=True):
    # Keep model discovery and the fixed lmfpd subscription transport on the same provider.
    config = rpc.call("config/read", {"includeLayers": False}).get("config", {})
    provider = config.get("model_provider") or "openai"
    provider_config = (config.get("model_providers") or {}).get(provider) or {}
    if provider != "openai" or provider_config.get("base_url") or os.environ.get("OPENAI_BASE_URL"):
        raise RuntimeError("当前 Codex 使用自定义供应商/地址；codex-subscription 只支持官方订阅，不能混用两条渠道")
    result, seen, cursors = [], set(), set()
    cursor = None
    while True:
        params = {"limit": 100, "includeHidden": include_hidden}
        if cursor:
            params["cursor"] = cursor
        page = rpc.call("model/list", params)
        for model in page.get("data", []):
            name = model.get("model") or model.get("id")
            if name and name not in seen:
                seen.add(name)
                result.append({**model, "model": name, "selectedEffort": lowest_effort(model)})
        cursor = page.get("nextCursor")
        if not cursor:
            break
        if cursor in cursors:
            raise RuntimeError("model/list 返回重复分页游标")
        cursors.add(cursor)
    if not result:
        raise RuntimeError("Codex 没有返回模型")
    return result


def detector_command(value):
    if value:
        path = Path(value).expanduser().resolve()
    else:
        path = ROOT / ".runtime/node_modules/lmfpd/bin/fpd.js"
    if not path.is_file():
        raise RuntimeError(f"找不到 lmfpd: {path}；请按 SKILL.md 安装，或指定 --fpd-js")
    package = read_json(path.parent.parent / "package.json")
    bank_path = path.parent.parent / "data/unified_bank.json"
    if not bank_path.is_file():
        raise RuntimeError("lmfpd 安装中缺少 data/unified_bank.json")
    bank = read_json(bank_path)
    return ["node", str(path)], {"version": package.get("version"), "package": str(path.parent.parent),
                               "reference_sha256": bank.get("reference_sha256"),
                               "models": [m["id"] for m in bank["models"]]}


def run_cli(command, folder, stem, timeout):
    """Private logs, bounded process group, no shell interpolation or credential output."""
    with (folder / f"{stem}.stdout.log").open("w", encoding="utf-8") as out, \
         (folder / f"{stem}.stderr.log").open("w", encoding="utf-8") as err:
        p = subprocess.Popen(command, stdout=out, stderr=err, env=clean_environment(), start_new_session=True)
        try:
            return p.wait(timeout=timeout), False
        except subprocess.TimeoutExpired:
            stop_process(p)
            return p.returncode, True
        except BaseException:
            stop_process(p)
            raise


def parse_numbers(text):
    """Mirror lmfpd's longest run of 1..355 integers; letters split runs."""
    runs, current, previous = [], [], 0
    for match in re.finditer(r"[0-9]+", text):
        if current and any(c.isalpha() for c in text[previous:match.start()]):
            runs.append(current)
            current = []
        value = int(match[0])
        if 1 <= value <= 355:
            current.append(value)
        previous = match.end()
    runs.append(current)
    return max(runs, key=len)


def fingerprint(batch):
    rows, pooled = [], []
    for sample in batch.get("samples", []):
        values = parse_numbers(sample["text"])
        # Match relaxed offline scoring: excess numbers are clipped to expected_count.
        values = values[:sample["expected_count"]]
        pooled.extend(values)
        rows.append({"challenge_id": sample.get("challenge_id"), "condition": sample.get("condition"),
                     "response_model": sample.get("response_model"), "completion": sample.get("completion"),
                     "expected_count": sample["expected_count"], "parsed_count": len(values),
                     "text_sha256": hashlib.sha256(sample["text"].encode()).hexdigest(), "integers": values})
    counts = Counter(pooled)
    return {"schema": "codex-number-observations-v1", "description": "原始整数及描述性统计；不是检测器内部训练特征向量，也不是身份认证",
            "samples": rows, "integer_count": len(pooled), "value_counts_1_to_355": [counts[i] for i in range(1, 356)],
            "last_digit_counts": [sum(n % 10 == d for n in pooled) for d in range(10)],
            "most_common": counts.most_common(15)}


def classify(analysis, requested, bank_models):
    candidates = analysis.get("results", [])
    if not candidates:
        return "unscorable"
    if analysis.get("used_outputs", 0) < 3 or analysis.get("decision") == "partial":
        return "partial"
    if requested not in bank_models:
        return "not_in_reference"
    if analysis.get("probability") is None or analysis["probability"] < 0.75:
        return "low_confidence"
    return "same_label" if analysis.get("prediction") == requested else "different_label"


def scoring_input(batch):
    # A small fixed suite spreads requests over different reference environments.
    # Passing the batch directly to --input would split three answers into three
    # single-answer rankings. Explicit rounds preserve three observations per score.
    samples = batch.get("samples", [])
    return {"rounds": [{"outputs": [{"text": s["text"], "expected_count": s["expected_count"]} for s in samples[i:i+3]],
                        "samples": samples[i:i+3]} for i in range(0, len(samples), 3)]}


def audit_model(model, output, fpd, detector, args):
    name, effort = model["model"], model["selectedEffort"]
    folder = output / "models" / model_dir(name)
    folder.mkdir(parents=True, exist_ok=True)
    summary_path = folder / "summary.json"
    if summary_path.exists():
        previous = read_json(summary_path)
        if previous.get("scoring_revision") == 1 and (previous["status"] == "complete" or not args.retry_failed):
            print(f"  复用已有结果: {name}", flush=True)
            return previous
    row = {"model": name, "effort": effort, "hidden": bool(model.get("hidden")), "status": "running", "scoring_revision": 1,
           "started_at": now(), "directory": str(folder.relative_to(output)), "rounds": [], "errors": []}
    write_json(summary_path, row)
    try:
        write_json(folder / "model.json", model)
        batch_path = folder / "samples/result.json"
        if (folder / "samples/manifest.json").exists():
            manifest = read_json(folder / "samples/manifest.json")
            if manifest["request"]["reasoning_effort"] != ("" if effort == "default" else effort):
                raise RuntimeError("旧采样的推理强度与当前计划不一致，请使用新输出目录")
            command = fpd + ["sample", "--resume", str(folder / "samples"), "--max-attempts", str(args.max_attempts), "--json"]
        else:
            command = fpd + ["sample", "--channel", "codex-subscription", "--model", name, "--label", name,
                             "--family", "gpt", "--family-name", "GPT", "--response-model", name,
                             "--effort", effort, "--count", str(args.samples), "--parallel", str(args.parallel),
                             "--max-attempts", str(args.max_attempts), "--output-dir", str(folder / "samples"), "--json"]
        code, timed_out = run_cli(command, folder, "sample", args.model_timeout)
        row["sample_exit_code"] = code
        if timed_out:
            row["errors"].append("model_timeout")
        batch = read_json(batch_path) if batch_path.exists() else {"samples": []}
        row["sample_count"] = len(batch.get("samples", []))
        row["response_models"] = sorted({s["response_model"] for s in batch.get("samples", []) if s.get("response_model")})
        write_json(folder / "fingerprint.json", fingerprint(batch))
        attempts_path = folder / "samples/attempts.jsonl"
        if attempts_path.exists():
            attempts = [json.loads(line) for line in attempts_path.read_text().splitlines() if line.strip()]
            row["attempts"] = len(attempts)
            row["errors"].extend(str(a["error"]) for a in attempts if a.get("error"))
            row["observed_response_models"] = sorted({a["response_model"] for a in attempts if a.get("response_model")})
        if not row["sample_count"]:
            if not row["errors"]:
                row["errors"].append("没有有效样本，详情见 sample.stderr.log")
            row["status"], row["verdict"] = "failed", "request_failed"
        else:
            scoring_path = folder / "scoring-input.json"
            write_json(scoring_path, scoring_input(batch))
            code, timed_out = run_cli(fpd + ["--input", str(scoring_path), "--json"], folder, "detect", 120)
            if timed_out or code != 0:
                raise RuntimeError("离线评分失败，详情见 detect.stderr.log")
            detected = read_json(folder / "detect.stdout.log")
            write_json(folder / "detection.json", detected)
            for rnd in detected.get("rounds", []):
                analysis = rnd.get("analysis") or {}
                row["rounds"].append({"round": rnd.get("index"), "valid_samples": analysis.get("used_outputs", 0),
                                      "prediction": analysis.get("prediction"), "probability": analysis.get("probability"),
                                      "decision": analysis.get("decision"), "top3": analysis.get("results", [])[:3],
                                      "verdict": classify(analysis, name, set(detector["models"])), "error": rnd.get("error")})
            row["status"] = "complete" if row["sample_count"] == args.samples and code == 0 and row["sample_exit_code"] == 0 and not row["errors"] else "partial"
            row["verdict"] = row["rounds"][0]["verdict"] if len(row["rounds"]) == 1 else "multiple_rounds"
    except Exception as exc:
        row["status"], row["verdict"] = "failed", "request_failed"
        row["errors"].append(str(exc))
    row["finished_at"] = now()
    write_json(summary_path, row)
    return row


LABELS = {"same_label": "同名匹配", "different_label": "异名匹配（需复核）", "low_confidence": "低置信度",
          "not_in_reference": "参考库未收录", "partial": "样本不足", "unscorable": "无法评分", "request_failed": "请求失败"}


def report_rows(results):
    rows = []
    for result in results:
        for rnd in result.get("rounds") or [{}]:
            prob = rnd.get("probability")
            rows.append({"model": result["model"], "effort": result["effort"], "round": rnd.get("round", "—"),
                         "valid": f"{rnd.get('valid_samples', 0)}/3", "top1": rnd.get("prediction") or "—",
                         "confidence": f"{prob:.1%}" if prob is not None else "—",
                         "verdict": LABELS.get(rnd.get("verdict", result.get("verdict")), "—"),
                         "status": result["status"], "error": "; ".join(dict.fromkeys(result.get("errors", []))),
                         "top3": ", ".join(x["model"] for x in rnd.get("top3", []))})
    return rows


def write_reports(output, metadata, results, finished=False):
    document = {**metadata, "updated_at": now(), "finished": finished, "results": results}
    write_json(output / "report.json", document)
    rows = report_rows(results)
    headers = ["model", "effort", "round", "valid", "top1", "confidence", "verdict", "status", "error", "top3"]
    with (output / "report.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)
    lines = ["# Codex 模型指纹检测报告", "", f"更新时间（UTC）：{document['updated_at']}",
             f"lmfpd：{metadata['detector']['version']}；参考库模型数：{len(metadata['detector']['models'])}",
             f"渠道：codex-subscription；端点：{ENDPOINT}",
             f"采样计划：每模型 {metadata['samples_per_model']} 条；推理强度优先最低；隐藏模型包含在内：{metadata['include_hidden']}。", "",
             "结果是参考库内的相似度排名，不是身份认证；置信度不代表真实身份概率。未收录的模型不会被判为冒充。",
             "fingerprint.json 保存原始整数及描述性统计，并非检测器内部训练特征。原始回答在 samples/result.json。", "",
             "| 请求模型 | 推理强度 | 轮次 | 有效回答 | 首选 | 置信度 | 结论 |", "|---|---|---|---|---|---|---|"]
    for row in rows:
        lines.append("| " + " | ".join(str(row[k]).replace("|", "\\|").replace("\n", " ") for k in headers[:7]) + " |")
    errors = [r for r in results if r.get("errors")]
    if errors:
        lines += ["", "## 采样异常", ""]
        for r in errors:
            lines.append(f"- {r['model']}: " + "; ".join(dict.fromkeys(r["errors"])).replace("\n", " "))
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rows


def main(argv=None):
    global CONSOLE_ONLY
    argv = list(argv) if argv is not None else sys.argv[1:]
    if "--console-only" not in argv and "--output" not in argv:
        argv.append("--console-only")
    if "--console-only" in argv:
        CONSOLE_ONLY = True
        filtered = [arg for arg in argv if arg != "--console-only"]
        with tempfile.TemporaryDirectory(prefix="codex-fingerprint-") as temp_output:
            return main(filtered + ["--output", temp_output])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S"))
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--fpd-js", help="自定义 lmfpd/bin/fpd.js 路径")
    parser.add_argument("--visible-only", action="store_true", help="不包含隐藏模型")
    parser.add_argument("--models", nargs="+", help="仅测试指定模型，仍须存在于自动发现的目录中")
    parser.add_argument("--model-regex", help="按模型 ID 搜索正则表达式，例如 '-sol$'（用 --model-regex='-sol$' 传入）")
    parser.add_argument("--list-only", action="store_true", help="只发现模型，不调用模型生成")
    parser.add_argument("--samples", type=int, choices=(3, 6, 9, 12, 18, 36), default=3)
    parser.add_argument("--parallel", type=int, choices=(1, 2, 3), default=3, help="单个模型内部的采样并发，模型间串行")
    parser.add_argument("--max-attempts", type=int, choices=range(1, 21), default=2)
    parser.add_argument("--model-timeout", type=int, default=900)
    parser.add_argument("--retry-failed", action="store_true", help="重试失败/不完整模型；已完成模型仍复用")
    args = parser.parse_args(argv)
    try:
        model_regex = re.compile(args.model_regex) if args.model_regex is not None else None
    except re.error as exc:
        parser.error(f"--model-regex 无效：{exc}")
    os.umask(0o077)
    if args.model_timeout < 1:
        parser.error("--model-timeout 必须为正数")
    if not shutil.which(args.codex):
        parser.error("找不到 Codex CLI")
    output = args.output.expanduser().resolve()
    output.mkdir(parents=True, exist_ok=True)
    print("获取当前 Codex 模型目录…", flush=True)
    rpc = CodexRPC(args.codex)
    try:
        models = discover_models(rpc, not args.visible_only)
    finally:
        rpc.close()
    if args.models:
        missing = set(args.models) - {m["model"] for m in models}
        if missing:
            parser.error("模型目录中不存在: " + ", ".join(sorted(missing)))
        models = [m for m in models if m["model"] in args.models]
    if model_regex is not None:
        models = [m for m in models if model_regex.search(m["model"])]
        if not models:
            parser.error(f"没有模型符合筛选条件 --model-regex={args.model_regex!r}")
    # Freeze discovery for reproducible resumes; never silently mix runs/configurations.
    plan_path = output / "plan.json"
    plan = {"schema": "codex-fingerprint-plan-v1", "samples_per_model": args.samples,
            "include_hidden": not args.visible_only, "models": models, "endpoint": ENDPOINT,
            "model_regex": args.model_regex}
    if plan_path.exists():
        old = read_json(plan_path)
        old_keys = [(m["model"], m["selectedEffort"]) for m in old["models"]]
        new_keys = [(m["model"], m["selectedEffort"]) for m in models]
        if old_keys != new_keys or old["samples_per_model"] != args.samples:
            raise RuntimeError("模型目录/推理强度/样本数已改变，请选择新的 --output 目录")
    write_json(plan_path, plan)
    print(f"发现 {len(models)} 个模型：", flush=True)
    for m in models:
        print(f"  {m['model']:<24} effort={m['selectedEffort']}" + (" [hidden]" if m.get("hidden") else ""), flush=True)
    if args.list_only:
        print(f"模型计划：{plan_path}")
        return 0
    fpd, detector = detector_command(args.fpd_js)
    metadata = {"schema": "codex-fingerprint-report-v1", "started_at": now(), "endpoint": ENDPOINT,
                "samples_per_model": args.samples, "include_hidden": not args.visible_only,
                "model_catalog_count": len(models), "detector": detector, "model_regex": args.model_regex}
    existing = output / "report.json"
    if existing.exists() and read_json(existing)["detector"] != detector:
        raise RuntimeError("检测器版本或参考库已改变，请使用新的输出目录")
    results = []
    write_reports(output, metadata, results)
    try:
        for index, model in enumerate(models, 1):
            print(f"[{index}/{len(models)}] {model['model']} / {model['selectedEffort']}：采样并评分…", flush=True)
            result = audit_model(model, output, fpd, detector, args)
            results.append(result)
            write_reports(output, metadata, results)
            for row in report_rows([result]):
                print(f"  {row['valid']}  {row['top1']}  {row['confidence']}  {row['verdict']}  ({row['status']})", flush=True)
    except KeyboardInterrupt:
        write_reports(output, metadata, results)
        print(f"\n已中断并保存；用相同参数和 --output {output} 继续。", file=sys.stderr)
        return 130
    rows = write_reports(output, metadata, results, finished=True)
    print("\n请求模型\t推理强度\t有效回答\t指纹首选\t置信度\t结论")
    for row in rows:
        print("\t".join(str(row[k]) for k in ("model", "effort", "valid", "top1", "confidence", "verdict")))
    if not CONSOLE_ONLY:
        print(f"\n报告：{output / 'report.md'}", flush=True)
    return 0 if all(r["status"] == "complete" and all(x["verdict"] != "unscorable" for x in r["rounds"]) for r in results) else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(1)
