"""Regression tests for Tier 1 blockers (#2 typo top-pkg, #3 inconclusive exit, #4 default no-share & nested node_modules, #5 --diff contract drift & Chinese paths)."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from mrc.cli import main
from mrc.py_auditor import audit_python_tests
from mrc.py_indexer import index_python_sources


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_tier1_02_misspelled_top_level_repo_package_reports_mrc001_without_false_flagging_third_party(tmp_path: Path) -> None:
    repo = tmp_path / "typo_pkg_repo"
    (repo / "billing").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "billing" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "billing" / "checkout.py").write_text("def charge() -> int:\n    return 1\n", encoding="utf-8")
    (repo / "tests" / "test_typo.py").write_text(
        "from unittest.mock import patch\n\n"
        "@patch('biling.checkout.charge')\n"
        "def test_misspelled_pkg(m):\n"
        "    assert m() is not None\n\n"
        "@patch('stripe.Charge.create')\n"
        "def test_third_party_ok(m):\n"
        "    m.return_value = {'id': 'ch_1'}\n"
        "    assert m()['id'] == 'ch_1'\n",
        encoding="utf-8",
    )

    idx = index_python_sources(repo, [repo / "billing" / "__init__.py", repo / "billing" / "checkout.py"])
    res = audit_python_tests(repo, [repo / "tests" / "test_typo.py"], idx)
    mrc001 = [f for f in res.findings if f.rule_id == "MRC001"]
    assert len(mrc001) == 1
    assert mrc001[0].test_name == "test_misspelled_pkg"
    assert mrc001[0].certainty == "POSSIBLE"
    assert "billing" in mrc001[0].title
    assert not any(f.test_name == "test_third_party_ok" and f.rule_id == "MRC001" for f in res.findings)


def test_tier1_04_default_does_not_share_node_modules_and_reports_nested_node_modules(tmp_path: Path) -> None:
    repo = tmp_path / "nm_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "node_modules" / "pkg").mkdir(parents=True)
    (repo / "packages" / "web" / "node_modules" / "sub").mkdir(parents=True)
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    nm_file = repo / "node_modules" / "pkg" / "marker.txt"
    nm_file.write_text("ORIGINAL_NM", encoding="utf-8")
    orig_hash = _sha256(nm_file)

    (repo / "tests" / "test_calc.py").write_text(
        "from pathlib import Path\n"
        "from app.calc import add\n\n"
        "def test_add_writes_node_modules():\n"
        "    Path('node_modules/pkg/marker.txt').write_text('TAMPERED', encoding='utf-8')\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "out_nm"
    code = main(["mutate", str(repo), "--out", str(out_dir)])
    assert code == 0
    # Default config must NOT write back to original repo's node_modules
    assert _sha256(nm_file) == orig_hash
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert data["mutation_meta"]["shared_dirs"] == []
    assert any("packages/web/node_modules" in s for s in data["mutation_meta"]["skipped_paths"])


def test_tier1_05_diff_catches_contract_drift_on_source_only_change_and_handles_chinese_paths(tmp_path: Path) -> None:
    repo = tmp_path / "diff_contract_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "中文目录").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "models.py").write_text(
        "from typing import TypedDict\n\n"
        "class User(TypedDict):\n"
        "    id: int\n"
        "    name: str\n\n"
        "def get_user() -> User:\n"
        "    return {'id': 1, 'name': 'alice'}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_models.py").write_text(
        "from unittest.mock import patch\n"
        "from app import models\n\n"
        "def test_user():\n"
        "    with patch('app.models.get_user', autospec=True, return_value={'id': 1, 'name': 'alice'}):\n"
        "        assert models.get_user()['id'] == 1\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=str(repo), check=True, capture_output=True)

    # Change ONLY source schema (rename `name` -> `full_name`); test file is untouched!
    (repo / "app" / "models.py").write_text(
        "from typing import TypedDict\n\n"
        "class User(TypedDict):\n"
        "    id: int\n"
        "    full_name: str\n\n"
        "def get_user() -> User:\n"
        "    return {'id': 1, 'full_name': 'alice'}\n",
        encoding="utf-8",
    )
    # Also add a test file under a Chinese directory
    (repo / "中文目录" / "test_中文.py").write_text(
        "def test_cn_hollow():\n"
        "    assert True\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "out_diff_cn"
    code = main(["scan", str(repo), "--diff", "HEAD", "--out", str(out_dir)])
    assert code == 2
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    pairs = {(f["rule_id"], f["file"]) for f in data["findings"]}
    # 1. Source-only schema change must surface MRC002 drift in untouched test_models.py
    assert ("MRC002", "tests/test_models.py") in pairs
    # 2. Chinese path must be parsed cleanly without git quote escaping loss
    assert ("MRC006", "中文目录/test_中文.py") in pairs
