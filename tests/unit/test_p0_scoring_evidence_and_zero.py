"""Regression tests for P0-04 (TIMEOUT scoring), P0-05 (output & ERROR), P0-07 (zero candidates & max-mutants)."""

from __future__ import annotations

import json
from pathlib import Path

from mrc.cli import main
from mrc.models import AuditSummary, MutantOutcome


def test_p0_04_mutation_score_excludes_timeout_and_error_from_killed() -> None:
    summary = AuditSummary(
        repo=".",
        scanned_source_files=1,
        scanned_test_files=1,
        indexed_functions=1,
        indexed_schemas=0,
        checked_mocks=0,
        checked_tests=1,
        mutants=[
            MutantOutcome("M-001", "COND_FLIP", "a.py", 1, "a > b", "a <= b", "KILLED", 10),
            MutantOutcome("M-002", "COND_FLIP", "a.py", 2, "a > b", "a <= b", "TIMEOUT", 5000),
            MutantOutcome("M-003", "COND_FLIP", "a.py", 3, "a > b", "a <= b", "ERROR", 10),
            MutantOutcome("M-004", "COND_FLIP", "a.py", 4, "a > b", "a <= b", "SURVIVED", 10),
        ],
    )
    # 1 KILLED out of 4 executed (KILLED + SURVIVED + TIMEOUT + ERROR) = 0.25
    assert summary.mutation_score == 0.25


def test_p0_05_collection_error_marked_as_error_and_output_retained(tmp_path: Path) -> None:
    repo = tmp_path / "err_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    # Baseline returns True; when BOOL_CONST_FLIP mutates to False, importing app.cfg raises ImportError
    (repo / "app" / "cfg.py").write_text(
        "def is_ready() -> bool:\n"
        "    return True\n\n"
        "if not is_ready():\n"
        "    raise ImportError('broken module load')\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_cfg.py").write_text(
        "from app.cfg import is_ready\n\n"
        "def test_ready():\n"
        "    assert is_ready() is True\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out_err"
    code = main(["mutate", str(repo), "--out", str(out_dir)])
    # Item #3: all-ERROR / inconclusive mutation run must NOT exit 0 (pass); exits 1 with explicit warning
    assert code == 1

    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    mutants = data["mutants"]
    # Both line 2 (BOOL_CONST_FLIP) and line 4 (GUARD_NEGATE) trigger ImportError on module load
    assert len(mutants) == 2
    assert [m["operator"] for m in mutants] == ["BOOL_CONST_FLIP", "GUARD_NEGATE"]
    assert all(m["status"] == "ERROR" for m in mutants)
    assert all(m["exit_code"] != 0 for m in mutants)
    assert "broken module load" in mutants[0]["output_tail"]
    assert "[POSSIBLE]" in mutants[0]["classification_note"]
    assert data["metrics"]["error_mutants"] == 2
    assert data["metrics"]["killed_mutants"] == 0
    assert data["metrics"]["mutation_score"] == 0.0
    assert data["mutation_meta"]["inconclusive_mutation"] is True
    md = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "本次变异无有效结论" in md


def test_p0_07_max_mutants_zero_or_negative_fails_with_exit_3(tmp_path: Path) -> None:
    repo = tmp_path / "arg_repo"
    repo.mkdir()
    assert main(["mutate", str(repo), "--max-mutants", "0", "--out", str(tmp_path / "o1")]) == 3
    assert main(["mutate", str(repo), "--max-mutants", "-1", "--out", str(tmp_path / "o2")]) == 3


def test_p0_07_zero_candidates_warns_and_does_not_return_zero(tmp_path: Path) -> None:
    repo = tmp_path / "zero_cand_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "noop.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "tests" / "test_noop.py").write_text("from app.noop import X\ndef test_x():\n    assert X == 1\n", encoding="utf-8")

    out_dir = tmp_path / "out_zero"
    code = main(["verify", str(repo), "--out", str(out_dir)])
    assert code != 0
    md = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "未生成有效变异候选" in md
