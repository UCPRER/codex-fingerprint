---
name: codex-fingerprint
description: Scan models available to the local Codex subscription at each model's lowest supported reasoning effort and print fingerprint matching results in the terminal.
metadata:
  short-description: Print Codex model fingerprints in the terminal
---

# Codex fingerprint scan

Use `scripts/audit.py` when the user wants to check or compare the fingerprints of models available through the local Codex subscription.

Requires Python 3.10+, Node.js 22+, npm, and the Codex CLI signed in with `codex login`. Install the detector dependency once from the skill directory:

```bash
npm install --prefix .runtime lmfpd@0.0.1795415879338 --no-audit --no-fund
```

Run the scan from the skill directory:

```bash
python scripts/audit.py
```

Useful options:

- `--visible-only`: exclude hidden models
- `--models MODEL ...`: test specific models
- `--model-regex='REGEX'`: filter models by regex (for example, `python scripts/audit.py --model-regex='-sol$'`)
- `--output DIR`: save reports and sample artifacts to a directory instead of only printing to the terminal

The script prints progress and a summary table containing the requested model, selected reasoning effort, valid sample count, top fingerprint candidate, confidence, and verdict. Results are ranked against the detector's bundled reference bank, so review the confidence and sample count when interpreting unmatched or unexpected entries.
