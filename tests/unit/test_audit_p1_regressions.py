"""Regression tests for P1-01 through P1-07 from the systematic audit report."""

from __future__ import annotations

from pathlib import Path

from mrc.contract import check_call_against_signature, check_payload_against_func, type_compatible
from mrc.models import CallAssertion, FieldSpec, FuncSpec, ParamSpec, PayloadValue, SchemaSpec
from mrc.mutator import _generate_py_mutants, _generate_ts_mutants, _is_pytest_command
from mrc.py_auditor import audit_python_tests
from mrc.py_indexer import index_python_sources
from mrc.ts_auditor import audit_ts_tests, load_tsconfig_path_aliases
from mrc.ts_indexer import index_ts_sources
from mrc.ts_lexer import compute_ts_string_spans, extract_balanced, strip_ts_comments


def test_p1_01_contract_literal_bool_none_nested_and_duplicate_args() -> None:
    # 1. Literal bool vs int strict identity
    ok_bool_for_int, _ = type_compatible("literal", PayloadValue("primitive", "bool", True), (1, 2))
    assert not ok_bool_for_int
    ok_int_for_bool, _ = type_compatible("literal", PayloadValue("primitive", "int", 1), (True,))
    assert not ok_int_for_bool
    ok_exact_int, _ = type_compatible("literal", PayloadValue("primitive", "int", 1), (1, 2))
    assert ok_exact_int

    addr_schema = SchemaSpec(
        "Address", "app.Address", "app.py", 1,
        fields={"city": FieldSpec("city", "str", required=True)},
        access_mode="attr",
    )
    user_schema = SchemaSpec(
        "User", "app.User", "app.py", 5,
        fields={"id": FieldSpec("id", "int", required=True), "addr": FieldSpec("addr", "Address", required=True)},
        access_mode="attr",
    )
    schemas = {"app.Address": addr_schema, "Address": addr_schema, "app.User": user_schema, "User": user_schema}

    # 2. Non-Optional return rejects None; Optional allows None
    fn_req = FuncSpec("get_u", "app.get_u", "app", "app.py", 10, return_schema="User", return_allows_none=False)
    issues_none = check_payload_against_func(fn_req, PayloadValue("primitive", "none", None), schemas)
    assert len(issues_none) == 1 and issues_none[0][0] == "DEFINITE"

    fn_opt = FuncSpec("get_u_opt", "app.get_u_opt", "app", "app.py", 12, return_schema="User|none", return_allows_none=True)
    assert check_payload_against_func(fn_opt, PayloadValue("primitive", "none", None), schemas) == []

    fn_list_req = FuncSpec("list_u", "app.list_u", "app", "app.py", 14, return_schema="User", return_is_collection=True, return_allows_none=False)
    assert len(check_payload_against_func(fn_list_req, PayloadValue("primitive", "none", None), schemas)) == 1
    fn_list_opt = FuncSpec("list_u_opt", "app.list_u_opt", "app", "app.py", 16, return_schema="User", return_is_collection=True, return_allows_none=True)
    assert check_payload_against_func(fn_list_opt, PayloadValue("primitive", "none", None), schemas) == []

    # 3. Nested schema enforces access_mode and rejects primitive escape
    nested_dict_payload = PayloadValue(
        "attr_bag", "SimpleNamespace",
        dict_entries={
            "id": PayloadValue("primitive", "int", 1),
            "addr": PayloadValue("dict", "dict", dict_entries={"city": PayloadValue("primitive", "str", "NYC")}),
        },
    )
    nested_issues = check_payload_against_func(fn_req, nested_dict_payload, schemas)
    assert any("AttributeError" in msg for _, msg in nested_issues)

    nested_prim_payload = PayloadValue(
        "attr_bag", "SimpleNamespace",
        dict_entries={
            "id": PayloadValue("primitive", "int", 1),
            "addr": PayloadValue("primitive", "int", 123),
        },
    )
    prim_issues = check_payload_against_func(fn_req, nested_prim_payload, schemas)
    assert any("基础类型" in msg and "Address" in msg for _, msg in prim_issues)

    # 4. Duplicate positional + keyword binding rejected
    fn_sig = FuncSpec(
        "f", "app.f", "app", "app.py", 20,
        params=[ParamSpec("a", "pos_or_kw"), ParamSpec("b", "pos_or_kw", has_default=True)],
    )
    dup_err = check_call_against_signature(
        fn_sig,
        CallAssertion(pos_count=1, has_star_args=False, kw_names={"a"}, has_double_star=False, line=1),
    )
    assert dup_err is not None and "重复绑定" in dup_err


def test_p1_02_py_indexer_nested_return_field_initvar_union_mro_and_property(tmp_path: Path) -> None:
    repo = tmp_path / "idx_repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "m.py").write_text(
        "from dataclasses import InitVar, dataclass, field\n"
        "from typing import Literal, Union\n\n"
        "@dataclass\n"
        "class Left:\n"
        "    shared: str\n\n"
        "@dataclass\n"
        "class Right:\n"
        "    shared: int\n\n"
        "@dataclass\n"
        "class Child(Left, Right):\n"
        "    req_meta: int = field(metadata={'desc': 'x'})\n"
        "    opt_val: int = field(default=1)\n"
        "    init_only: InitVar[str] = 'tmp'\n"
        "    status: Union[None, Literal['ok', 'err']] = None\n\n"
        "    @property\n"
        "    def label(self) -> str:\n"
        "        return self.shared\n\n"
        "def outer():\n"
        "    def inner():\n"
        "        return {'other': 1}\n"
        "    return {'id': 1, 'name': 'alice'}\n\n"
        "def maybe_children() -> Union[list[Child], None]:\n"
        "    return None\n",
        encoding="utf-8",
    )
    idx = index_python_sources(repo, [repo / "pkg" / "__init__.py", repo / "pkg" / "m.py"])
    child = idx.schemas["pkg.m.Child"]
    # MRO: Left takes precedence over Right
    assert child.fields["shared"].type_tag == "str"
    # field(metadata=...) is required; field(default=1) is optional; InitVar excluded
    assert child.fields["req_meta"].required is True
    assert child.fields["opt_val"].required is False
    assert "init_only" not in child.fields
    # Union[None, Literal['ok', 'err']] preserves literals and allows_none
    assert child.fields["status"].literals == ("ok", "err")
    assert "none" in child.fields["status"].type_tag
    # @property stays in classes (for patch existence) but not in callable functions
    assert "label" in idx.classes["pkg.m.Child"]
    assert "pkg.m.Child.label" not in idx.functions
    # Nested def return does not pollute outer inferred_dict_keys
    assert idx.functions["pkg.m.outer"].inferred_dict_keys == {"id", "name"}
    # Union[list[Child], None] keeps element schema & collection + allows_none
    mc = idx.functions["pkg.m.maybe_children"]
    assert mc.return_is_collection is True
    assert mc.return_allows_none is True
    assert mc.return_schema == "pkg.m.Child"


def test_p1_03_py_auditor_monkeypatch_unittest_no_as_dfs_asyncmock_and_alias_mrc005(tmp_path: Path) -> None:
    repo = tmp_path / "aud_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "svc.py").write_text(
        "def calc(x: int) -> int:\n"
        "    return x + 1\n\n"
        "async def fetch(uid: int) -> int:\n"
        "    return uid\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_all.py").write_text(
        "import unittest\n"
        "from unittest.mock import patch, patch as p\n"
        "from app import svc\n\n"
        "def test_monkeypatch_no_mrc004(monkeypatch):\n"
        "    monkeypatch.setattr(svc, 'calc', lambda x: 10)\n"
        "    assert svc.calc(1) == 10\n\n"
        "class TestUnittestAsserts(unittest.TestCase):\n"
        "    def test_strong_assert_true(self):\n"
        "        with patch('app.svc.calc', autospec=True, return_value=10):\n"
        "            res = svc.calc(1)\n"
        "            self.assertTrue(res == 10)\n"
        "    def test_weak_is_not_none_with_msg(self):\n"
        "        with patch('app.svc.calc', autospec=True, return_value=10):\n"
        "            res = svc.calc(1)\n"
        "            self.assertIsNotNone(res, 'should exist')\n\n"
        "def test_patch_without_as_weak_assert():\n"
        "    with patch('app.svc.calc', autospec=True, return_value=2):\n"
        "        res = svc.calc(1)\n"
        "        assert res is not None\n\n"
        "def test_conditional_mocker_dfs(mocker):\n"
        "    if True:\n"
        "        m = mocker.patch('app.svc.calc', autospec=True)\n"
        "    m.return_value = 'wrong_type'\n"
        "    assert svc.calc(1) == 'wrong_type'\n\n"
        "async def test_async_mock_assert_awaited():\n"
        "    with patch('app.svc.fetch', autospec=True) as mf:\n"
        "        await svc.fetch(1)\n"
        "        mf.assert_awaited_once_with(1, 2, 3)\n\n"
        "def test_alias_patch_mrc005():\n"
        "    with p('app.svc.calc', autospec=True, return_value=5) as mc:\n"
        "        assert mc(1) == 5\n",
        encoding="utf-8",
    )
    idx = index_python_sources(repo, [repo / "app" / "__init__.py", repo / "app" / "svc.py"])
    res = audit_python_tests(repo, [repo / "tests" / "test_all.py"], idx)

    by_test: dict[str, list[tuple[str, str]]] = {}
    for f in res.findings:
        by_test.setdefault(f.test_name, []).append((f.rule_id, f.severity))

    assert "test_monkeypatch_no_mrc004" not in by_test
    assert "TestUnittestAsserts.test_strong_assert_true" not in by_test
    assert ("MRC006", "MED") in by_test.get("TestUnittestAsserts.test_weak_is_not_none_with_msg", [])
    assert ("MRC006", "MED") in by_test.get("test_patch_without_as_weak_assert", [])
    assert ("MRC002", "HIGH") in by_test.get("test_conditional_mocker_dfs", [])
    # AsyncMock: catches MRC003 (extra args) and MED weak assert, NOT HIGH zero-assertion!
    async_findings = by_test.get("test_async_mock_assert_awaited", [])
    assert ("MRC003", "HIGH") in async_findings
    assert ("MRC006", "HIGH") not in async_findings
    assert ("MRC005", "HIGH") in by_test.get("test_alias_patch_mrc005", [])


def test_p1_04_conftest_fixture_parametrize_class_patch_kw_new_and_spy(tmp_path: Path) -> None:
    repo = tmp_path / "adv_py"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "svc.py").write_text(
        "def get_count(uid: int) -> int:\n    return uid\n",
        encoding="utf-8",
    )
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def db_session():\n"
        "    return object()\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_adv.py").write_text(
        "import pytest\n"
        "from unittest.mock import patch\n"
        "from app import svc\n\n"
        "def fake_bad(uid):\n"
        "    return 'not_int'\n\n"
        "@pytest.mark.parametrize('x, y', [(1, 2)])\n"
        "@patch('app.svc.get_count', autospec=True)\n"
        "def test_param_and_conftest(db_session, x, y, mock_cnt):\n"
        "    mock_cnt.return_value = 'bad'\n"
        "    assert svc.get_count(x) == 'bad'\n\n"
        "@patch(target='app.svc.get_count', autospec=True)\n"
        "class TestClassPatch:\n"
        "    def test_cls_bound(self, mock_cnt):\n"
        "        mock_cnt.return_value = 'wrong'\n"
        "        assert svc.get_count(1) == 'wrong'\n\n"
        "def test_new_and_monkeypatch_local_fn(monkeypatch):\n"
        "    with patch('app.svc.get_count', autospec=True, new=fake_bad):\n"
        "        assert svc.get_count(1) == 'not_int'\n"
        "    monkeypatch.setattr(svc, 'get_count', fake_bad)\n"
        "    assert svc.get_count(1) == 'not_int'\n\n"
        "def test_mocker_spy_and_patch_dict(mocker):\n"
        "    sp = mocker.spy(svc, 'get_count')\n"
        "    svc.get_count(1)\n"
        "    sp.assert_called_once_with(1, 2)\n"
        "    with patch.dict('os.environ', {'A': '1'}):\n"
        "        assert svc.get_count(1) == 1\n",
        encoding="utf-8",
    )
    idx = index_python_sources(repo, [repo / "app" / "__init__.py", repo / "app" / "svc.py"])
    res = audit_python_tests(
        repo,
        [repo / "tests" / "test_adv.py"],
        idx,
        conftest_files=[repo / "tests" / "conftest.py"],
    )
    by_test: dict[str, list[str]] = {}
    for f in res.findings:
        by_test.setdefault(f.test_name, []).append(f.rule_id)

    assert "MRC002" in by_test.get("test_param_and_conftest", [])
    assert "MRC002" in by_test.get("TestClassPatch.test_cls_bound", [])
    assert by_test.get("test_new_and_monkeypatch_local_fn", []).count("MRC002") == 2
    assert "MRC003" in by_test.get("test_mocker_spy_and_patch_dict", [])
    assert "MRC004" not in by_test.get("test_mocker_spy_and_patch_dict", [])
    assert res.checked_mocks == res.resolved_mocks + res.unresolved_targets


def test_p1_05_ts_lexer_regex_template_nesting_and_string_import_guard(tmp_path: Path) -> None:
    code = (
        "const commentRe = /[/*]/;\n"
        "const urlRe = /https?:\\/\\//;\n"
        'const tpl = `a ${fn("}")} b`;\n'
        "export function survived(a: number): number { return a + 1; }\n"
    )
    stripped = strip_ts_comments(code)
    assert "export function survived" in stripped
    assert "/[/*]/" in stripped
    assert "/https?:\\/\\//" in stripped

    spans = compute_ts_string_spans(stripped)
    assert spans
    body, _ = extract_balanced('{ const s = `a ${fn("}")} b`; return 1; }', 0, "{", "}")
    assert body is not None and "return 1;" in body

    repo = tmp_path / "ts_lex_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "mod.ts").write_text(code, encoding="utf-8")
    (repo / "src" / "mod.test.ts").write_text(
        "import { it, expect } from 'vitest';\n"
        "const fake = \"import { survived } from './mod';\";\n"
        "it('uses real fn', () => {\n"
        "  expect(fake.length).toBeGreaterThan(0);\n"
        "});\n",
        encoding="utf-8",
    )
    idx = index_ts_sources(repo, [repo / "src" / "mod.ts"])
    assert "src/mod::survived" in idx.functions
    res = audit_ts_tests(repo, [repo / "src" / "mod.test.ts"], idx)
    assert res.findings == []


def test_p1_06_ts_let_spy_chains_nested_unknowns_reexport_mixed_tsconfig_and_not(tmp_path: Path) -> None:
    repo = tmp_path / "ts_p1_06"
    (repo / "src").mkdir(parents=True)
    (repo / "tsconfig.base.json").write_text(
        '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"], "@cfg": ["src/config.ts"]}}}\n',
        encoding="utf-8",
    )
    (repo / "tsconfig.json").write_text('{"extends": "./tsconfig.base.json"}\n', encoding="utf-8")
    aliases = load_tsconfig_path_aliases(repo)
    assert any(p == "@/*" for p, _ in aliases)
    assert any(p == "@cfg" for p, _ in aliases)

    (repo / "src" / "config.ts").write_text(
        "export interface Cfg { host: string; port: number; }\n"
        "function loadInternal(env: string): Cfg { return { host: env, port: 80 }; }\n"
        "export { loadInternal as loadCfg };\n"
        "export default function defaultInit(): number { return 1; }\n",
        encoding="utf-8",
    )
    (repo / "src" / "config.test.ts").write_text(
        "import { describe, it, beforeEach, expect, vi } from 'vitest';\n"
        "import defInit, { loadCfg } from '@cfg';\n"
        "import * as cfgMod from '@/config';\n"
        "describe('cfg', () => {\n"
        "  let spy;\n"
        "  beforeEach(() => {\n"
        "    spy = vi.spyOn(cfgMod, 'loadCfg');\n"
        "  });\n"
        "  it('checks reassigned spy and chained mockReturnValueOnce', () => {\n"
        "    const dynHost = getDyn();\n"
        "    spy.mockReturnValueOnce({ host: dynHost, port: 80 }).mockReturnValueOnce({ host: 'ok', badField: 1 });\n"
        "    expect(spy).toHaveBeenCalledWith('prod', 'extra');\n"
        "    expect(defInit()).toBe(1);\n"
        "  });\n"
        "  it.each([[1, Math.max(1, 2)]])('supports nested parens %i', async () => {\n"
        "    await expect(Promise.resolve(undefined)).resolves.not.toBeDefined();\n"
        "  });\n"
        "});\n",
        encoding="utf-8",
    )
    idx = index_ts_sources(repo, [repo / "src" / "config.ts"])
    assert "src/config::loadCfg" in idx.functions

    res = audit_ts_tests(repo, [repo / "src" / "config.test.ts"], idx)
    rules = {(f.rule_id, f.test_name) for f in res.findings}
    # Second chained mockReturnValueOnce catches MRC002, spy catches MRC003
    assert ("MRC002", "checks reassigned spy and chained mockReturnValueOnce") in rules
    assert ("MRC003", "checks reassigned spy and chained mockReturnValueOnce") in rules
    # Nested unknown `dynHost` counted in unknown_payloads
    assert res.unknown_payloads >= 1
    # `it.each` with nested parens parsed (checked_tests == 2) and `resolves.not.toBeDefined()` is NOT weak MRC006
    assert res.checked_tests == 2
    assert not any(f.rule_id == "MRC006" for f in res.findings)


def test_p1_07_pytest_cmd_detection_safe_py_ops_and_ts_u2028_offsets(tmp_path: Path) -> None:
    assert _is_pytest_command(["node", "--test", "tests/pytest_bridge.test.mjs"]) is False
    assert _is_pytest_command(["python", "scripts/pytest_helper.py"]) is False
    assert _is_pytest_command(["python", "-m", "pytest", "-q"]) is True
    assert _is_pytest_command(["pytest.exe", "-q"]) is True

    py_src = tmp_path / "ops.py"
    py_src.write_text(
        "def demo(prefix, items, x, y, root):\n"
        "    a = prefix + '_ok'\n"
        "    b = 'a' * 3\n"
        "    c = [0] * x\n"
        "    d = x * 0\n"
        "    e = '%s' % x\n"
        "    p = root / 'sub'\n"
        "    ok = x in items\n"
        "    q = x / y\n"
        "    r = x // y\n"
        "    m = x % y\n"
        "    t = x * y\n"
        "    return ok\n",
        encoding="utf-8",
    )
    cands = _generate_py_mutants(py_src, "ops.py", None)
    by_line = {c.line: (c.operator, c.mutated_line.strip()) for c in cands}
    # Unsafe fake-kill lines must produce NO ARITH_OP_FLIP mutant
    for unsafe_line in (2, 3, 4, 5, 6, 7):
        assert unsafe_line not in by_line
    assert by_line[8] == ("COND_FLIP", "ok = x not in items")
    assert by_line[9] == ("ARITH_OP_FLIP", "q = x * y")
    assert by_line[10] == ("ARITH_OP_FLIP", "r = x * y")
    assert by_line[11] == ("ARITH_OP_FLIP", "m = x // y")
    assert by_line[12] == ("ARITH_OP_FLIP", "t = x + y")

    ts_src = tmp_path / "u2028.ts"
    ts_src.write_text(
        'const sep = "a\u2028b";\n'
        "export function add(a: number, b: number): number {\n"
        "  return a + b;\n"
        "}\n",
        encoding="utf-8",
    )
    ts_cands = _generate_ts_mutants(ts_src, "u2028.ts", None)
    assert [(c.line, c.operator, c.mutated_line.strip()) for c in ts_cands] == [
        (3, "ARITH_OP_FLIP", "return a - b;")
    ]
