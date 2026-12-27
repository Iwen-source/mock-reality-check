"""Stage-2 audit regression tests (H-2/H-3, M-1..M-5, M-7..M-9, L-3/L-5). Fake secrets only."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import mrc.mutator as mutator
from mrc.cli import _compute_exit_code, main
from mrc.discover import RepoLayout, discover_repo
from mrc.models import AuditSummary, Finding, MutantOutcome, redact_secrets
from mrc.mutator import (
    _build_sandbox_env,
    _copy_repo_to_sandbox,
    _generate_ts_mutants,
    _resolve_test_command,
    _run_with_group_timeout,
)
from mrc.report import render_markdown


def _try_symlink(target: Path, link: Path, *, is_dir: bool = False) -> bool:
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except OSError:
        return False
    return True


def test_h2_absolute_inrepo_symlinks_dereferenced_no_writeback(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "realdir").mkdir(parents=True)
    (repo / "data.txt").write_text("original-data", encoding="utf-8")
    (repo / "realdir" / "f.txt").write_text("original-f", encoding="utf-8")
    if not _try_symlink(repo / "data.txt", repo / "link.txt"):
        pytest.skip("symlink creation not permitted on this OS/user")
    if not _try_symlink(repo / "realdir", repo / "linkdir", is_dir=True):
        pytest.skip("directory symlink creation not permitted on this OS/user")

    dst = tmp_path / "sandbox"
    _copy_repo_to_sandbox(repo, dst, no_share=True)
    assert not (dst / "link.txt").is_symlink()
    assert not (dst / "linkdir").is_symlink()
    (dst / "link.txt").write_text("WRITTEN-THROUGH", encoding="utf-8")
    (dst / "linkdir" / "f.txt").write_text("WRITTEN-THROUGH", encoding="utf-8")
    assert (repo / "data.txt").read_text(encoding="utf-8") == "original-data"
    assert (repo / "realdir" / "f.txt").read_text(encoding="utf-8") == "original-f"


def test_l5_credential_files_and_dotenv_dir_excluded_by_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".env").mkdir(parents=True)
    (repo / ".env" / "inner.txt").write_text("x", encoding="utf-8")
    (repo / ".docker").mkdir()
    for name in (".npmrc", ".pypirc", "cert.pem", "private.key", "id_rsa", "app.py"):
        (repo / name).write_text("fake", encoding="utf-8")
    (repo / ".docker" / "config.json").write_text("{}", encoding="utf-8")

    dst = tmp_path / "sandbox"
    _junctions, meta = _copy_repo_to_sandbox(repo, dst, no_share=True)
    for name in (".env", ".npmrc", ".pypirc", "cert.pem", "private.key", "id_rsa"):
        assert not (dst / name).exists(), name
    assert not (dst / ".docker" / "config.json").exists()
    assert (dst / "app.py").exists()
    assert ".env" in meta["dotenv_skipped"]
    assert ".npmrc" in meta["credential_skipped"]

    dst2 = tmp_path / "sandbox2"
    _copy_repo_to_sandbox(repo, dst2, no_share=True, copy_dotenv=True)
    assert (dst2 / ".npmrc").exists()
    assert (dst2 / ".env" / "inner.txt").exists()


def test_m7_copy_total_budget_skips_and_lists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("a" * 100, encoding="utf-8")
    (repo / "b.txt").write_text("b" * 100, encoding="utf-8")
    monkeypatch.setattr(mutator, "MAX_TOTAL_COPY_BYTES", 150)
    dst = tmp_path / "sandbox"
    _junctions, meta = _copy_repo_to_sandbox(repo, dst, no_share=True)
    copied = [p.name for p in dst.iterdir()]
    assert len(copied) == 1
    assert any("copy budget exceeded" in s for s in meta["skipped_paths"])
    assert meta["copy_total_bytes"] <= 150


FAKE_SECRETS = [
    "AWS_SECRET_ACCESS_KEY=FAKEsecretvalue123456",
    "Authorization: Basic dXNlcjpwYXNzd29yZA==",
    "Authorization: Bearer FAKEbearer12345678",
    "github_pat_11FAKEFAKE0aBcDeFgHiJkL_mNoPqRsTuVw",
    "xoxb-1234567890-FAKEFAKEFAKE",
    "https://user:FAKEPASS123@example.invalid/path",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.FAKEsignature123456",
    "-----BEGIN PRIVATE KEY-----\nFAKEKEYMATERIAL123\n-----END PRIVATE KEY-----",
    'password = "correct horse battery staple"',
    "sk-FAKEFAKEFAKEFAKE1234",
    "ghp_FAKEFAKEFAKEFAKE1234",
]


@pytest.mark.parametrize("sample", FAKE_SECRETS)
def test_h3_redaction_covers_common_credential_shapes(sample: str) -> None:
    cleaned = redact_secrets(sample)
    for token in ("FAKEsecretvalue123456", "dXNlcjpwYXNzd29yZA", "FAKEbearer12345678",
                  "11FAKEFAKE0", "FAKEPASS123", "FAKEKEYMATERIAL123",
                  "correct horse battery staple", "FAKEFAKEFAKEFAKE1234"):
        assert token not in cleaned
    assert "[REDACTED" in cleaned


def test_h3_redaction_no_catastrophic_backtracking_on_long_runs() -> None:
    # 长字母串曾让键值/URL 正则二次回溯（20KB 输入耗时数十秒）；修复后应近线性完成。
    import time

    for sample in ("z" * 200_000, "a" * 100_000 + " password=FAKE123456 " + "b" * 100_000):
        start = time.perf_counter()
        cleaned = redact_secrets(sample)
        assert time.perf_counter() - start < 5.0
        assert "FAKE123456" not in cleaned


def test_h3_finding_and_mutant_evidence_redacted_in_dict_and_markdown() -> None:
    finding = Finding(
        finding_id="F-001", rule_id="MRC007", severity="HIGH", certainty="DEFINITE",
        file="app/calc.py", line=1, test_name="<test-suite>",
        title="survived", detail='return token == "sk-FAKEFAKEFAKEFAKE1234"',
    )
    mutant = MutantOutcome(
        mutant_id="M-001", operator="COND_FLIP", file="app/calc.py", line=1,
        original_line='return token == "sk-FAKEFAKEFAKEFAKE1234"',
        mutated_line='return token != "sk-FAKEFAKEFAKEFAKE1234"',
        status="SURVIVED", duration_ms=1,
        output_tail="AWS_SECRET_ACCESS_KEY=FAKEsecretvalue123456",
    )
    assert "FAKEFAKE" not in str(finding.to_dict())
    assert "FAKEFAKE" not in str(mutant.to_dict())
    assert "FAKEsecretvalue" not in str(mutant.to_dict())
    summary = AuditSummary(
        repo="demo", scanned_source_files=1, scanned_test_files=1,
        indexed_functions=1, indexed_schemas=0, checked_mocks=0, checked_tests=1,
        findings=[finding], mutants=[mutant],
    )
    md = render_markdown(summary)
    assert "FAKEFAKE" not in md
    assert "[REDACTED]" in md


def test_m9_markdown_injection_escaped() -> None:
    finding = Finding(
        finding_id="F-001", rule_id="MRC006", severity="HIGH", certainty="DEFINITE",
        file="tests/test_x.py", line=1, test_name="test_x",
        title="title ![img](https://example.invalid/track.png)",
        detail="detail <b>html</b> [click](https://example.invalid)\n\n## Injected heading",
        fix_hint="see [docs](https://example.invalid)",
    )
    summary = AuditSummary(
        repo="demo", scanned_source_files=1, scanned_test_files=1,
        indexed_functions=1, indexed_schemas=0, checked_mocks=0, checked_tests=1,
        findings=[finding],
    )
    md = render_markdown(summary)
    assert "![img](" not in md
    assert "<b>html</b>" not in md
    assert "[click](" not in md
    assert "\n## Injected heading" not in md


def _long_output_repo(tmp_path: Path, head_line: str, tail_line: str) -> Path:
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text("def add(x):\n    return x + 1\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "from app.calc import add\ndef test_add():\n    assert add(1) == 2\n", encoding="utf-8"
    )
    (repo / "runner.py").write_text(
        "import pathlib, sys\n"
        "src = pathlib.Path('app/calc.py').read_text()\n"
        "if 'x - 1' in src:\n"
        f"    print({head_line!r})\n"
        "    print('z' * 20000)\n"
        f"    print({tail_line!r})\n"
        "    sys.exit(1)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    return repo


@pytest.mark.parametrize(
    ("head", "tail", "expected"),
    [
        ("AssertionError: boom", "done", "KILLED"),
        ("ModuleNotFoundError: nope", "FAILED tests/test_calc.py", "ERROR"),
    ],
)
def test_m1_classification_uses_head_and_tail_not_only_2kb_tail(
    tmp_path: Path, head: str, tail: str, expected: str
) -> None:
    repo = _long_output_repo(tmp_path, head, tail)
    out = tmp_path / "out"
    cmd = f'"{sys.executable}" runner.py'
    main(["mutate", str(repo), "--target", "app/calc.py", "--cmd", cmd,
          "--max-mutants", "1", "--out", str(out)])
    import json

    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert [m["status"] for m in data["mutants"]] == [expected]


def test_m7_subprocess_output_capture_is_bounded(tmp_path: Path) -> None:
    rc, out, _err = _run_with_group_timeout(
        [sys.executable, "-c",
         "import sys; sys.stdout.write('A' * 300000); sys.stdout.write('TAILMARK')"],
        tmp_path, dict(os.environ), timeout=30,
    )
    assert rc == 0
    assert out.startswith("A")
    assert out.endswith("TAILMARK")
    assert "output truncated" in out
    assert len(out) < 300000


def test_m2_discover_counts_silent_skips_and_promotes_test_defs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    for rel in ("tests", "src/build", "env", "coverage", "spec", "app"):
        (repo / rel).mkdir(parents=True, exist_ok=True)
    (repo / "app" / "main.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "check_calc.py").write_text("def test_calc():\n    assert True\n", encoding="utf-8")
    (repo / "tests" / "helper.py").write_text("def make():\n    return 1\n", encoding="utf-8")
    (repo / "src" / "build" / "mod.py").write_text("def g():\n    return 2\n", encoding="utf-8")
    (repo / "env" / "mod2.py").write_text("def h():\n    return 3\n", encoding="utf-8")
    (repo / "coverage" / "mod3.py").write_text("def i():\n    return 4\n", encoding="utf-8")
    (repo / "spec" / "calc_spec.py").write_text("def test_spec():\n    assert True\n", encoding="utf-8")

    layout = discover_repo(repo)
    test_names = {p.name for p in layout.py_tests}
    assert {"test_ok.py", "check_calc.py", "calc_spec.py"} <= test_names
    assert [p.name for p in layout.py_sources] == ["main.py"]
    assert layout.unclassified_test_dir_files == ["tests/helper.py"]
    assert layout.skipped_generic_dir_file_count == 3
    assert any("build/mod.py" in s for s in layout.skipped_generic_dir_samples)


def test_m7_oversized_scan_file_skipped_and_counted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "big.py").write_bytes(b"#" * (2 * 1024 * 1024 + 1))
    (repo / "small.py").write_text("X = 1\n", encoding="utf-8")
    layout = discover_repo(repo)
    assert layout.oversized_files == ["big.py"]
    assert [p.name for p in layout.py_sources] == ["small.py"]


@pytest.mark.parametrize(
    "argv",
    [
        ["scan"],
        ["scan", ".", "--fail-on", "BOGUS"],
        ["mutate", ".", "--max-mutants", "abc"],
        ["bogus-command"],
    ],
)
def test_m3_argument_errors_exit_3(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(argv)
    assert excinfo.value.code == 3


@pytest.mark.parametrize("argv", [["--help"], ["scan", "--help"]])
def test_m3_help_still_exits_0(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(argv)
    assert excinfo.value.code == 0


@pytest.mark.parametrize(
    "extra",
    [
        ["--max-mutant-timeout", "nan"],
        ["--max-mutant-timeout", "inf"],
        ["--max-mutant-timeout", "99999"],
        ["--mutation-budget", "nan"],
        ["--mutation-budget", "inf"],
        ["--max-mutants", "10001"],
    ],
)
def test_m4_non_finite_and_over_cap_numbers_rejected(tmp_path: Path, extra: list[str]) -> None:
    assert main(["mutate", str(tmp_path), *extra, "--out", str(tmp_path / "o")]) == 3


@pytest.mark.parametrize(
    "argv_tail",
    [
        ["--target"],
        ["--tests"],
        ["--cmd", ""],
        ["--cmd", "   "],
        ["--env", "FOO=bar"],
        ["--env", "no such var"],
    ],
)
def test_m5_empty_or_invalid_explicit_args_rejected(tmp_path: Path, argv_tail: list[str]) -> None:
    assert main(["mutate", str(tmp_path), *argv_tail, "--out", str(tmp_path / "o")]) == 3


def test_m5_empty_repo_path_rejected() -> None:
    assert main(["scan", ""]) == 3


def test_m5_env_name_validation_in_sandbox_env(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="非法的环境变量名"):
        _build_sandbox_env(tmp_path, extra_env_names=["FOO=bar"])


def test_m3_low_only_findings_exit_semantics() -> None:
    low = Finding(
        finding_id="F-001", rule_id="MRC006", severity="LOW", certainty="DEFINITE",
        file="t.py", line=1, test_name="test_x", title="t", detail="d",
    )
    assert _compute_exit_code([low], "HIGH") == 0
    assert _compute_exit_code([low], "MED") == 0
    assert _compute_exit_code([low], "LOW") == 2


def test_m8_ts_bool_flip_word_boundary(tmp_path: Path) -> None:
    f = tmp_path / "sample.ts"
    f.write_text(
        "export function a() { const trueish = 1; return trueish; }\n"
        "export function b() { return falsey; }\n"
        "export function c() { return true; }\n"
        "export function d() { return false }\n",
        encoding="utf-8",
    )
    cands = _generate_ts_mutants(f, "sample.ts", None)
    assert [(c.line, c.operator) for c in cands] == [(3, "BOOL_CONST_FLIP"), (4, "BOOL_CONST_FLIP")]
    assert "return false;" in cands[0].mutated_line
    assert "return true }" in cands[1].mutated_line


def test_l3_mixed_language_messages_are_accurate(tmp_path: Path) -> None:
    layout = RepoLayout(root=tmp_path)
    py_target, ts_test = tmp_path / "a.py", tmp_path / "a.test.ts"
    with pytest.raises(RuntimeError, match="语言不一致"):
        _resolve_test_command(layout, test_files=[ts_test], custom_cmd=None, target_files=[py_target])
    with pytest.raises(RuntimeError, match=r"混合语言 --tests"):
        _resolve_test_command(layout, test_files=[py_target, ts_test], custom_cmd=None)
    with pytest.raises(RuntimeError, match=r"混合语言 --target"):
        _resolve_test_command(layout, test_files=None, custom_cmd=None,
                              target_files=[py_target, ts_test])


def test_n1_unreadable_source_files_become_blindspot_not_crash(tmp_path: Path) -> None:
    from mrc.py_indexer import index_python_sources
    from mrc.ts_auditor import audit_ts_tests
    from mrc.ts_indexer import TsRepoIndex, index_ts_sources

    missing_py = tmp_path / "gone.py"
    idx = index_python_sources(tmp_path, [missing_py])
    assert idx.parse_failed_files == ["gone.py"]
    missing_ts = tmp_path / "gone.ts"
    ts_idx = index_ts_sources(tmp_path, [missing_ts])
    assert ts_idx.parse_failed_files == ["gone.ts"]
    res = audit_ts_tests(tmp_path, [tmp_path / "gone.test.ts"], TsRepoIndex())
    assert res.parse_failed_files == ["gone.test.ts"]


def test_n2_deeply_nested_payload_does_not_recursion_crash() -> None:
    from mrc.models import count_nested_unknowns
    from mrc.ts_auditor import parse_js_literal

    payload = parse_js_literal("[" * 3000 + "]" * 3000)
    assert payload.kind == "list"
    assert count_nested_unknowns(payload) >= 1  # depth-capped tail counted as unknown


def test_n3_posonly_param_same_name_kwarg_is_not_duplicate_binding() -> None:
    from mrc.contract import check_call_against_signature
    from mrc.models import CallAssertion, FuncSpec, ParamSpec

    func = FuncSpec(
        name="f", qualified_name="m.f", module_key="m", file="m.py", line=1,
        params=[ParamSpec("a", "posonly"), ParamSpec("kw", "kwarg", has_default=True)],
    )
    assert check_call_against_signature(func, CallAssertion(1, False, {"a"}, False, 1)) is None
    func2 = FuncSpec(
        name="g", qualified_name="m.g", module_key="m", file="m.py", line=1,
        params=[ParamSpec("a", "pos_or_kw")],
    )
    assert check_call_against_signature(func2, CallAssertion(1, False, {"a"}, False, 1)) is not None


def test_n4_target_deleted_by_baseline_marks_error_not_crash(tmp_path: Path) -> None:
    import json

    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text("def add(x):\n    return x + 1\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text("def test_x():\n    assert True\n", encoding="utf-8")
    (repo / "runner.py").write_text(
        "import pathlib\npathlib.Path('app/calc.py').unlink(missing_ok=True)\n", encoding="utf-8"
    )
    out = tmp_path / "out"
    rc = main(["mutate", str(repo), "--target", "app/calc.py",
               "--cmd", f'"{sys.executable}" runner.py', "--out", str(out)])
    assert rc == 1  # inconclusive (all ERROR), not a crash
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert [m["status"] for m in data["mutants"]] == ["ERROR"]


def test_n5_git_missing_and_blindspot_unreadable_do_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mrc.discover as discover
    from mrc.cli import _detect_blindspots
    from mrc.discover import RepoLayout, git_changed_lines

    def _no_git(*_a: object, **_k: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(discover.subprocess, "run", _no_git)
    with pytest.raises(RuntimeError, match="未找到 git"):
        git_changed_lines(tmp_path, "HEAD")
    layout = RepoLayout(root=tmp_path, py_tests=[tmp_path / "gone_test.py"],
                        ts_tests=[tmp_path / "gone.test.ts"])
    assert _detect_blindspots(layout) == []
    assert main(["explain", str(tmp_path), "--out", "", "--finding", "F-001"]) == 3
