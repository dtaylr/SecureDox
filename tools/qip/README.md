# SecureDox QIP

QIP is an advisory, deterministic release-risk and coverage-intelligence engine. It analyzes an exact Git base/head pair, builds a lightweight reverse dependency graph, discovers repository tests, indexes repository evidence, and emits JSON/Markdown assessment artifacts. AI is disabled by default and cannot choose the final risk score.

## Local operation

From the repository root:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e 'tools/qip[dev]'
.venv/bin/qip doctor
.venv/bin/qip analyze --base origin/main --head HEAD --output-dir qip-report
.venv/bin/qip analyze --base origin/main --head HEAD --ai --output-dir qip-report-ai
```

`--ai` currently uses a deterministic mock provider for safe local evaluation. No provider credentials are read and mock output is explicitly marked in the report. A future live adapter must validate evidence before findings are accepted.

Artifacts are `assessment.json`, `assessment.md`, `selected-tests.json`, `evidence.json`, `metrics.json`, and a SHA-256 `artifact-manifest.json`. Runtime coverage can be supplied with repeated `--runtime-artifact` options. The default operating mode is advisory; this module does not reduce mandatory test execution or change branch protection.

For another repository, install the package, install TypeScript in that
repository when analyzing JS/TS files, copy `templates/qip.config.json`, and
run `qip analyze --repo <checkout> --base <sha> --head <sha> --config <config>`.
The config controls test patterns, evidence roots, and expected runtime
artifacts. Missing runtime artifacts are recorded as unavailable.

## Configuration and safety

Copy `qip.config.example.json` to `qip.config.json` for local validation. Repository content is treated as untrusted data. The engine performs no shell execution from model output and has no write access outside its output directory. Exact Git revisions and configuration version are recorded in the assessment.

## Verification

```bash
.venv/bin/python -m pytest tools/qip/tests -q
.venv/bin/qip evaluate
```
