from pathlib import Path
import subprocess
import sys
import json

from qip.analysis import dependencies
from qip.models import AnalysisRequest
from qip.pipeline import run, write_report


ROOT = Path(__file__).parents[3]


def test_contracts_reject_unknown_fields():
    try:
        AnalysisRequest.model_validate({"unexpected": True})
    except Exception:
        return
    raise AssertionError("contract accepted an unknown field")


def test_dependency_graph_handles_repository():
    graph = dependencies(str(ROOT), ["apps/api/app/services/storage.py"])
    assert graph.nodes
    assert isinstance(graph.unresolved, list)


def test_end_to_end_report_is_bound_to_git_revision(tmp_path):
    result = run(AnalysisRequest(repo=str(ROOT), head="HEAD", output_dir=str(tmp_path)))
    assert result.head
    assert result.change_set.head == result.head
    out = write_report(result, str(tmp_path / "report"))
    assert (out / "assessment.json").exists()
    assert (out / "assessment.md").exists()
    assert (out / "selected-tests.json").exists()
    assert (out / "evidence.json").exists()
    assert (out / "metrics.json").exists()
    manifest = json.loads((out / "artifact-manifest.json").read_text())
    assert set(manifest["files"]) == {"assessment.json", "assessment.md", "evidence.json", "metrics.json", "selected-tests.json"}


def test_cli_doctor():
    proc = subprocess.run([sys.executable, "-m", "qip.cli", "doctor"], cwd=ROOT / "tools/qip", capture_output=True, text=True)
    assert proc.returncode == 0
    assert '"status": "ok"' in proc.stdout
