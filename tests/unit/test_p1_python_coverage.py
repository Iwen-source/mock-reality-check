"""Regression tests for P1-01 (conftest), P1-02 (inheritance & ClassVar), P1-03 (patch aliases/shadowing/fixtures/create=True)."""

from __future__ import annotations

import json
from pathlib import Path

from mrc.cli import main
from mrc.py_auditor import audit_python_tests
from mrc.py_indexer import index_python_sources


def test_p1_01_conftest_mock_drift_detected_without_hollow_false_positive(tmp_path: Path) -> None:
    repo = tmp_path / "conftest_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "svc.py").write_text(
        "from typing import TypedDict\n\n"
        "class User(TypedDict):\n"
        "    id: int\n"
        "    name: str\n\n"
        "def get_user(uid: int) -> User:\n"
        "    return {'id': uid, 'name': 'alice'}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n"
        "from unittest.mock import patch\n\n"
        "@pytest.fixture\n"
        "def mock_user():\n"
        "    with patch('app.svc.get_user', autospec=True, return_value={'id': 1, 'bad_key': 'x'}):\n"
        "        yield\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_app.py").write_text(
        "from app.svc import get_user\n\n"
        "def test_ok(mock_user):\n"
        "    assert get_user(1)['id'] == 1\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "out_cf"
    code = main(["scan", str(repo), "--out", str(out_dir)])
    assert code == 2
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    rules = {(f["rule_id"], f["file"]) for f in data["findings"]}
    assert ("MRC002", "tests/conftest.py") in rules
    # Fixture in conftest must NOT be flagged as hollow assertion (MRC006)
    assert ("MRC006", "tests/conftest.py") not in rules


def test_p1_02_schema_inheritance_and_classvar_exclusion(tmp_path: Path) -> None:
    repo = tmp_path / "inherit_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "models.py").write_text(
        "from dataclasses import dataclass\n"
        "from typing import ClassVar\n\n"
        "@dataclass\n"
        "class BaseEntity:\n"
        "    id: int\n"
        "    VERSION: ClassVar[int] = 1\n\n"
        "@dataclass\n"
        "class Order(BaseEntity):\n"
        "    total: int\n\n"
        "def fetch_order() -> Order:\n"
        "    return Order(id=1, total=100)\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_models.py").write_text(
        "from unittest.mock import MagicMock, patch\n"
        "from types import SimpleNamespace\n"
        "from app import models\n\n"
        "def test_valid_inherited_fields():\n"
        "    with patch('app.models.fetch_order', autospec=True) as m:\n"
        "        m.return_value = SimpleNamespace(id=1, total=100)\n"
        "        res = models.fetch_order()\n"
        "        assert res.id == 1 and res.total == 100\n",
        encoding="utf-8",
    )

    idx = index_python_sources(repo, [repo / "app" / "models.py"])
    order_schema = idx.schemas["app.models.Order"]
    assert "id" in order_schema.fields
    assert "total" in order_schema.fields
    assert "VERSION" not in order_schema.fields

    res = audit_python_tests(repo, [repo / "tests" / "test_models.py"], idx)
    assert res.findings == []


def test_p1_03_patch_alias_local_def_shadowed_module_fixture_and_create_true(tmp_path: Path) -> None:
    repo = tmp_path / "patch_repo"
    (repo / "tests").mkdir(parents=True)
    # Repo-local `time.py` shadowing EXTERNAL_PREFIXES "time"
    (repo / "time.py").write_text(
        "def now_ts() -> int:\n    return 123\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_cases.py").write_text(
        "from unittest.mock import patch as p\n"
        "import time as local_time\n\n"
        "def patch(x):\n"
        "    return x\n\n"
        "def test_local_patch_not_mock():\n"
        "    assert patch('time.nonexistent') == 'time.nonexistent'\n\n"
        "@p('time.now_ts', autospec=True)\n"
        "def test_alias_and_fixture_order(tmp_path, mock_now):\n"
        "    mock_now.return_value = 'not_an_int'\n"
        "    assert local_time.now_ts() == 'not_an_int'\n\n"
        "@p('time.ghost_sym', create=True)\n"
        "def test_create_true_ghost(mock_ghost):\n"
        "    assert mock_ghost is not None\n",
        encoding="utf-8",
    )

    idx = index_python_sources(repo, [repo / "time.py"])
    res = audit_python_tests(repo, [repo / "tests" / "test_cases.py"], idx)

    # 1. Local `def patch(...)` must not produce any finding
    assert not any(f.test_name == "test_local_patch_not_mock" for f in res.findings)
    # 2. Alias `p` + repo-local `time.py` + fixture `tmp_path` before `mock_now` must catch MRC002
    assert any(f.test_name == "test_alias_and_fixture_order" and f.rule_id == "MRC002" for f in res.findings)
    # 3. `create=True` ghost must be marked POSSIBLE with create=True note
    ghost = [f for f in res.findings if f.test_name == "test_create_true_ghost" and f.rule_id == "MRC001"]
    assert len(ghost) == 1
    assert ghost[0].certainty == "POSSIBLE"
    assert "create=True" in ghost[0].detail
