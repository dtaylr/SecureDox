# Runbook

1. Install with `pip install -e tools/qip`.
2. Run `qip doctor` and `qip validate-config`.
3. Analyze a pull request with `qip analyze --base <immutable-base> --head <immutable-head> --output-dir qip-report`.
4. Publish the five generated files as advisory artifacts.
5. If QIP fails, preserve the existing CI quality gates and report analysis as unavailable.

To roll back, remove the additive QIP workflow and stop consuming its artifacts. No branch protection or blocking policy is changed by this module.
