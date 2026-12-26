"""Regression tests for P0-01 through P0-05 from the systematic audit report."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from mrc.cli import main
from mrc.contract import _resolve_schema
from mrc.discover import discover_repo, git_changed_lines
from mrc.models import FieldSpec, SchemaSpec
from mrc.mutator import (
    _copy_repo_to_sandbox,
    _generate_py_mutants,
    _safe_cleanup_sandbox,
    _split_custom_cmd,
)
from mrc.py_auditor import audit_python_tests
from mrc.py_indexer import index_python_sources


def test_p0_01_multiline_if_guard_negate_and_operator_priority(tmp_path: Path) -> None:
    src = tmp_path / "logic.py"
    src.write_text(
        "def evaluate(user, a, b, c):\n"
        "    if user.is_active:\n"
        "        return a + b\n"
        "    elif user.is_staff:\n"
        "        return a >= b\n"
        "    if a and b:\n"
        "        return c\n"
        "    return a or b\n",
        encoding="utf-8",
    )
    mutants = _generate_py_mutants(src, "logic.py", None)
    by_line = {m.line: (m.operator, m.mutated_line.strip()) for m in mutants}
    assert by_line[2] == ("GUARD_NEGATE", "if not (user.is_active):")
    assert by_line[3] == ("ARITH_OP_FLIP", "return a - b")
    assert by_line[4] == ("GUARD_NEGATE", "elif not (user.is_staff):")
    assert by_line[5] == ("COND_FLIP", "return a < b")
    assert by_line[6] == ("LOGIC_OP_FLIP", "if a or b:")
    assert by_line[7] == ("RETURN_SABOTAGE", "return None")
    assert by_line[8] == ("LOGIC_OP_FLIP", "return a and b")


def _git_init_commit(repo: Path) -> None:
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def test_p0_02_diff_pure_deletion_and_test_body_edit(tmp_path: Path) -> None:
    repo = tmp_path / "diff_edges"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "m.py").write_text(
        "from typing import TypedDict\n\n"
        "class Item(TypedDict):\n"
        "    id: int\n"
        "    old: str\n\n"
        "def get_item() -> Item:\n"
        "    return {'id': 1, 'old': 'x'}\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_m.py").write_text(
        "from unittest.mock import patch\n"
        "from app import m\n\n"
        "def test_contract_untouched():\n"
        "    with patch('app.m.get_item', autospec=True) as mk:\n"
        "        mk.return_value = {'id': 1, 'old': 'x'}\n"
        "        assert m.get_item()['id'] == 1\n\n"
        "def test_body_only_edit():\n"
        "    val = 1 + 1\n"
        "    assert val == 2\n\n"
        "def test_deleted_assert():\n"
        "    val = 1 + 1\n"
        "    assert val == 2\n",
        encoding="utf-8",
    )
    _git_init_commit(repo)

    # 1. Pure deletion of field `old: str` in source (count==0 hunk)
    (repo / "app" / "m.py").write_text(
        "from typing import TypedDict\n\n"
        "class Item(TypedDict):\n"
        "    id: int\n\n"
        "def get_item() -> Item:\n"
        "    return {'id': 1}\n",
        encoding="utf-8",
    )
    # 2. Edit ONLY assertion line inside test_body_only_edit and delete assert inside test_deleted_assert
    (repo / "tests" / "test_m.py").write_text(
        "from unittest.mock import patch\n"
        "from app import m\n\n"
        "def test_contract_untouched():\n"
        "    with patch('app.m.get_item', autospec=True) as mk:\n"
        "        mk.return_value = {'id': 1, 'old': 'x'}\n"
        "        assert m.get_item()['id'] == 1\n\n"
        "def test_body_only_edit():\n"
        "    val = 1 + 1\n"
        "    assert True\n\n"
        "def test_deleted_assert():\n"
        "    val = 1 + 1\n",
        encoding="utf-8",
    )

    changed = git_changed_lines(repo, "HEAD")
    assert "app/m.py" in changed

    out = tmp_path / "out"
    rc = main(["scan", str(repo), "--diff", "HEAD", "--out", str(out)])
    assert rc == 2
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    found = {(f["rule_id"], f["test_name"]) for f in data["findings"]}
    assert ("MRC002", "test_contract_untouched") in found
    assert ("MRC006", "test_body_only_edit") in found
    assert ("MRC006", "test_deleted_assert") in found


def test_p0_02_diff_monorepo_subdir_and_ts_body_edit(tmp_path: Path) -> None:
    mono = tmp_path / "mono"
    pkg = mono / "packages" / "api"
    (pkg / "src").mkdir(parents=True)
    (pkg / "tests").mkdir()
    (pkg / "tests" / "test_py.py").write_text(
        "def test_ok():\n    x = 1\n    assert x == 1\n",
        encoding="utf-8",
    )
    (pkg / "src" / "a.test.ts").write_text(
        "import { it, expect } from 'vitest';\n"
        "it('checks body', () => {\n"
        "  const x = 1;\n"
        "  expect(x).toBe(1);\n"
        "});\n",
        encoding="utf-8",
    )
    _git_init_commit(mono)

    # Edit only the assertion line inside both Python & TS tests, plus add an untracked file in subdir
    (pkg / "tests" / "test_py.py").write_text(
        "def test_ok():\n    x = 1\n    assert True\n",
        encoding="utf-8",
    )
    (pkg / "src" / "a.test.ts").write_text(
        "import { it, expect } from 'vitest';\n"
        "it('checks body', () => {\n"
        "  const x = 1;\n"
        "  expect(true).toBe(true);\n"
        "});\n",
        encoding="utf-8",
    )
    (pkg / "tests" / "test_new.py").write_text("def test_empty():\n    x = 1\n", encoding="utf-8")

    out = tmp_path / "out_mono"
    rc = main(["scan", str(pkg), "--diff", "HEAD", "--out", str(out)])
    assert rc == 2
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    found = {(f["rule_id"], f["file"], f["test_name"]) for f in data["findings"]}
    assert ("MRC006", "tests/test_py.py", "test_ok") in found
    assert ("MRC006", "src/a.test.ts", "checks body") in found
    assert ("MRC006", "tests/test_new.py", "test_empty") in found


def test_p0_03_resolve_schema_dedup_and_module_qualified_return_annotation(tmp_path: Path) -> None:
    repo = tmp_path / "qual_repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "models.py").write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class User:\n"
        "    id: int\n"
        "    email: str\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "svc.py").write_text(
        "from . import models\n\n"
        "def get_u() -> models.User:\n"
        "    return models.User(id=1, email='a@b.com')\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_svc.py").write_text(
        "from unittest.mock import patch\n"
        "from pkg import svc\n\n"
        "def test_get_u():\n"
        "    with patch('pkg.svc.get_u', autospec=True) as m:\n"
        "        m.return_value = {'wrong_key': 1}\n"
        "        assert svc.get_u() is not None\n",
        encoding="utf-8",
    )
    idx = index_python_sources(repo, [repo / "pkg" / "__init__.py", repo / "pkg" / "models.py", repo / "pkg" / "svc.py"])
    res = audit_python_tests(repo, [repo / "tests" / "test_svc.py"], idx)
    assert any(f.rule_id == "MRC002" for f in res.findings)

    # Deduplication: same SchemaSpec registered under multiple keys still resolves via short name
    u1 = SchemaSpec("User", "pkg.a.User", "pkg/a.py", 1, {"id": FieldSpec("id", "int")})
    u2 = SchemaSpec("User", "pkg.b.User", "pkg/b.py", 1, {"uid": FieldSpec("uid", "str")})
    assert _resolve_schema("models.User", {"pkg.a.User": u1, "src.pkg.a.User": u1, "User": u1}) is u1
    # Genuine ambiguity across two distinct schemas must still return None
    assert _resolve_schema("other.User", {"pkg.a.User": u1, "pkg.b.User": u2}) is None


def test_p0_04_symlink_boundary_protection_simulated_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Always runs (even on Windows without SeCreateSymbolicLinkPrivilege) to verify symlink guards."""
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")
    outside_py = tmp_path / "outside_mod.py"
    outside_py.write_text("def leak(): return 1\n", encoding="utf-8")

    repo = tmp_path / "sym_sim_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text("from app.calc import add\ndef test_ok():\n    assert add(1, 2) == 3\n", encoding="utf-8")
    # Create normal placeholder files that our monkeypatch presents as external/dangling symlinks
    ext_py_link = repo / "app" / "ext_link.py"
    ext_py_link.write_text("placeholder", encoding="utf-8")
    ext_txt_link = repo / "secret_link.txt"
    ext_txt_link.write_text("placeholder", encoding="utf-8")
    dangling_link = repo / "dangling.py"
    dangling_link.write_text("placeholder", encoding="utf-8")

    fake_targets: dict[Path, Path | None] = {
        ext_py_link: outside_py,
        ext_txt_link: outside,
        dangling_link: None,
    }
    orig_is_symlink = Path.is_symlink
    orig_resolve = Path.resolve

    def _fake_is_symlink(self: Path) -> bool:
        if self in fake_targets:
            return True
        return orig_is_symlink(self)

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self in fake_targets:
            tgt = fake_targets[self]
            if tgt is None:
                if strict:
                    raise FileNotFoundError(str(self))
                return tmp_path / "does_not_exist.py"
            return orig_resolve(tgt, strict=strict)
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    layout = discover_repo(repo)
    assert all(p.name not in ("ext_link.py", "dangling.py") for p in layout.py_sources)
    assert "app/ext_link.py" in layout.skipped_external_symlinks
    assert "dangling.py" in layout.skipped_external_symlinks

    out_dir = tmp_path / "out_sym_sim"
    rc = main(["scan", str(repo), "--out", str(out_dir)])
    assert rc == 0
    report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert report["metrics"]["unknown_counts"].get("skipped_external_symlinks", 0) == 3

    dst = tmp_path / "sandbox_copy_sim"
    _junctions, copy_meta = _copy_repo_to_sandbox(repo, dst, no_share=True)
    assert not (dst / "secret_link.txt").exists()
    assert not (dst / "app" / "ext_link.py").exists()
    assert not (dst / "dangling.py").exists()
    assert any("secret_link.txt" in s and "external symlink" in s for s in copy_meta["skipped_paths"])
    assert any("dangling.py" in s and "dangling" in s for s in copy_meta["skipped_paths"])

    # Verify POSIX cleanup calls unlink() rather than os.rmdir() on symlinked junctions
    calls: list[str] = []
    run_sb = tmp_path / "fake_sb_sim"
    run_sb.mkdir()
    j = run_sb / "node_modules"
    j.write_text("fake_symlink", encoding="utf-8")
    fake_targets[j] = tmp_path
    monkeypatch.setattr("mrc.mutator.os.name", "posix")
    orig_unlink = Path.unlink

    def _spy_unlink(self: Path, *args, **kwargs):
        if self == j:
            calls.append("unlink")
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _spy_unlink)
    _safe_cleanup_sandbox(run_sb, [j])
    assert calls == ["unlink"]
    assert not run_sb.exists()


def test_p0_04_real_symlink_boundary_when_os_permits(tmp_path: Path) -> None:
    outside = tmp_path / "outside_real.txt"
    outside.write_text("TOP_SECRET_REAL", encoding="utf-8")
    repo = tmp_path / "sym_real_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    ext_link = repo / "secret_link.txt"
    dangling_link = repo / "dangling.py"
    try:
        os.symlink(outside, ext_link)
        os.symlink(tmp_path / "missing_target.py", dangling_link)
    except OSError:
        pytest.skip("Current OS/user lacks symlink creation privileges (covered by simulated test)")

    layout = discover_repo(repo)
    assert "secret_link.txt" in layout.skipped_external_symlinks
    assert "dangling.py" in layout.skipped_external_symlinks
    dst = tmp_path / "sandbox_copy_real"
    _junctions, copy_meta = _copy_repo_to_sandbox(repo, dst, no_share=True)
    assert not (dst / "secret_link.txt").exists()
    assert not (dst / "dangling.py").exists()
    assert any("secret_link.txt" in s for s in copy_meta["skipped_paths"])


def test_p0_05_windows_custom_cmd_quote_stripping() -> None:
    cmd = '"C:\\Program Files\\Python310\\python.exe" -m pytest -k "test_a or test_b" --opt="val space"'
    parsed = _split_custom_cmd(cmd, is_windows=True)
    assert parsed == [
        "C:\\Program Files\\Python310\\python.exe",
        "-m",
        "pytest",
        "-k",
        "test_a or test_b",
        "--opt=val space",
    ]
    parsed_single = _split_custom_cmd("python -m pytest -k 'test_one'", is_windows=True)
    assert parsed_single == ["python", "-m", "pytest", "-k", "test_one"]
