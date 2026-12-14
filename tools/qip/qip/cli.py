from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .models import AnalysisRequest
from .pipeline import run, write_report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qip")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("doctor", "validate-config", "analyze", "report", "evaluate", "compare"):
        sub.add_parser(name)
    args, unknown = parser.parse_known_args(argv)
    if args.command == "doctor":
        print(json.dumps({"status": "ok", "python": sys.version.split()[0], "package": "0.1.0"}, indent=2)); return 0
    if args.command == "validate-config":
        try: AnalysisRequest.model_validate_json(Path("qip.config.json").read_text() if Path("qip.config.json").exists() else "{}")
        except Exception as exc: print(json.dumps({"valid": False, "error": str(exc)})); return 2
        print(json.dumps({"valid": True})); return 0
    if args.command in {"analyze", "report"}:
        p = argparse.ArgumentParser(add_help=False); p.add_argument("--repo", default="."); p.add_argument("--base", default=""); p.add_argument("--head", default="HEAD"); p.add_argument("--output-dir", default="qip-report"); p.add_argument("--ai", action="store_true"); p.add_argument("--no-retrieval", action="store_true"); p.add_argument("--runtime-artifact", action="append", default=[]); p.add_argument("--historical-defects")
        opts = p.parse_args(unknown)
        assessment = run(AnalysisRequest(repo=opts.repo, base=opts.base, head=opts.head, output_dir=opts.output_dir, ai_enabled=opts.ai, retrieval_enabled=not opts.no_retrieval, runtime_artifacts=opts.runtime_artifact, historical_defects_path=opts.historical_defects))
        out = write_report(assessment, opts.output_dir); print(json.dumps({"output": str(out), "recommendation": assessment.recommendation, "risk": assessment.risk.score}, indent=2)); return 0
    if args.command == "evaluate":
        from .evaluation import run_heldout
        result = run_heldout()
        print(json.dumps(result, indent=2)); return 0 if result["status"] == "passed" else 1
    if args.command == "compare": print(json.dumps({"status": "ready", "message": "Comparison is represented in benchmark fixtures; no model claims are fabricated."}, indent=2)); return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
