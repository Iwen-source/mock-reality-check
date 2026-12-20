"""Python test AST auditor: checks MRC001 through MRC006."""

from __future__ import annotations

import ast
import builtins
import difflib
from dataclasses import dataclass, field
from pathlib import Path

from .contract import check_call_against_signature, check_payload_against_func
from .models import CallAssertion, Finding, FuncSpec, PayloadValue
from .py_indexer import PyRepoIndex, _expr_dotted_name, _expr_short_name

PYTHON_BUILTINS = set(dir(builtins))

EXTERNAL_PREFIXES = {
    "os",
    "sys",
    "time",
    "datetime",
    "pathlib",
    "builtins",
    "requests",
    "httpx",
    "aiohttp",
    "urllib",
    "boto3",
    "redis",
    "sqlalchemy",
    "subprocess",
    "socket",
    "random",
    "uuid",
}

CALL_ASSERT_METHODS = {
    "assert_called_with",
    "assert_called_once_with",
    "assert_any_call",
}

SMOKE_CALL_ONLY_METHODS = {
    "assert_called",
    "assert_called_once",
    "assert_not_called",
}


@dataclass
class BoundMock:
    var_name: str
    target_path: str
    func_spec: FuncSpec | None
    is_class_patch: bool
    class_qname: str | None
    has_autospec: bool
    line: int
    is_internal: bool


@dataclass
class PyAuditResult:
    checked_mocks: int = 0
    resolved_mocks: int = 0
    checked_tests: int = 0
    audited_conftest_files: int = 0
    parse_failed_files: list[str] = field(default_factory=list)
    unknown_payloads: int = 0
    unresolved_targets: int = 0
    conftest_dynamic_mocks: int = 0
    findings: list[Finding] = field(default_factory=list)


KNOWN_PYTEST_FIXTURES: frozenset[str] = frozenset({
    "tmp_path",
    "tmp_path_factory",
    "tmpdir",
    "tmpdir_factory",
    "monkeypatch",
    "capsys",
    "capfd",
    "capsysbinary",
    "capfdbinary",
    "caplog",
    "request",
    "mocker",
    "pytestconfig",
    "recwarn",
    "doctest_namespace",
    "cache",
    "record_property",
    "record_testsuite_property",
})


def audit_python_tests(
    root: Path,
    test_files: list[Path],
    index: PyRepoIndex,
    changed_lines: dict[str, set[int]] | None = None,
    conftest_files: list[Path] | None = None,
) -> PyAuditResult:
    result = PyAuditResult()
    seq = 1

    changed_source_files: set[str] = set()
    if changed_lines is not None:
        indexed_source_files = {f.file for f in index.functions.values()} | {s.file for s in index.schemas.values()}
        changed_source_files = set(changed_lines.keys()) & indexed_source_files

    def add_finding(
        rule_id: str,
        severity: str,
        certainty: str,
        rel_file: str,
        line: int,
        test_name: str,
        title: str,
        detail: str,
        target_ref: str | None = None,
        fix_hint: str = "",
    ) -> None:
        nonlocal seq
        if changed_lines is not None:
            # Keep contract-drift findings triggered by a modified source file even when the test file itself was untouched.
            target_file = target_ref.split(":")[0] if target_ref and ":" in target_ref else None
            hit_changed_source = (
                rule_id in ("MRC001", "MRC002", "MRC003")
                and (
                    (target_file is not None and target_file in changed_source_files)
                    or (target_file is None and bool(changed_source_files) and rule_id == "MRC001")
                )
            )
            if not hit_changed_source:
                if rel_file not in changed_lines:
                    return
                allowed_lines = changed_lines[rel_file]
                if allowed_lines and line not in allowed_lines:
                    return
        result.findings.append(
            Finding(
                finding_id=f"F-{seq:03d}",
                rule_id=rule_id,
                severity=severity,
                certainty=certainty,
                file=rel_file,
                line=line,
                test_name=test_name,
                title=title,
                detail=detail,
                target_ref=target_ref,
                fix_hint=fix_hint,
            )
        )
        seq += 1

    for path in test_files:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
        if changed_lines is not None and rel not in changed_lines and not changed_source_files:
            continue
        try:
            src = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src, filename=str(path))
        except SyntaxError:
            result.parse_failed_files.append(rel)
            continue

        imports = _collect_file_imports(tree)
        local_defs = _collect_local_func_defs(tree)
        file_fixtures = _collect_fixture_names(tree)
        py_assert_helpers = _collect_py_assertion_helpers(tree)
        for test_node, cls_name in _iter_test_functions(tree):
            test_label = f"{cls_name}.{test_node.name}" if cls_name else test_node.name
            result.checked_tests += 1
            _audit_single_test(
                test_node,
                test_label,
                rel,
                imports,
                local_defs,
                file_fixtures,
                py_assert_helpers,
                index,
                result,
                add_finding,
                check_assertions=True,
            )

    # P1-01: Audit conftest.py files for mock configuration (skip assertion-hollowness rules)
    for cf_path in conftest_files or []:
        rel = cf_path.resolve().relative_to(root.resolve()).as_posix()
        if changed_lines is not None and rel not in changed_lines and not changed_source_files:
            continue
        try:
            src = cf_path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src, filename=str(cf_path))
        except SyntaxError:
            result.parse_failed_files.append(rel)
            continue
        result.audited_conftest_files += 1
        imports = _collect_file_imports(tree)
        local_defs = _collect_local_func_defs(tree)
        file_fixtures = _collect_fixture_names(tree)
        for fn_node in tree.body:
            if isinstance(fn_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _audit_single_test(
                    fn_node,
                    f"conftest:{fn_node.name}",
                    rel,
                    imports,
                    local_defs,
                    file_fixtures,
                    set(),
                    index,
                    result,
                    add_finding,
                    check_assertions=False,
                )
            elif isinstance(fn_node, ast.ClassDef):
                for item in fn_node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        _audit_single_test(
                            item,
                            f"conftest:{fn_node.name}.{item.name}",
                            rel,
                            imports,
                            local_defs,
                            file_fixtures,
                            set(),
                            index,
                            result,
                            add_finding,
                            check_assertions=False,
                        )
        # Detect module-level `patch(...).start()` in conftest as dynamic blindspot
        for top_node in tree.body:
            if not isinstance(top_node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                for sub in ast.walk(top_node):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "start":
                        result.conftest_dynamic_mocks += 1

    return result


def _collect_local_func_defs(tree: ast.Module) -> set[str]:
    return {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _collect_fixture_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                dname = _expr_dotted_name(target) or ""
                if dname.endswith("fixture"):
                    names.add(node.name)
                    break
    return names


def _collect_file_imports(tree: ast.Module) -> dict[str, str]:
    imports: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports[alias.asname or alias.name.split(".")[0]] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.name != "*":
                    imports[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return imports


def _collect_py_assertion_helpers(tree: ast.Module) -> set[str]:
    """Find non-test helper functions/methods in the test file that execute assert / raises / self.assert*."""
    helpers: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("test_"):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Assert):
                    helpers.add(node.name)
                    break
                if isinstance(sub, ast.Call):
                    if _is_pytest_raises(sub):
                        helpers.add(node.name)
                        break
                    if isinstance(sub.func, ast.Attribute) and sub.func.attr.startswith("assert"):
                        helpers.add(node.name)
                        break
    return helpers


def _is_validator_or_parser_call(call: ast.Call) -> bool:
    dotted = (_expr_dotted_name(call.func) or "").lower()
    leaf = (_expr_short_name(call.func) or "").lower()
    if dotted in ("json.loads", "json.load", "ast.parse", "tomllib.loads", "yaml.safe_load", "compile"):
        return True
    return leaf.startswith(("validate_", "verify_", "assert_", "check_")) or leaf in (
        "validate",
        "model_validate",
        "model_validate_json",
        "parse_obj",
        "full_clean",
    )


def _iter_test_functions(tree: ast.Module) -> list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str | None]]:
    out: list[tuple[ast.FunctionDef | ast.AsyncFunctionDef, str | None]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            out.append((node, None))
        elif isinstance(node, ast.ClassDef) and (node.name.startswith("Test") or node.name.endswith("Tests")):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
                    out.append((item, node.name))
    return out


def _audit_single_test(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    test_label: str,
    rel_file: str,
    imports: dict[str, str],
    local_defs: set[str],
    file_fixtures: set[str],
    py_assert_helpers: set[str],
    index: PyRepoIndex,
    result: PyAuditResult,
    add_finding,
    check_assertions: bool = True,
) -> None:
    mocks: dict[str, BoundMock] = {}

    def register_patch(
        var_name: str | None,
        target_path: str,
        call_node: ast.Call,
        line: int,
    ) -> BoundMock | None:
        result.checked_mocks += 1
        is_internal = _is_internal_target(target_path, index)
        exists, fspec, is_cls, cls_qname = _resolve_patch_target(target_path, index)
        has_spec = _call_has_autospec(call_node)

        if is_internal and not exists:
            mod_part, _, attr_part = target_path.rpartition(".")
            has_create = _call_has_create_true(call_node)
            certainty = "POSSIBLE" if has_create else "DEFINITE"
            create_note = "（检测到 `create=True` 显式创建属性，请确认目标符号本应存在）" if has_create else ""
            add_finding(
                "MRC001",
                "HIGH",
                certainty,
                rel_file,
                line,
                test_label,
                f"幽灵 Patch 目标：`{target_path}` 不存在",
                f"模块 `{mod_part}` 中既未定义也未导入符号 `{attr_part}`，Mock 命中了不存在的幻觉符号或已重构的旧路径。{create_note}",
                fix_hint="检查被测模块实际导入的符号名，并添加 `autospec=True` 防止静默伪造属性。",
            )
            result.unresolved_targets += 1
            return None

        if not is_internal and not exists:
            typo_pkg = _find_typo_internal_top_pkg(target_path, index)
            if typo_pkg:
                top_given = target_path.split(".")[0]
                add_finding(
                    "MRC001",
                    "HIGH",
                    "POSSIBLE",
                    rel_file,
                    line,
                    test_label,
                    f"疑似拼错仓库包名的幽灵 Patch：`{target_path}`（`{top_given}` -> 疑似 `{typo_pkg}`）",
                    f"Patch 顶层模块 `{top_given}` 不在仓库模块与常见外部库列表中，且与仓库内顶层包 `{typo_pkg}` 高度相似。",
                    fix_hint=f"核对是否将 `{typo_pkg}` 拼写为 `{top_given}`。",
                )
                result.unresolved_targets += 1
                return None

        if is_internal and not has_spec:
            tref = f"{fspec.file}:{fspec.line}" if fspec else None
            add_finding(
                "MRC004",
                "MED",
                "DEFINITE",
                rel_file,
                line,
                test_label,
                f"无规格约束 Mock：`{target_path}` 未启用 `autospec=True`",
                "内部符号 Patch 未绑定 `autospec=True` / `spec_set`，即使后续真实函数签名增删参数或重命名方法，Mock 也会静默放行。",
                target_ref=tref,
                fix_hint="在 `patch(...)` 中显式添加 `autospec=True`。",
            )

        if fspec or is_cls:
            result.resolved_mocks += 1
        else:
            result.unresolved_targets += 1

        bm = BoundMock(
            var_name=var_name or "",
            target_path=target_path,
            func_spec=fspec,
            is_class_patch=is_cls,
            class_qname=cls_qname,
            has_autospec=has_spec,
            line=line,
            is_internal=is_internal,
        )
        if var_name:
            mocks[var_name] = bm

        # Check inline `return_value=...` or `side_effect=[...]` in patch(...) call
        if fspec:
            _check_inline_patch_kwargs(call_node, fspec, rel_file, test_label, index, result, add_finding)
        return bm

    # 1. Inspect `@patch(...)` decorators (bind bottom-up to non-self, non-fixture parameters)
    patch_decorators: list[tuple[str, ast.Call]] = []
    for dec in reversed(node.decorator_list):
        if isinstance(dec, ast.Call):
            target = _extract_patch_call_target(dec, imports, local_defs)
            if target:
                patch_decorators.append((target, dec))

    known_fixtures = KNOWN_PYTEST_FIXTURES | file_fixtures
    non_self_params = [a.arg for a in node.args.args if a.arg not in ("self", "cls")]
    non_fixture_params = [p for p in non_self_params if p not in known_fixtures]
    bind_params = non_fixture_params if len(non_fixture_params) >= len(patch_decorators) else non_self_params
    for idx_d, (target, dec_call) in enumerate(patch_decorators):
        pname = bind_params[idx_d] if idx_d < len(bind_params) else None
        register_patch(pname, target, dec_call, dec_call.lineno)

    # 2. Walk statements for `with patch(...) as m:`, `m = mocker.patch(...)`, `monkeypatch.setattr(...)`,
    #    attribute `return_value` assignments, call signature assertions, and real assertions.
    real_value_assertions = 0
    tautological_assertions = 0
    existence_only_assertions = 0
    mock_call_only_assertions = 0
    has_raises_guard = False
    has_validator_call = False
    direct_mock_calls: set[str] = set()
    non_mock_calls = 0

    for child in ast.walk(node):
        # Context manager: `with patch(...) as m:`
        if isinstance(child, (ast.With, ast.AsyncWith)):
            for item in child.items:
                if isinstance(item.context_expr, ast.Call):
                    target = _extract_patch_call_target(item.context_expr, imports, local_defs)
                    if target:
                        vname = item.optional_vars.id if isinstance(item.optional_vars, ast.Name) else None
                        register_patch(vname, target, item.context_expr, item.context_expr.lineno)
                    elif _is_pytest_raises(item.context_expr):
                        has_raises_guard = True

        # Assignment: `m = patch(...)` or `m.return_value = ...` or `m.return_value.foo.return_value = ...`
        elif isinstance(child, ast.Assign):
            if isinstance(child.value, ast.Call):
                target = _extract_patch_call_target(child.value, imports, local_defs)
                if target:
                    vname = child.targets[0].id if child.targets and isinstance(child.targets[0], ast.Name) else None
                    register_patch(vname, target, child.value, child.value.lineno)
                    continue
                # Track `inst = mock_cls.return_value` or `res = mock_fn()`
                dotted_fn = _expr_dotted_name(child.value.func)
                if dotted_fn and dotted_fn in mocks and child.targets and isinstance(child.targets[0], ast.Name):
                    direct_mock_calls.add(dotted_fn)

            for tgt in child.targets:
                if isinstance(tgt, ast.Attribute) and tgt.attr in ("return_value", "side_effect"):
                    fspec = _resolve_mock_attr_func(tgt.value, mocks, index)
                    if fspec:
                        _validate_assigned_payload(
                            tgt.attr,
                            child.value,
                            fspec,
                            rel_file,
                            child.lineno,
                            test_label,
                            index,
                            result,
                            add_finding,
                        )
                # Track alias `mock_inst = mock_cls.return_value`
                if isinstance(tgt, ast.Name) and isinstance(child.value, ast.Attribute) and child.value.attr == "return_value":
                    if isinstance(child.value.value, ast.Name) and child.value.value.id in mocks:
                        parent = mocks[child.value.value.id]
                        if parent.is_class_patch and parent.class_qname:
                            mocks[tgt.id] = parent

        # Expression statement calls: `monkeypatch.setattr(...)`, `mock.assert_called_once_with(...)`, etc.
        elif isinstance(child, ast.Call):
            mp_info = _extract_monkeypatch_setattr(child, imports)
            if mp_info:
                target_path, val_expr = mp_info
                bm = register_patch(None, target_path, child, child.lineno)
                if bm and bm.func_spec and val_expr is not None:
                    # e.g. `monkeypatch.setattr(svc, "get_user", lambda uid: {"bad": 1})`
                    if isinstance(val_expr, ast.Lambda):
                        payload = _ast_to_payload(val_expr.body)
                        _emit_payload_issues(bm.func_spec, payload, rel_file, child.lineno, test_label, index, result, add_finding)
                continue

            if _is_pytest_raises(child):
                has_raises_guard = True
                continue

            short_callee = _expr_short_name(child.func)
            if short_callee in py_assert_helpers:
                real_value_assertions += 1
            elif _is_validator_or_parser_call(child):
                has_validator_call = True

            # Check `mock_fn.assert_called_once_with(...)`
            if isinstance(child.func, ast.Attribute):
                mname = child.func.attr
                if mname in CALL_ASSERT_METHODS:
                    mock_call_only_assertions += 1
                    fspec = _resolve_mock_attr_func(child.func.value, mocks, index)
                    if fspec:
                        ca = _build_call_assertion(child)
                        sig_err = check_call_against_signature(fspec, ca, bound_method=True)
                        if sig_err:
                            add_finding(
                                "MRC003",
                                "HIGH",
                                "DEFINITE",
                                rel_file,
                                child.lineno,
                                test_label,
                                f"Mock 调用断言与真实函数签名冲突：`{fspec.name}`",
                                sig_err,
                                target_ref=f"{fspec.file}:{fspec.line}",
                                fix_hint="同步更新测试中的调用参数断言并开启 `autospec=True`。",
                            )
                    continue
                if mname in SMOKE_CALL_ONLY_METHODS:
                    mock_call_only_assertions += 1
                    continue
                # unittest `self.assertEqual(...)` etc.
                if mname.startswith("assert") and isinstance(child.func.value, ast.Name) and child.func.value.id == "self":
                    if mname in ("assertIsNotNone", "assertTrue") and len(child.args) == 1:
                        if isinstance(child.args[0], ast.Constant) and child.args[0].value is True:
                            tautological_assertions += 1
                        else:
                            existence_only_assertions += 1
                    else:
                        real_value_assertions += 1
                    continue

            # Track direct invocation of mocked object vs real SUT calls
            callee = _expr_dotted_name(child.func)
            root_callee = callee.split(".")[0] if callee else ""
            if callee in mocks or root_callee in mocks:
                if callee in mocks:
                    direct_mock_calls.add(callee)
                    bm = mocks[callee]
                    if bm.func_spec:
                        ca = _build_call_assertion(child)
                        sig_err = check_call_against_signature(bm.func_spec, ca, bound_method=True)
                        if sig_err:
                            add_finding(
                                "MRC003",
                                "HIGH",
                                "DEFINITE",
                                rel_file,
                                child.lineno,
                                test_label,
                                f"测试直接以非法参数调用了 Mock 对象：`{bm.func_spec.name}`",
                                sig_err,
                                target_ref=f"{bm.func_spec.file}:{bm.func_spec.line}",
                                fix_hint="不要直接调用 Mock 对象，应调用真实被测函数（SUT）。",
                            )
            elif not _is_patch_helper_call(child) and callee not in PYTHON_BUILTINS:
                non_mock_calls += 1

        # `assert ...` statements
        elif isinstance(child, ast.Assert):
            kind = _classify_assert(child.test)
            if kind == "tautology":
                tautological_assertions += 1
            elif kind == "existence":
                existence_only_assertions += 1
            else:
                real_value_assertions += 1

    if not check_assertions:
        return

    # 3. MRC005: Self-Mocking / Tautological SUT test
    if direct_mock_calls and non_mock_calls == 0:
        add_finding(
            "MRC005",
            "HIGH",
            "DEFINITE",
            rel_file,
            node.lineno,
            test_label,
            "自娱自乐型自 Mock：测试仅直接调用了 Mock 对象本身",
            f"测试 `{test_label}` 构造了 Mock `{sorted(direct_mock_calls)}` 并直接调用它断言返回值，全程未执行任何真实业务函数。",
            fix_hint="移除对被测函数自身的 Patch，改为调用真实被测函数并仅隔离下游外部依赖。",
        )
    else:
        # Also detect when test_<func_name> patches `<module>.<func_name>` itself and calls it via imported symbol
        sut_guess = node.name[5:] if node.name.startswith("test_") else ""
        if sut_guess:
            for bm in mocks.values():
                patched_leaf = bm.target_path.split(".")[-1]
                if patched_leaf == sut_guess and non_mock_calls <= 1 and _test_calls_name(node, patched_leaf):
                    add_finding(
                        "MRC005",
                        "HIGH",
                        "POSSIBLE",
                        rel_file,
                        bm.line,
                        test_label,
                        f"疑似把被测函数自身 `{patched_leaf}` 给 Mock 掉了",
                        f"测试名为 `{node.name}`，却对同名函数 `{bm.target_path}` 进行了 Patch 并在测试体内直接调用 `{patched_leaf}(...)`。",
                        fix_hint="仅 Mock 被测函数的下游依赖，切勿 Mock 被测函数本身。",
                    )

    # 4. MRC006: Hollow / Zero / Weak assertions
    total_asserts = real_value_assertions + tautological_assertions + existence_only_assertions + mock_call_only_assertions
    if total_asserts == 0 and not has_raises_guard:
        if not mocks and has_validator_call:
            return
        add_finding(
            "MRC006",
            "HIGH",
            "DEFINITE",
            rel_file,
            node.lineno,
            test_label,
            "零断言空壳测试",
            f"测试 `{test_label}` 不包含任何 `assert` 或异常断言（`pytest.raises`），只要代码不抛未捕获异常就永远绿灯。",
            fix_hint="对返回值关键业务字段或状态变更添加精确断言。",
        )
    elif tautological_assertions > 0 and real_value_assertions == 0 and not has_raises_guard:
        add_finding(
            "MRC006",
            "HIGH",
            "DEFINITE",
            rel_file,
            node.lineno,
            test_label,
            "永真恒等式假断言（如 `assert True`）",
            f"测试 `{test_label}` 仅包含恒真断言，完全无法拦截任何业务回归。",
            fix_hint="删除恒真占位符，断言真实业务计算结果。",
        )
    elif real_value_assertions == 0 and not has_raises_guard and mocks and (existence_only_assertions > 0 or mock_call_only_assertions > 0):
        detail = (
            "仅包含 `is not None` 存在性检查"
            if existence_only_assertions > 0 and mock_call_only_assertions == 0
            else "仅断言了 Mock 是否被调用或 `is not None`，未校验任何业务输出值或状态变更"
        )
        add_finding(
            "MRC006",
            "MED",
            "DEFINITE",
            rel_file,
            node.lineno,
            test_label,
            f"弱断言测试：{detail}",
            f"测试 `{test_label}` 配置了 Mock 依赖，但{detail}，业务逻辑算错结果时测试依然通过。",
            fix_hint="补充对业务返回值字段或落库状态的精确值断言。",
        )


def _extract_patch_call_target(
    call: ast.Call,
    imports: dict[str, str],
    local_defs: set[str] | None = None,
) -> str | None:
    dotted = _expr_dotted_name(call.func)
    if not dotted:
        return None
    parts = dotted.split(".")
    head = parts[0]
    rest = ".".join(parts[1:])

    # Resolve imported alias (e.g. `from unittest.mock import patch as p` -> `unittest.mock.patch`)
    if head in imports:
        resolved = f"{imports[head]}.{rest}" if rest else imports[head]
    else:
        # Guard against local `def patch(...)` shadowing unittest.mock.patch
        if local_defs and head in local_defs:
            return None
        resolved = dotted

    # `patch("a.b.c")`, `mock.patch("a.b.c")`, `unittest.mock.patch("a.b.c")`, `mocker.patch("a.b.c")`
    if resolved in ("patch", "mock.patch", "unittest.mock.patch", "mocker.patch"):
        if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
            return call.args[0].value
    # `patch.object(mod_or_cls, "attr")`, `mocker.patch.object(mod_or_cls, "attr")`
    if resolved in ("patch.object", "mock.patch.object", "unittest.mock.patch.object", "mocker.patch.object"):
        if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
            obj_name = _expr_dotted_name(call.args[0])
            if obj_name:
                root = obj_name.split(".")[0]
                resolved_root = imports.get(root, root)
                obj_rest = ".".join(obj_name.split(".")[1:])
                prefix = f"{resolved_root}.{obj_rest}" if obj_rest else resolved_root
                return f"{prefix}.{call.args[1].value}"
    return None


def _extract_monkeypatch_setattr(call: ast.Call, imports: dict[str, str]) -> tuple[str, ast.expr | None] | None:
    dotted = _expr_dotted_name(call.func)
    if dotted != "monkeypatch.setattr":
        return None
    # Form 1: monkeypatch.setattr("a.b.c", val)
    if len(call.args) >= 2 and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
        return call.args[0].value, call.args[1]
    # Form 2: monkeypatch.setattr(obj, "attr", val)
    if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
        obj_name = _expr_dotted_name(call.args[0])
        if obj_name:
            root = obj_name.split(".")[0]
            resolved_root = imports.get(root, root)
            rest = ".".join(obj_name.split(".")[1:])
            prefix = f"{resolved_root}.{rest}" if rest else resolved_root
            val = call.args[2] if len(call.args) >= 3 else None
            return f"{prefix}.{call.args[1].value}", val
    return None


def _is_internal_target(target_path: str, index: PyRepoIndex) -> bool:
    parts = target_path.split(".")
    # Check repo-known modules/classes FIRST so a repo-local module (e.g. `time.py`) is not skipped by EXTERNAL_PREFIXES
    for i in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:i])
        if prefix in index.known_modules or prefix in index.classes:
            return True
    top = parts[0]
    if top in EXTERNAL_PREFIXES:
        return False
    return False


def _find_typo_internal_top_pkg(target_path: str, index: PyRepoIndex) -> str | None:
    """Detect probable misspelled top-level repo package names without false-flagging third-party libraries."""
    top = target_path.split(".")[0]
    if not top or top in EXTERNAL_PREFIXES or len(top) < 3:
        return None
    known_tops = sorted({m.split(".")[0] for m in index.known_modules if m})
    if top in known_tops:
        return None
    matches = difflib.get_close_matches(top, known_tops, n=1, cutoff=0.72)
    return matches[0] if matches else None


def _call_has_create_true(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg == "create" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return True
    return False


def _resolve_patch_target(target_path: str, index: PyRepoIndex) -> tuple[bool, FuncSpec | None, bool, str | None]:
    """Return (exists, FuncSpec | None, is_class_patch, class_qname)."""
    if target_path in index.functions:
        return True, index.functions[target_path], False, None
    if target_path in index.classes:
        return True, None, True, target_path

    mod_part, _, attr_part = target_path.rpartition(".")
    if mod_part in index.module_symbols:
        syms = index.module_symbols[mod_part]
        if attr_part in syms:
            resolved = syms[attr_part]
            if resolved in index.functions:
                return True, index.functions[resolved], False, None
            if resolved in index.classes:
                return True, None, True, resolved
            return True, None, False, None
        return False, None, False, None

    if mod_part in index.classes:
        if attr_part in index.classes[mod_part]:
            return True, index.functions.get(target_path), False, None
        return False, None, False, None

    return False, None, False, None


def _call_has_autospec(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg in ("autospec", "spec", "spec_set"):
            if isinstance(kw.value, ast.Constant) and kw.value.value in (False, None):
                return False
            return True
    return False


def _check_inline_patch_kwargs(
    call: ast.Call,
    fspec: FuncSpec,
    rel_file: str,
    test_label: str,
    index: PyRepoIndex,
    result: PyAuditResult,
    add_finding,
) -> None:
    for kw in call.keywords:
        if kw.arg in ("return_value", "side_effect"):
            _validate_assigned_payload(kw.arg, kw.value, fspec, rel_file, call.lineno, test_label, index, result, add_finding)


def _resolve_mock_attr_func(expr: ast.expr, mocks: dict[str, BoundMock], index: PyRepoIndex) -> FuncSpec | None:
    # Direct mock variable: `mock_fn`
    if isinstance(expr, ast.Name) and expr.id in mocks:
        return mocks[expr.id].func_spec

    # Chained on patched class: `mock_cls.return_value.charge` or `mock_inst.charge`
    if isinstance(expr, ast.Attribute):
        method_name = expr.attr
        base = expr.value
        if isinstance(base, ast.Attribute) and base.attr == "return_value" and isinstance(base.value, ast.Name):
            bm = mocks.get(base.value.id)
            if bm and bm.is_class_patch and bm.class_qname:
                return index.functions.get(f"{bm.class_qname}.{method_name}")
        if isinstance(base, ast.Name) and base.id in mocks:
            bm = mocks[base.id]
            if bm.is_class_patch and bm.class_qname:
                return index.functions.get(f"{bm.class_qname}.{method_name}")
    return None


def _validate_assigned_payload(
    attr_kind: str,
    val_expr: ast.expr,
    fspec: FuncSpec,
    rel_file: str,
    line: int,
    test_label: str,
    index: PyRepoIndex,
    result: PyAuditResult,
    add_finding,
) -> None:
    if attr_kind == "side_effect":
        # Only check list/tuple of return values (ignore Exception classes/instances or callables)
        if not isinstance(val_expr, (ast.List, ast.Tuple)):
            result.unknown_payloads += 1
            return
        for elt in val_expr.elts:
            if _looks_like_exception(elt):
                continue
            payload = _ast_to_payload(elt)
            _emit_payload_issues(fspec, payload, rel_file, line, test_label, index, result, add_finding)
        return

    payload = _ast_to_payload(val_expr)
    _emit_payload_issues(fspec, payload, rel_file, line, test_label, index, result, add_finding)


def _emit_payload_issues(
    fspec: FuncSpec,
    payload: PayloadValue,
    rel_file: str,
    line: int,
    test_label: str,
    index: PyRepoIndex,
    result: PyAuditResult,
    add_finding,
) -> None:
    if payload.kind == "unknown":
        result.unknown_payloads += 1
        return
    # Count nested unknown values inside dict/attr_bag payloads so they are not silently swallowed
    nested_unk = _count_nested_unknowns(payload)
    if nested_unk:
        result.unknown_payloads += nested_unk
    issues = check_payload_against_func(fspec, payload, index.schemas)
    for certainty, msg in issues:
        add_finding(
            "MRC002",
            "HIGH",
            certainty,
            rel_file,
            line,
            test_label,
            f"Mock 返回值与真实契约漂移：`{fspec.name}`",
            msg,
            target_ref=f"{fspec.file}:{fspec.line}",
            fix_hint=f"对照 `{fspec.file}:{fspec.line}` 的真实返回模型构造完整合法载荷，或改用契约工厂函数生成测试数据。",
        )


def _count_nested_unknowns(payload: PayloadValue) -> int:
    cnt = 0
    for val in payload.dict_entries.values():
        if val.kind == "unknown":
            cnt += 1
        else:
            cnt += _count_nested_unknowns(val)
    for item in payload.list_items:
        if item.kind == "unknown":
            cnt += 1
        else:
            cnt += _count_nested_unknowns(item)
    return cnt


def _looks_like_exception(expr: ast.expr) -> bool:
    name = _expr_short_name(expr.func) if isinstance(expr, ast.Call) else _expr_short_name(expr)
    return bool(name) and (name.endswith("Error") or name.endswith("Exception") or name in ("Exception", "BaseException"))


def _ast_to_payload(expr: ast.expr) -> PayloadValue:
    if isinstance(expr, ast.Constant):
        v = expr.value
        if v is None:
            return PayloadValue(kind="primitive", type_tag="none", literal_val=None, line=expr.lineno)
        if isinstance(v, bool):
            return PayloadValue(kind="primitive", type_tag="bool", literal_val=v, line=expr.lineno)
        if isinstance(v, int):
            return PayloadValue(kind="primitive", type_tag="int", literal_val=v, line=expr.lineno)
        if isinstance(v, float):
            return PayloadValue(kind="primitive", type_tag="float", literal_val=v, line=expr.lineno)
        if isinstance(v, str):
            return PayloadValue(kind="primitive", type_tag="str", literal_val=v, line=expr.lineno)

    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.USub) and isinstance(expr.operand, ast.Constant):
        if isinstance(expr.operand.value, int) and not isinstance(expr.operand.value, bool):
            return PayloadValue(kind="primitive", type_tag="int", literal_val=-expr.operand.value, line=expr.lineno)
        if isinstance(expr.operand.value, float):
            return PayloadValue(kind="primitive", type_tag="float", literal_val=-expr.operand.value, line=expr.lineno)

    if isinstance(expr, ast.Dict):
        # If dict contains `**spread`, treat as unknown to avoid false positives on missing keys
        if any(k is None for k in expr.keys):
            return PayloadValue(kind="unknown", type_tag="any", line=expr.lineno)
        entries: dict[str, PayloadValue] = {}
        for k, v in zip(expr.keys, expr.values):
            if isinstance(k, ast.Constant) and isinstance(k.value, str):
                entries[k.value] = _ast_to_payload(v)
        return PayloadValue(kind="dict", type_tag="dict", dict_entries=entries, line=expr.lineno)

    if isinstance(expr, ast.Call):
        short_fn = _expr_short_name(expr.func)
        if short_fn == "dict" and not expr.args:
            if any(kw.arg is None for kw in expr.keywords):
                return PayloadValue(kind="unknown", type_tag="any", line=expr.lineno)
            entries = {kw.arg: _ast_to_payload(kw.value) for kw in expr.keywords if kw.arg}
            return PayloadValue(kind="dict", type_tag="dict", dict_entries=entries, line=expr.lineno)
        if short_fn == "SimpleNamespace":
            if any(kw.arg is None for kw in expr.keywords):
                return PayloadValue(kind="unknown", type_tag="any", line=expr.lineno)
            entries = {kw.arg: _ast_to_payload(kw.value) for kw in expr.keywords if kw.arg}
            return PayloadValue(kind="attr_bag", type_tag="SimpleNamespace", dict_entries=entries, line=expr.lineno)
        if short_fn in ("MagicMock", "Mock", "AsyncMock"):
            mock_meta_kwargs = {"spec", "spec_set", "autospec", "wraps", "name", "side_effect", "return_value", "unsafe"}
            data_kws = [kw for kw in expr.keywords if kw.arg and kw.arg not in mock_meta_kwargs]
            if data_kws:
                entries = {kw.arg: _ast_to_payload(kw.value) for kw in data_kws if kw.arg}
                return PayloadValue(kind="partial_mock_bag", type_tag=short_fn, dict_entries=entries, line=expr.lineno)

    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        items = [_ast_to_payload(e) for e in expr.elts]
        return PayloadValue(kind="list", type_tag="list", list_items=items, line=expr.lineno)

    return PayloadValue(kind="unknown", type_tag="any", line=getattr(expr, "lineno", 0))


def _build_call_assertion(call: ast.Call) -> CallAssertion:
    has_star = any(isinstance(a, ast.Starred) for a in call.args)
    pos_count = sum(1 for a in call.args if not isinstance(a, ast.Starred))
    has_dstar = any(kw.arg is None for kw in call.keywords)
    kw_names = {kw.arg for kw in call.keywords if kw.arg is not None}
    return CallAssertion(
        pos_count=pos_count,
        has_star_args=has_star,
        kw_names=kw_names,
        has_double_star=has_dstar,
        line=call.lineno,
    )


def _is_pytest_raises(call: ast.Call) -> bool:
    dotted = _expr_dotted_name(call.func)
    return dotted in ("pytest.raises", "raises", "self.assertRaises")


def _is_patch_helper_call(call: ast.Call) -> bool:
    dotted = _expr_dotted_name(call.func) or ""
    return any(
        dotted.startswith(p)
        for p in ("patch", "mock.", "unittest.mock.", "mocker.", "MagicMock", "AsyncMock", "Mock", "monkeypatch.")
    )


def _classify_assert(test_expr: ast.expr) -> str:
    # Constant truthy: `assert True`, `assert 1`
    if isinstance(test_expr, ast.Constant) and bool(test_expr.value):
        return "tautology"
    if isinstance(test_expr, ast.Compare) and len(test_expr.ops) == 1:
        op = test_expr.ops[0]
        right = test_expr.comparators[0]
        # `assert x == x` (exclude `f(x) == f(x)` which tests determinism / singleton identity)
        if isinstance(op, (ast.Eq, ast.Is)) and ast.dump(test_expr.left) == ast.dump(right):
            if not any(isinstance(sub, ast.Call) for sub in ast.walk(test_expr.left)):
                return "tautology"
        # `assert res is not None` / `assert res != None`
        if isinstance(op, (ast.IsNot, ast.NotEq)) and isinstance(right, ast.Constant) and right.value is None:
            return "existence"
    # Bare `assert res` (just truthiness of a variable name)
    if isinstance(test_expr, ast.Name):
        return "existence"
    return "real"


def _test_calls_name(node: ast.AST, func_name: str) -> bool:
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            if isinstance(child.func, ast.Name) and child.func.id == func_name:
                return True
    return False
