"""Regression tests for P2-01 (early directory pruning) and P2-03 (Markdown escaping, --diff conftest, explain JSON validation)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from mrc.cli import main
from mrc.discover import discover_repo
from mrc.models import AuditSummary, Finding
from mrc.report import render_markdown


def test_p2_01_discover_prunes_ignored_dirs_without_descending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "prune_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "node_modules" / "huge_pkg" / "deep").mkdir(parents=True)
    (repo / "src" / "app.ts").write_text("export const x = 1;\n", encoding="utf-8")
    (repo / "node_modules" / "huge_pkg" / "deep" / "index.js").write_text("export const y = 2;\n", encoding="utf-8")

    visited_dirs: list[str] = []
    real_walk = os.walk

    def _spy_walk(top, *args, **kwargs):
        for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
            visited_dirs.append(Path(dirpath).as_posix())
            yield dirpath, dirnames, filenames

    monkeypatch.setattr("mrc.discover.os.walk", _spy_walk)
    layout = discover_repo(repo)
    assert len(layout.ts_sources) == 1
    assert not any("node_modules" in d for d in visited_dirs)


def test_p2_03_markdown_escapes_backticks_in_test_name_and_paths() -> None:
    summary = AuditSummary(
        repo="demo`repo",
        scanned_source_files=1,
        scanned_test_files=1,
        indexed_functions=1,
        indexed_schemas=0,
        checked_mocks=0,
        checked_tests=1,
        findings=[
            Finding(
                finding_id="F-001",
                rule_id="MRC006",
                severity="HIGH",
                certainty="DEFINITE",
                file="src/fmt.test.ts",
                line=5,
                test_name="formats `code` blocks",
                title="零断言空壳测试",
                detail="缺少断言",
                target_ref="src/`fmt`.ts:1",
            )
        ],
    )
    md = render_markdown(summary)
    assert "``formats `code` blocks``" in md
    assert "``demo`repo``" in md
    assert "``src/`fmt`.ts:1``" in md


def test_p2_03_diff_untouched_conftest_not_counted_as_skipped_blindspot(tmp_path: Path) -> None:
    repo = tmp_path / "cf_diff"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "conftest.py").write_text("import pytest\n@pytest.fixture\ndef fx(): return 1\n", encoding="utf-8")
    (repo / "tests" / "test_ok.py").write_text("def test_ok(fx):\n    assert fx == 1\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    # Touch only test_ok.py, leave conftest.py untouched
    (repo / "tests" / "test_ok.py").write_text("def test_ok(fx):\n    assert fx == 1\n    assert 2 == 2\n", encoding="utf-8")
    out = tmp_path / "out_cf"
    assert main(["scan", str(repo), "--diff", "HEAD", "--out", str(out)]) == 0
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert data["metrics"]["unknown_counts"]["skipped_conftest_files"] == 0


def test_p2_03_explain_finding_validates_malformed_report_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out_bad = tmp_path / "bad_json"
    out_bad.mkdir()
    (out_bad / "report.json").write_text("{not valid json", encoding="utf-8")
    assert main(["explain", str(tmp_path), "--out", str(out_bad), "--finding", "F-001"]) == 3
    assert "JSON 解析失败" in capsys.readouterr().err

    out_schema = tmp_path / "bad_schema"
    out_schema.mkdir()
    (out_schema / "report.json").write_text('{"findings": "not-a-list"}', encoding="utf-8")
    assert main(["explain", str(tmp_path), "--out", str(out_schema), "--finding", "F-001"]) == 3
    assert "报告文件格式无效" in capsys.readouterr().err
