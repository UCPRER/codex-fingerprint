# codex-fingerprint

Scan models available to your local Codex CLI subscription at each model's lowest supported reasoning effort and match their model fingerprints using [`lmfpd`](https://github.com/Ikaleio/lm-detector).

Can be run directly from the terminal or installed as an agent skill via [SKILL.md](./SKILL.md).

## Requirements

- Python 3.10+ (no external Python dependencies)
- Node.js 22+ and `npm`
- [Codex CLI](https://github.com/openai/codex) signed in with `codex login`

## Setup

Install the `lmfpd` detector dependency locally inside `.runtime/`:

```bash
npm install --prefix .runtime lmfpd@0.0.1795415879338 --no-audit --no-fund
```

## Usage

Run a scan across all discovered models and print the summary table to the terminal:

```bash
python scripts/audit.py
```

### Common Options

| Option | Description |
| --- | --- |
| `--visible-only` | Exclude hidden models from the scan |
| `--models MODEL ...` | Test specific model IDs from the discovered catalog |
| `--model-regex='REGEX'` | Filter models by regex (e.g. `--model-regex='-sol$'`) |
| `--list-only` | List discovered models and selected reasoning efforts without sampling |
| `--samples {3,6,9,12,18,36}` | Number of samples per model (default: `3`) |
| `--parallel {1,2,3}` | Per-model sampling concurrency; models run sequentially (default: `3`) |
| `--output DIR` | Save `report.md`, `report.json`, and sample artifacts to `DIR` (supports resuming interrupted runs) |
| `--retry-failed` | Retry failed or incomplete models while reusing completed results (with `--output`) |

Run `python scripts/audit.py --help` to see all available flags.

## Use as a Skill

Copy or symlink this repository into your agent skills directory (for example `~/.codex/skills/codex-fingerprint`), make sure `.runtime/` is installed, and invoke the `codex-fingerprint` skill.

## License

[MIT](./LICENSE) — powered by [`lmfpd`](https://www.npmjs.com/package/lmfpd) (MIT License).
