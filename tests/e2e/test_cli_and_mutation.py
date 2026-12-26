"""End-to-end tests covering Python & TypeScript static scan, git --diff mode, explain, and working-copy micro-mutation."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

from mrc.cli import main

ROOT = Path(__file__).resolve().parent.parent.parent
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def test_py_bad_repo_passes_pytest_yet_mrc_catches_all_seven_rules(tmp_path: Path):
    bad_repo = FIXTURES / "py_bad_repo"

    # 1. Confirm normal `pytest` is 100% tricked (all green!)
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-o", f"cache_dir={tmp_path / 'pcache'}"],
        cwd=str(bad_repo),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"Expected bad_repo tests to pass pytest green, got:\n{proc.stdout}\n{proc.stderr}"

    # 2. Run full `mrc verify` (static AST + working-copy micro-mutation)
    out_dir = tmp_path / "bad_report"
    rc = main(["verify", str(bad_repo), "--out", str(out_dir)])
    assert rc == 2  # Blocked on HIGH findings

    report_data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    found_rules = {f["rule_id"] for f in report_data["findings"]}
    # Exact rule set assertion (not issubset) + exact per-rule count check so extra false positives fail the test
    assert found_rules == {"MRC001", "MRC002", "MRC003", "MRC004", "MRC005", "MRC006", "MRC007"}
    rule_counts: dict[str, int] = {}
    for f in report_data["findings"]:
        rule_counts[f["rule_id"]] = rule_counts.get(f["rule_id"], 0) + 1
    assert rule_counts == {
        "MRC001": 1,
        "MRC002": 7,
        "MRC003": 1,
        "MRC004": 6,
        "MRC005": 1,
        "MRC006": 1,
        # 8 surviving mutants including GUARD_NEGATE on `if coupon_code:` in billing/checkout.py:19
        "MRC007": 8,
    }
    assert report_data["metrics"]["survived_mutants"] >= 1
    assert report_data["metrics"]["checked_mocks"] == (
        report_data["metrics"]["resolved_mocks"] + report_data["metrics"]["unresolved_mocks"]
    )
    # Sandbox directory must be cleaned up automatically
    assert not (out_dir.parent / ".sandbox").exists()

    # 3. Verify `explain` works for both rule and finding ID
    assert main(["explain", str(bad_repo), "--out", str(out_dir), "--finding", "F-001"]) == 0
    assert main(["explain", "--rule", "MRC007"]) == 0


def test_py_clean_repo_passes_verify_with_zero_findings_and_100_percent_kill(tmp_path: Path):
    clean_repo = FIXTURES / "py_clean_repo"
    out_dir = tmp_path / "clean_report"
    rc = main(["verify", str(clean_repo), "--out", str(out_dir)])
    assert rc == 0

    report_data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert report_data["metrics"]["total_findings"] == 0
    assert report_data["metrics"]["total_mutants"] >= 3
    assert report_data["metrics"]["survived_mutants"] == 0
    assert report_data["metrics"]["mutation_score"] == 1.0


def test_ts_bad_repo_static_scan_catches_vitest_mock_drift(tmp_path: Path):
    ts_repo = FIXTURES / "ts_bad_repo"
    out_dir = tmp_path / "ts_report"
    rc = main(["scan", str(ts_repo), "--out", str(out_dir)])
    assert rc == 2

    report_data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    found_rules = {f["rule_id"] for f in report_data["findings"]}
    assert found_rules == {"MRC001", "MRC002", "MRC003", "MRC006"}
    ts_rule_counts: dict[str, int] = {}
    for f in report_data["findings"]:
        ts_rule_counts[f["rule_id"]] = ts_rule_counts.get(f["rule_id"], 0) + 1
    assert ts_rule_counts == {"MRC001": 1, "MRC002": 3, "MRC003": 1, "MRC006": 1}
    assert report_data["metrics"]["checked_mocks"] == (
        report_data["metrics"]["resolved_mocks"] + report_data["metrics"]["unresolved_mocks"]
    )


def test_ts_clean_repo_passes_verify_with_node_test_runner(tmp_path: Path):
    node = shutil.which("node")
    if not node:
        import pytest
        pytest.skip("node executable not found on PATH")
    ts_clean = FIXTURES / "ts_clean_repo"
    out_dir = tmp_path / "ts_clean_report"
    rc = main(["verify", str(ts_clean), "--cmd", "node --test src/calc.test.mjs", "--out", str(out_dir)])
    assert rc == 0

    report_data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert report_data["metrics"]["total_findings"] == 0
    assert report_data["metrics"]["total_mutants"] >= 2
    assert report_data["metrics"]["survived_mutants"] == 0
    assert report_data["metrics"]["mutation_score"] == 1.0


def test_git_diff_slicing_limits_audit_to_modified_files(tmp_path: Path):
    repo = tmp_path / "git_demo"
    shutil.copytree(FIXTURES / "py_clean_repo", repo)

    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-m", "clean baseline"], cwd=str(repo), check=True, capture_output=True)

    # Introduce a new test file with a tautological assertion
    bad_new_test = repo / "tests" / "test_extra.py"
    bad_new_test.write_text("def test_noop():\n    assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "tests/test_extra.py"], cwd=str(repo), check=True)

    out_dir = tmp_path / "diff_report"
    rc = main(["scan", str(repo), "--diff", "HEAD", "--out", str(out_dir)])
    assert rc == 2
    report_data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert len(report_data["findings"]) == 1
    assert report_data["findings"][0]["rule_id"] == "MRC006"
    assert report_data["findings"][0]["file"] == "tests/test_extra.py"
