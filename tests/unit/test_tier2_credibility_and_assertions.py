"""Regression tests for Tier 2 (#6-#10, #12): mockRejectedValue, prototype ghost MRC001, TS matrix/extends collision, output sanitization, checked==resolved+unresolved, exact assertions, CRLF, mixed target."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mrc.cli import main
from mrc.discover import RepoLayout
from mrc.mutator import _generate_ts_mutants, _resolve_test_command, _sanitize_output_tail
from mrc.report import _md_code_span, _md_fenced_block
from mrc.ts_auditor import audit_ts_tests
from mrc.ts_indexer import index_ts_sources


def test_tier2_06_07_09_ts_rejected_prototype_ghost_alias_commonjs_extends_collision_and_invariant(tmp_path: Path) -> None:
    repo = tmp_path / "ts_full_repo"
    (repo / "src").mkdir(parents=True)
    # Two files defining `interface Shared` -> ambiguous short name must NOT cross-wire
    (repo / "src" / "a.ts").write_text(
        "export interface Shared { aField: string; }\n"
        "export interface ChildA extends Shared { ownA: number; }\n"
        "export const singleParam = x => x;\n",
        encoding="utf-8",
    )
    (repo / "src" / "b.ts").write_text(
        "export interface Shared { bField: number; }\n"
        "export class Svc {\n"
        "  fetch(id: number): number { return id; }\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "src" / "legacy.js").write_text(
        "module.exports = { oldFn: () => 1 };\n",
        encoding="utf-8",
    )
    (repo / "src" / "b.test.ts").write_text(
        "import { describe, it, expect, vi } from 'vitest';\n"
        "import { Svc } from './b';\n"
        "vi.mock('@/undeclared/mod', () => ({}));\n"
        "describe('svc', () => {\n"
        "  it('checks rejected and ghost prototype', () => {\n"
        "    vi.spyOn(Svc.prototype, 'fetch').mockRejectedValue(new Error('boom'));\n"
        "    vi.spyOn(Svc.prototype, 'nonexistentMethod');\n"
        "    const r = new Svc().fetch(1);\n"
        "    expect(r).toBe(1);\n"
        "  });\n"
        "});\n",
        encoding="utf-8",
    )

    idx = index_ts_sources(repo, [repo / "src" / "a.ts", repo / "src" / "b.ts", repo / "src" / "legacy.js"])
    # 1. Single-param unparenthesized arrow indexed
    assert "src/a::singleParam" in idx.functions
    # 2. Ambiguous short name `Shared` recorded and `ChildA` only gets `aField` (same module), NOT `bField`
    assert "Shared" in idx.ambiguous_schemas
    assert "aField" in idx.schemas["src/a::ChildA"].fields
    assert "bField" not in idx.schemas["src/a::ChildA"].fields
    # 3. CommonJS file counted in unsupported_constructs
    assert idx.unsupported_constructs.get("commonjs_exports_files") == 1

    res = audit_ts_tests(repo, [repo / "src" / "b.test.ts"], idx)
    # 4. Invariant: checked_mocks == resolved_mocks + ts_unresolved_mocks
    assert res.checked_mocks == res.resolved_mocks + res.ts_unresolved_mocks
    # 5. Undeclared @/ counted, mockRejectedValue counted, ghost prototype emits MRC001
    assert res.undeclared_alias_mocks == 1
    assert res.rejected_value_mocks == 1
    assert [(f.rule_id, f.file) for f in res.findings] == [("MRC001", "src/b.test.ts")]


def test_tier2_08_10_output_sanitization_and_markdown_fence_safety() -> None:
    raw = "Authorization: Bearer super_secret_token_12345\napi_key=my_real_key_999\n```python\nprint('hi')\n```"
    sanitized = _sanitize_output_tail(raw)
    assert "super_secret_token_12345" not in sanitized
    assert "my_real_key_999" not in sanitized
    assert "[REDACTED]" in sanitized

    # Inline code span with backticks & pipes
    span = _md_code_span("a `b` | c", escape_pipe=True)
    assert span == "``a `b` \\| c``"
    # Fenced block with embedded ``` uses 4-backtick fence
    block = _md_fenced_block("line1\n```\nline2")
    assert block[0] == "````text"
    assert block[-1] == "````"


def test_tier2_12_crlf_ts_mutator_mixed_targets_and_ts_no_fallback(tmp_path: Path) -> None:
    # CRLF file: line offsets must not drift
    f = tmp_path / "crlf.ts"
    f.write_bytes(b"const s = 'a + b';\r\nexport function f(x: number): number {\r\n  return x + 1;\r\n}\r\n")
    cands = _generate_ts_mutants(f, "crlf.ts", None)
    assert [(c.line, c.operator) for c in cands] == [(3, "ARITH_OP_FLIP")]

    # Mixed py + ts explicit targets must raise RuntimeError
    repo = tmp_path / "mix"
    (repo / "src").mkdir(parents=True)
    py_f = repo / "src" / "a.py"
    ts_f = repo / "src" / "b.ts"
    py_f.write_text("x = 1\n", encoding="utf-8")
    ts_f.write_text("export const y = 1;\n", encoding="utf-8")
    layout = RepoLayout(root=repo, py_tests=[repo / "test_a.py"])
    with pytest.raises(RuntimeError, match="混合语言"):
        _resolve_test_command(layout, test_files=None, custom_cmd=None, target_files=[py_f, ts_f])

    # TS-only target with NO JS runner in package.json must NOT silently fall back to pytest
    assert _resolve_test_command(layout, test_files=None, custom_cmd=None, target_files=[ts_f]) is None


def test_tier2_12_baseline_failure_retains_mutation_meta_details(tmp_path: Path) -> None:
    repo = tmp_path / "bf_meta_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text("def test_fail():\n    assert False\n", encoding="utf-8")

    out_dir = tmp_path / "out_bf_meta"
    code = main(["verify", str(repo), "--out", str(out_dir)])
    assert code == 3
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    meta = data["mutation_meta"]
    assert meta["baseline_failed"] is True
    assert len(meta["passed_env_names"]) > 0
    assert ".env" in meta["dotenv_skipped"]


def test_tier2_12_mixed_py_ts_repo_default_verify_does_not_crash(tmp_path: Path) -> None:
    repo = tmp_path / "mixed_default_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "web").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text("from app.calc import add\ndef test_add():\n    assert add(2, 3) == 5\n", encoding="utf-8")
    (repo / "web" / "ui.ts").write_text("export function inc(x: number): number { return x + 1; }\n", encoding="utf-8")

    out_dir = tmp_path / "out_mix"
    code = main(["verify", str(repo), "--out", str(out_dir)])
    assert code == 0
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert data["metrics"]["killed_mutants"] == 1
    assert "web/ui.ts" in data["mutation_meta"]["skipped_other_lang_sources"]
