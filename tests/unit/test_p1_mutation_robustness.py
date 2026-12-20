"""Regression tests for P1-06..P1-11 (mutation sampling, budget/timeout, baseline report, runner detection, sandbox self-copy/encoding, TS mutator)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from mrc.cli import main
from mrc.discover import RepoLayout
from mrc.mutator import _generate_ts_mutants, _resolve_test_command


def test_p1_06_round_robin_sampling_covers_multiple_files_deterministically(tmp_path: Path) -> None:
    repo = tmp_path / "multi_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    for name in ("a_mod.py", "b_mod.py", "c_mod.py"):
        (repo / "app" / name).write_text(
            "def f1(x: int) -> int:\n    return x + 1\n"
            "def f2(x: int) -> int:\n    return x + 2\n"
            "def f3(x: int) -> int:\n    return x + 3\n",
            encoding="utf-8",
        )
    (repo / "tests" / "test_all.py").write_text(
        "from app import a_mod, b_mod, c_mod\n"
        "def test_ok():\n"
        "    assert a_mod.f1(1) == 2 and b_mod.f1(1) == 2 and c_mod.f1(1) == 2\n"
        "    assert a_mod.f2(1) == 3 and b_mod.f2(1) == 3 and c_mod.f2(1) == 3\n"
        "    assert a_mod.f3(1) == 4 and b_mod.f3(1) == 4 and c_mod.f3(1) == 4\n",
        encoding="utf-8",
    )

    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"
    assert main(["mutate", str(repo), "--max-mutants", "3", "--out", str(out1)]) == 0
    assert main(["mutate", str(repo), "--max-mutants", "3", "--out", str(out2)]) == 0

    d1 = json.loads((out1 / "report.json").read_text(encoding="utf-8"))
    d2 = json.loads((out2 / "report.json").read_text(encoding="utf-8"))
    files1 = {m["file"] for m in d1["mutants"]}
    assert files1 == {"app/a_mod.py", "app/b_mod.py", "app/c_mod.py"}
    assert [(m["file"], m["line"]) for m in d1["mutants"]] == [(m["file"], m["line"]) for m in d2["mutants"]]
    assert d1["mutation_meta"]["covered_source_files"] == 3


def test_p1_08_baseline_failure_still_writes_static_report_and_exits_3(tmp_path: Path) -> None:
    repo = tmp_path / "base_fail_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "from app.calc import add\n\n"
        "def test_broken_baseline():\n"
        "    assert add(1, 1) == 999\n\n"
        "def test_hollow():\n"
        "    assert True\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "out_bf"
    code = main(["verify", str(repo), "--out", str(out_dir)])
    assert code == 3
    assert (out_dir / "report.json").is_file()
    assert (out_dir / "report.md").is_file()
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert data["mutation_meta"].get("baseline_failed") is True
    assert any(f["rule_id"] == "MRC006" for f in data["findings"])


def test_p1_09_runner_detection_respects_ts_target_and_json_deps_and_no_install(tmp_path: Path) -> None:
    repo = tmp_path / "mixed_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "src").mkdir()
    py_t = repo / "tests" / "test_py.py"
    py_t.write_text("def test_x(): assert True\n", encoding="utf-8")
    ts_s = repo / "src" / "math.ts"
    ts_s.write_text("export const add = (a: number, b: number) => a + b;\n", encoding="utf-8")
    (repo / "package.json").write_text(
        json.dumps({"devDependencies": {"vitest": "^2.0.0"}}),
        encoding="utf-8",
    )
    layout = RepoLayout(root=repo, py_tests=[py_t], ts_sources=[ts_s])
    cmd = _resolve_test_command(layout, test_files=None, custom_cmd=None, target_files=[ts_s])
    assert cmd is not None
    assert "vitest" in cmd
    assert "--no-install" in cmd

    # Substring mention in description must NOT trigger vitest detection
    repo2 = tmp_path / "desc_only_repo"
    repo2.mkdir()
    (repo2 / "package.json").write_text(
        json.dumps({"description": "migrated away from vitest and jest"}),
        encoding="utf-8",
    )
    layout2 = RepoLayout(root=repo2)
    assert _resolve_test_command(layout2, test_files=None, custom_cmd=None) is None


def test_p1_10_out_inside_repo_does_not_recurse_and_gbk_source_restored(tmp_path: Path) -> None:
    repo = tmp_path / "gbk_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    gbk_src = "# -*- coding: gbk -*-\n# 中文注释\ndef add(a, b):\n    return a + b\n"
    gbk_bytes = gbk_src.encode("gbk")
    (repo / "app" / "calc.py").write_bytes(gbk_bytes)
    (repo / "tests" / "test_calc.py").write_text(
        "from app.calc import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    out_inside = repo / "reports"
    code = main(["mutate", str(repo), "--out", str(out_inside)])
    assert code == 0
    assert not (repo / ".sandbox").exists()
    # Original GBK source file bytes must be preserved identically
    assert (repo / "app" / "calc.py").read_bytes() == gbk_bytes


def test_p1_11_ts_mutator_skips_strings_comments_and_generics(tmp_path: Path) -> None:
    f = tmp_path / "sample.ts"
    f.write_text(
        "const msg = 'a + b > c';\n"
        "// a + b === c\n"
        "const arr: Array<string> = [];\n"
        "const fn = (x: number) => x;\n"
        "export function realAdd(a: number, b: number): number {\n"
        "  return a + b;\n"
        "}\n",
        encoding="utf-8",
    )
    cands = _generate_ts_mutants(f, "sample.ts", None)
    assert len(cands) == 1
    assert cands[0].line == 6
    assert cands[0].operator == "ARITH_OP_FLIP"


def test_p1_07_mutation_budget_skips_remaining_and_excludes_from_denominator(tmp_path: Path) -> None:
    repo = tmp_path / "budget_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text(
        "def f1(x: int) -> int:\n    return x + 1\n"
        "def f2(x: int) -> int:\n    return x + 2\n"
        "def f3(x: int) -> int:\n    return x + 3\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_calc.py").write_text(
        "import time\n"
        "from app.calc import f1, f2, f3\n"
        "def test_all():\n"
        "    time.sleep(0.15)\n"
        "    assert f1(1) == 2 and f2(1) == 3 and f3(1) == 4\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "out_budget"
    # Very small budget (0.05s) so after first mutant runs, remaining mutants are SKIPPED
    code = main(["mutate", str(repo), "--mutation-budget", "0.05", "--max-mutant-timeout", "10", "--out", str(out_dir)])
    assert code == 0
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert data["metrics"]["skipped_mutants"] >= 1
    assert data["metrics"]["executed_mutants"] < data["metrics"]["total_mutants"]
