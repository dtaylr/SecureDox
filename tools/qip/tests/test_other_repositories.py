"""QIP must work on repositories other than SecureDox: binary files, non-ASCII
paths and non-UTF-8 text are normal there."""

import subprocess
from pathlib import Path

from qip import git
from qip.git import read_blobs
from qip.models import AnalysisRequest
from qip.pipeline import run


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.check_output(["git", *identity, *args], cwd=repo, text=True).strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "other"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "pay.py").write_text("def charge():\n    return 1\n")
    (repo / "test_pay.py").write_text("from pay import charge\n\ndef test_charge():\n    assert charge()\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    return repo


def test_binary_and_non_ascii_changes_are_analyzed(tmp_path):
    repo = _repo(tmp_path)
    (repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00def fake(")
    (repo / "latin1.py").write_bytes(b"# caf\xe9\ndef latin():\n    pass\n")
    (repo / "menú.py").write_text("def menu():\n    pass\n")
    (repo / "pay.py").write_text("def charge():\n    return 2\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "change")

    result = run(AnalysisRequest(repo=str(repo), base="HEAD~1", head="HEAD"))

    symbols = {f.path: {s.name for s in f.symbols} for f in result.change_set.files}
    assert symbols == {"logo.png": set(), "latin1.py": {"latin"}, "menú.py": {"menu"}, "pay.py": {"charge"}}
    assert result.selected_tests.identifiers == ["test_pay.py::test_charge"]


def test_read_blobs_skips_missing_and_binary_and_keeps_order(tmp_path):
    repo = _repo(tmp_path)
    (repo / "logo.png").write_bytes(b"\x89PNG\x00")
    (repo / "empty.py").write_text("")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "more")
    blobs = read_blobs(repo, "HEAD", ["pay.py", "no such file.py", "logo.png", "empty.py", "test_pay.py"])
    assert list(blobs) == ["pay.py", "empty.py", "test_pay.py"]
    assert blobs["pay.py"] == "def charge():\n    return 1\n"
    assert blobs["empty.py"] == ""


def test_process_count_does_not_grow_with_the_repository(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    calls = []
    for name in ("run", "check_output"):
        original = getattr(subprocess, name)
        monkeypatch.setattr(git.subprocess, name, lambda *a, _o=original, **k: calls.append(a) or _o(*a, **k))

    def processes(files: int) -> int:
        for i in range(files):
            (repo / f"mod_{files}_{i}.py").write_text(f"def f{i}():\n    pass\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", f"add {files}")
        calls.clear()
        run(AnalysisRequest(repo=str(repo), base="HEAD~1", head="HEAD"))
        return len(calls)

    assert processes(2) == processes(40)
