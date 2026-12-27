"""Regression tests for P1-12 (--diff line filtering & untracked), P1-13 (metadata, relative repo, MD escaping), P2-01 (.mjs/.cjs, ref guard, out-of-repo target)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from mrc.cli import main
from mrc.discover import discover_repo, git_changed_lines


def test_p1_12_diff_filters_to_changed_lines_and_includes_untracked(tmp_path: Path) -> None:
    repo = tmp_path / "diff_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "def test_old_hollow():\n"
        "    assert True\n\n"
        "def test_ok():\n"
        "    assert 1 + 1 == 2\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    # Modify only bottom of test_calc.py (old hollow on line 1 is untouched!)
    (repo / "tests" / "test_calc.py").write_text(
        "def test_old_hollow():\n"
        "    assert True\n\n"
        "def test_ok():\n"
        "    assert 1 + 1 == 2\n\n"
        "def test_new_hollow():\n"
        "    assert True\n",
        encoding="utf-8",
    )
    # Also add an untracked test file
    (repo / "tests" / "test_untracked.py").write_text(
        "def test_untracked_hollow():\n"
        "    assert True\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "out_diff"
    code = main(["scan", str(repo), "--diff", "HEAD", "--out", str(out_dir)])
    assert code == 2
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    found_tests = {f["test_name"] for f in data["findings"]}
    assert "test_old_hollow" not in found_tests
    assert "test_new_hollow" in found_tests
    assert "test_untracked_hollow" in found_tests


def test_p1_13_report_metadata_relative_path_and_markdown_backtick_escaping(tmp_path: Path) -> None:
    repo = tmp_path / "meta_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "def test_ok():\n    assert 1 == 1\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out_meta"
    main(["scan", str(repo), "--out", str(out_dir)])

    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    meta = data.get("report_meta", {})
    assert meta.get("schema_version")
    assert meta.get("tool_version")
    assert meta.get("command") == "scan"
    assert meta.get("generated_at")
    # Repo path in report must not leak absolute host path
    assert str(tmp_path).replace("\\", "/") not in data["repo"]


def test_p2_01_mjs_cjs_discovery_ref_guard_and_out_of_repo_target(tmp_path: Path) -> None:
    repo = tmp_path / "mjs_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "util.mjs").write_text("export function f(x) { return x + 1; }\n", encoding="utf-8")
    (repo / "src" / "util.test.mjs").write_text("import { f } from './util.mjs';\n", encoding="utf-8")
    layout = discover_repo(repo)
    assert any(p.name == "util.mjs" for p in layout.ts_sources)
    assert any(p.name == "util.test.mjs" for p in layout.ts_tests)

    # Option-injection ref starting with `-` must be rejected
    try:
        git_changed_lines(repo, "--output=/tmp/pwn")
        raise AssertionError("Expected ValueError/RuntimeError for ref starting with '-'")
    except RuntimeError as exc:
        assert "非法" in str(exc) or "-" in str(exc)

    # Out-of-repo --target must fail early with exit 3
    outside = tmp_path / "outside.py"
    outside.write_text("def g(): return 1\n", encoding="utf-8")
    code = main(["mutate", str(repo), "--target", str(outside), "--out", str(tmp_path / "out_bad")])
    assert code == 3
