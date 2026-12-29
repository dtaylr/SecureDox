"""Which file an import names. A missed one hides the impact of a change and
leaves its tests unselected."""

from pathlib import Path

import pytest

from qip.analysis import dependencies, discover_tests, neighbours
from qip.models import EvidenceRecord
from qip.retrieval import related

FILES = {
    "api/app/__init__.py": "",
    "api/app/main.py": "import json\nfrom app.services import outbox\nfrom app.models import User\n",
    "api/app/json.py": "",
    "api/app/services/__init__.py": "",
    "api/app/services/outbox.py": "from ..models.user import User\nfrom . import queue\n",
    "api/app/services/queue.py": "",
    "api/app/models/__init__.py": "from .user import User\n",
    "api/app/models/user.py": "",
    "api/tests/test_outbox.py": "def test_sends():\n    from app.services.outbox import send\n",
    "worker/app/__init__.py": "",
    "worker/app/main.py": "from app import settings\nfrom app.missing import nothing\n",
    "worker/app/settings.py": "",
    "scripts/run.py": "import helper\n",
    "scripts/helper.py": "",
    "scripts/broken.py": "from .gone import x\n",
}


@pytest.fixture
def repo(tmp_path):
    for name, text in FILES.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path


def imports(repo: Path, source: str) -> set[str]:
    return {edge.target for edge in dependencies(str(repo), []).edges if edge.source == source}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # A submodule, a package, and not app/json.py for the standard library.
        ("api/app/main", {"api/app/services/outbox", "api/app/models/__init__"}),
        ("api/app/services/outbox", {"api/app/models/user", "api/app/services/queue"}),
        ("api/app/models/__init__", {"api/app/models/user"}),
        # Two packages are called app: the nearest one is meant.
        ("worker/app/main", {"worker/app/settings"}),
        ("scripts/run", {"scripts/helper"}),
    ],
)
def test_an_import_resolves_to_its_file(repo, source, expected):
    assert imports(repo, source) == expected


def test_only_a_relative_import_that_leads_nowhere_is_unresolved(repo):
    assert dependencies(str(repo), []).unresolved == ["scripts/broken.py -> .gone.x"]


def test_a_change_selects_the_tests_that_reach_it_through_a_package(repo):
    graph = dependencies(str(repo), ["api/app/services/queue.py"])
    assert {"api/app/services/outbox", "api/app/main", "api/tests/test_outbox"} <= set(graph.impacted_components)
    _, mappings = discover_tests(str(repo), graph)
    assert {mapping.test_id for mapping in mappings} == {"api/tests/test_outbox.py::test_sends"}


def test_an_imported_stylesheet_is_missing_only_if_the_file_is(tmp_path):
    (tmp_path / "main.tsx").write_text('import "./styles.css"\nimport "./gone.css"\n')
    (tmp_path / "styles.css").write_text("")
    assert dependencies(str(tmp_path), []).unresolved == ["main.tsx -> ./gone.css"]


def test_neighbours_are_seen_through_a_package(repo):
    near = neighbours(dependencies(str(repo), []), ["api/app/main.py", "api/app/models/user.py", "docs/gone.md"])
    assert "api/app/models/user" in near["api/app/main.py"]
    assert "api/app/main" in near["api/app/models/user.py"]
    assert near["docs/gone.md"] == set()


def test_a_file_that_imports_the_change_ranks_above_one_that_only_shares_its_words():
    def record(name: str) -> EvidenceRecord:
        return EvidenceRecord(id=name, kind="repository", source_location=name, source_revision="h", content="sends outbox events", provenance="repository")

    corpus = [record("a.py"), record("b.py")]
    changed = {"services/outbox.py": ""}
    assert [item.id for item in related(corpus, changed)] == ["a.py", "b.py"]
    assert [item.id for item in related(corpus, changed, near={"services/outbox.py": {"b"}})] == ["b.py", "a.py"]
