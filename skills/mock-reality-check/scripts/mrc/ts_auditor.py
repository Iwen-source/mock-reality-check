"""TypeScript / JavaScript Vitest, Jest, Node:test & Playwright test auditor (MRC001-MRC006)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .contract import check_call_against_signature, check_payload_against_func
from .discover import MAX_SCAN_FILE_BYTES, safe_rel_posix
from .models import CallAssertion, Finding, FuncSpec, PayloadValue, count_nested_unknowns
from .ts_indexer import TsRepoIndex
from .ts_lexer import (
    _split_top_level,
    compute_ts_string_spans,
    extract_balanced,
    in_ts_spans,
    strip_ts_comments,
)

IMPORT_NAMED_RE = re.compile(r"\bimport\s*\{([^}]+)\}\s*from\s*['\"]([^'\"]+)['\"]")
IMPORT_NS_RE = re.compile(r"\bimport\s*\*\s*as\s+([A-Za-z_$][\w$]*)\s+from\s*['\"]([^'\"]+)['\"]")
IMPORT_DEFAULT_RE = re.compile(r"\bimport\s+([A-Za-z_$][\w$]*)\s+from\s*['\"]([^'\"]+)['\"]")
IMPORT_MIXED_NAMED_RE = re.compile(r"\bimport\s+([A-Za-z_$][\w$]*)\s*,\s*\{([^}]+)\}\s*from\s*['\"]([^'\"]+)['\"]")
IMPORT_MIXED_NS_RE = re.compile(r"\bimport\s+([A-Za-z_$][\w$]*)\s*,\s*\*\s*as\s+([A-Za-z_$][\w$]*)\s+from\s*['\"]([^'\"]+)['\"]")
VI_MOCK_RE = re.compile(r"\b(?:vi|jest)\.mock\s*\(\s*['\"]([^'\"]+)['\"]")
SPY_ON_RE = re.compile(r"\b(?:vi|jest)\.spyOn\s*\(\s*([A-Za-z_$][\w$.]*)\s*,\s*['\"]([^'\"]+)['\"]\s*\)")
MOCK_VALUE_CALL_RE = re.compile(
    r"\b([A-Za-z_$][\w$.]*)\s*\.\s*(mockResolvedValue|mockResolvedValueOnce|mockReturnValue|mockReturnValueOnce|mockImplementation|mockImplementationOnce|mockRejectedValue|mockRejectedValueOnce)\s*\("
)
MOCK_CHAIN_RE = re.compile(
    r"^\s*\.\s*(mockResolvedValue|mockResolvedValueOnce|mockReturnValue|mockReturnValueOnce|mockImplementation|mockImplementationOnce|mockRejectedValue|mockRejectedValueOnce)\s*\("
)
BEFORE_EACH_RE = re.compile(r"\b(?:beforeEach|beforeAll)\s*\(")
CALL_MATCHERS = frozenset({
    "toHaveBeenCalledWith",
    "toHaveBeenCalledOnceWith",
    "toHaveBeenLastCalledWith",
    "toHaveBeenNthCalledWith",
})
MOCK_ALIAS_RE = re.compile(
    r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:(?:vi|jest)\.mocked\s*\(\s*([A-Za-z_$][\w$.]*)\s*\)|([A-Za-z_$][\w$.]*)\s+as\s+)"
)
ARROW_OBJ_FACTORY_RE = re.compile(
    r"\b(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:<[^>]*>)?\s*\([^)]*\)\s*=>\s*\(\s*\{"
)
FUNC_HELPER_RE = re.compile(r"\b(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{")
ARROW_HELPER_RE = re.compile(r"\b(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>\s*\{")
TEST_HEAD_RE = re.compile(r"\b(?:it|test)(?:\.(only|skip|concurrent|each))?\s*\(")


@dataclass
class TsAuditResult:
    checked_mocks: int = 0
    resolved_mocks: int = 0
    checked_tests: int = 0
    unknown_payloads: int = 0
    ts_unresolved_mocks: int = 0
    undeclared_alias_mocks: int = 0
    rejected_value_mocks: int = 0
    parse_failed_files: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)


def _read_tsconfig_chain(cfg_path: Path, visited: set[Path], depth: int = 0) -> tuple[str | None, dict[str, list[str]], Path]:
    """Recursively read tsconfig/jsconfig following relative `extends` (max depth 8, cycle-safe)."""
    if depth > 8:
        return None, {}, cfg_path.parent
    try:
        resolved = cfg_path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None, {}, cfg_path.parent
    if resolved in visited or not resolved.is_file():
        return None, {}, cfg_path.parent
    visited.add(resolved)
    try:
        if resolved.stat().st_size > MAX_SCAN_FILE_BYTES:
            return None, {}, cfg_path.parent
        clean_json = strip_ts_comments(resolved.read_text(encoding="utf-8", errors="replace"))
        clean_json = re.sub(r",\s*([}\]])", r"\1", clean_json)
        data = json.loads(clean_json)
    except Exception:
        return None, {}, resolved.parent
    if not isinstance(data, dict):
        return None, {}, resolved.parent

    merged_base_url: str | None = None
    merged_paths: dict[str, list[str]] = {}
    base_dir = resolved.parent

    extends_val = data.get("extends")
    extends_list = extends_val if isinstance(extends_val, list) else ([extends_val] if isinstance(extends_val, str) else [])
    for ext_ref in extends_list:
        if not isinstance(ext_ref, str) or not ext_ref.strip():
            continue
        # Only follow relative file paths (skip npm package presets)
        if not ext_ref.startswith("."):
            continue
        ext_cand = resolved.parent / ext_ref
        if not ext_cand.is_file() and not ext_ref.endswith(".json"):
            ext_cand = resolved.parent / f"{ext_ref}.json"
        if ext_cand.is_file():
            p_base, p_paths, p_dir = _read_tsconfig_chain(ext_cand, visited, depth + 1)
            if p_base is not None:
                merged_base_url = p_base
                base_dir = p_dir
            for k, v in p_paths.items():
                merged_paths[k] = v

    co = data.get("compilerOptions") or {}
    if isinstance(co, dict):
        if isinstance(co.get("baseUrl"), str) and co["baseUrl"].strip():
            merged_base_url = co["baseUrl"].strip()
            base_dir = resolved.parent
        paths = co.get("paths")
        if isinstance(paths, dict):
            for pat, targets in paths.items():
                if isinstance(targets, list):
                    merged_paths[pat] = [t for t in targets if isinstance(t, str)]

    return merged_base_url, merged_paths, base_dir


def load_tsconfig_path_aliases(root: Path) -> list[tuple[str, list[str]]]:
    """Read `compilerOptions.paths` (including `extends` and exact aliases) into [(pattern, [target_paths])]."""
    root_resolved = root.resolve()
    aliases: list[tuple[str, list[str]]] = []
    seen_pats: set[str] = set()
    for cfg_name in ("tsconfig.json", "jsconfig.json"):
        cfg_path = root_resolved / cfg_name
        if not cfg_path.is_file():
            continue
        base_url_raw, paths, base_dir = _read_tsconfig_chain(cfg_path, set())
        base_url = (base_url_raw or ".").strip("/")
        try:
            rel_base_dir = base_dir.resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            rel_base_dir = ""
        if rel_base_dir == ".":
            rel_base_dir = ""

        for pat, targets in paths.items():
            if not pat or pat in seen_pats:
                continue
            is_wild = pat.endswith("*")
            resolved_targets: list[str] = []
            for t in targets:
                t_clean = t[:-1] if (is_wild and t.endswith("*")) else t
                t_clean = t_clean.lstrip("./")
                parts = [p for p in (rel_base_dir, "" if base_url in ("", ".") else base_url, t_clean) if p]
                full_t = "/".join(parts).strip("/")
                resolved_targets.append(full_t)
            if resolved_targets:
                aliases.append((pat, resolved_targets))
                seen_pats.add(pat)
    # Note: do NOT blindly assume `@/` is internal when undeclared in tsconfig/jsconfig.
    return aliases


def _register_named_specs(sym_map: dict[str, tuple[str, str]], spec_str: str, mkey: str) -> None:
    """Register `import { a, b as c }` named specs into sym_map (explicit binding, no loop closure)."""
    for item in spec_str.split(","):
        tok = item.replace("type ", "").strip()
        if not tok:
            continue
        if " as " in tok:
            orig, alias = [x.strip() for x in tok.split(" as ", 1)]
            sym_map[alias] = (mkey, orig)
        else:
            sym_map[tok] = (mkey, tok)


def audit_ts_tests(
    root: Path,
    test_files: list[Path],
    index: TsRepoIndex,
    changed_lines: dict[str, set[int]] | None = None,
    start_seq: int = 1,
) -> TsAuditResult:
    result = TsAuditResult()
    seq = start_seq
    ts_aliases = load_tsconfig_path_aliases(root)

    changed_source_files: set[str] = set()
    if changed_lines is not None:
        indexed_ts_files = {f.file for f in index.functions.values()} | {s.file for s in index.schemas.values()}
        changed_source_files = set(changed_lines.keys()) & indexed_ts_files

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
        line_range: tuple[int, int] | None = None,
    ) -> None:
        nonlocal seq
        if changed_lines is not None:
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
                if allowed_lines:
                    if line_range is not None:
                        start_ln, end_ln = line_range
                        if not any(start_ln <= ln <= end_ln for ln in allowed_lines):
                            return
                    elif line not in allowed_lines:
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
        rel = safe_rel_posix(root, path)
        if changed_lines is not None and rel not in changed_lines and not changed_source_files:
            continue
        try:
            raw = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            result.parse_failed_files.append(rel)
            continue
        clean = strip_ts_comments(raw)
        str_spans = compute_ts_string_spans(clean)

        sym_map: dict[str, tuple[str, str]] = {}
        ns_map: dict[str, str] = {}

        for m in IMPORT_MIXED_NAMED_RE.finditer(clean):
            if in_ts_spans(m.start(), str_spans):
                continue
            def_alias, spec_str, imp_path = m.group(1), m.group(2), m.group(3)
            mkey = _resolve_ts_import(root, path, imp_path, index, ts_aliases)
            if not mkey:
                continue
            sym_map[def_alias] = (mkey, "default")
            _register_named_specs(sym_map, spec_str, mkey)

        for m in IMPORT_MIXED_NS_RE.finditer(clean):
            if in_ts_spans(m.start(), str_spans):
                continue
            def_alias, ns_alias, imp_path = m.group(1), m.group(2), m.group(3)
            mkey = _resolve_ts_import(root, path, imp_path, index, ts_aliases)
            if mkey:
                sym_map[def_alias] = (mkey, "default")
                ns_map[ns_alias] = mkey

        for m in IMPORT_NAMED_RE.finditer(clean):
            if in_ts_spans(m.start(), str_spans):
                continue
            spec_str, imp_path = m.group(1), m.group(2)
            mkey = _resolve_ts_import(root, path, imp_path, index, ts_aliases)
            if not mkey:
                continue
            _register_named_specs(sym_map, spec_str, mkey)

        for m in IMPORT_NS_RE.finditer(clean):
            if in_ts_spans(m.start(), str_spans):
                continue
            ns_alias, imp_path = m.group(1), m.group(2)
            mkey = _resolve_ts_import(root, path, imp_path, index, ts_aliases)
            if mkey:
                ns_map[ns_alias] = mkey

        for m in IMPORT_DEFAULT_RE.finditer(clean):
            if in_ts_spans(m.start(), str_spans):
                continue
            def_alias, imp_path = m.group(1), m.group(2)
            mkey = _resolve_ts_import(root, path, imp_path, index, ts_aliases)
            if mkey:
                sym_map[def_alias] = (mkey, "default")

        # File-level mock aliases (`const mockScore = scoreShotConsistencyBest as ...`)
        file_aliases: dict[str, FuncSpec] = {}
        for m_al in MOCK_ALIAS_RE.finditer(clean):
            if in_ts_spans(m_al.start(), str_spans):
                continue
            alias_name = m_al.group(1)
            orig_expr = m_al.group(2) or m_al.group(3)
            if orig_expr:
                fspec = _resolve_ts_mock_func(orig_expr, sym_map, ns_map, {}, index)
                if fspec:
                    file_aliases[alias_name] = fspec

        # File-level object factory helpers (`const mkScore = (...) => ({ score, ... })`)
        obj_factories = _extract_file_obj_factories(clean, str_spans)
        assertion_helpers = _extract_assertion_helpers(clean, str_spans)

        # 1. File-level `vi.mock('...', () => ({ ... }))` checks
        mocked_modules: set[str] = set()
        for m in VI_MOCK_RE.finditer(clean):
            if in_ts_spans(m.start(), str_spans):
                continue
            imp_path = m.group(1)
            line = clean.count("\n", 0, m.start()) + 1
            result.checked_mocks += 1
            if not _is_internal_ts_specifier(imp_path, ts_aliases):
                if imp_path.startswith("@/"):
                    result.undeclared_alias_mocks += 1
                result.ts_unresolved_mocks += 1
                continue
            mkey = _resolve_ts_import(root, path, imp_path, index, ts_aliases)
            if mkey is None:
                result.ts_unresolved_mocks += 1
                add_finding(
                    "MRC001",
                    "HIGH",
                    "DEFINITE",
                    rel,
                    line,
                    "<module>",
                    f"幽灵模块 Mock：`{imp_path}` 对应源文件不存在",
                    f"`vi.mock('{imp_path}')` 指向的内部模块路径在仓库中不存在。",
                    fix_hint="核对相对导入路径、tsconfig paths 别名或被重命名后的真实模块文件名。",
                )
                continue
            mocked_modules.add(mkey)
            result.resolved_mocks += 1
            paren_open = clean.find("(", m.start())
            call_body, _ = extract_balanced(clean, paren_open, "(", ")")
            if call_body:
                factory_obj = _extract_factory_object_literal(call_body)
                if factory_obj is not None:
                    pval = parse_js_literal(factory_obj, line, obj_factories)
                    real_exports = index.module_exports.get(mkey, set())
                    if pval.kind == "dict" and real_exports and "*" not in real_exports:
                        allowed = real_exports | {"__esModule"}
                        ghost_exports = sorted(set(pval.dict_entries.keys()) - allowed)
                        if ghost_exports:
                            add_finding(
                                "MRC001",
                                "HIGH",
                                "DEFINITE",
                                rel,
                                line,
                                "<module>",
                                f"幽灵导出符号：模块 `{mkey}` 未导出 `{ghost_exports}`",
                                f"`vi.mock('{imp_path}')` 工厂伪造了真实模块 `{mkey}` 中不存在的导出项 `{ghost_exports}`（真实导出：`{sorted(real_exports)}`）。",
                                fix_hint="将 Mock 工厂属性名与真实模块的 `export` 符号对齐。",
                            )

        # 1b. Audit `beforeEach(...)` / `beforeAll(...)` mock setup blocks (no MRC006 check)
        before_each_spy_vars: dict[str, FuncSpec] = {}
        for m_be in BEFORE_EACH_RE.finditer(clean):
            if in_ts_spans(m_be.start(), str_spans):
                continue
            open_call_paren = m_be.end() - 1
            be_body, be_offset = _extract_test_callback_body(clean, open_call_paren + 1, open_call_paren)
            if be_body is None:
                continue
            be_base_line = clean.count("\n", 0, be_offset) + 1
            local_spies = _scan_ts_block_mocks(
                be_body,
                be_base_line,
                rel,
                "<beforeEach>",
                sym_map,
                ns_map,
                file_aliases,
                obj_factories,
                index,
                result,
                add_finding,
            )
            before_each_spy_vars.update(local_spies)

        # 2. Audit each `it(...)` / `test(...)` block (supports nested `it.each(...)`)
        for test_name, test_line, after_comma_idx, open_call_paren in _iter_ts_test_blocks(clean, str_spans):
            tbody, body_offset = _extract_test_callback_body(clean, after_comma_idx, open_call_paren)
            if tbody is None:
                continue
            body_base_line = clean.count("\n", 0, body_offset) + 1
            test_end_line = body_base_line + tbody.count("\n")
            test_line_range = (test_line, max(test_line, test_end_line))
            result.checked_tests += 1

            base_spies = {**file_aliases, **before_each_spy_vars}
            spy_vars = _scan_ts_block_mocks(
                tbody,
                body_base_line,
                rel,
                test_name,
                sym_map,
                ns_map,
                base_spies,
                obj_factories,
                index,
                result,
                add_finding,
            )

            # Check `expect(...).toHaveBeenCalledWith(...)` using balanced parentheses
            _audit_ts_expectations_and_calls(
                tbody,
                body_base_line,
                rel,
                test_line,
                test_name,
                bool(mocked_modules or spy_vars),
                sym_map,
                ns_map,
                spy_vars,
                assertion_helpers,
                index,
                add_finding,
                test_line_range=test_line_range,
            )

    return result


def _iter_ts_test_blocks(
    clean: str,
    str_spans: list[tuple[int, int]],
) -> list[tuple[str, int, int, int]]:
    """Find `(test_name, test_line, after_comma_idx, open_call_paren)` for `it/test`, including nested `it.each(...)`."""
    blocks: list[tuple[str, int, int, int]] = []
    n = len(clean)
    name_re = re.compile(r"^\s*(['\"`])((?:\\.|(?!\1).)*?)\1\s*,", re.DOTALL)
    for m in TEST_HEAD_RE.finditer(clean):
        if in_ts_spans(m.start(), str_spans):
            continue
        modifier = m.group(1)
        open_paren = m.end() - 1
        if modifier == "each":
            _, each_close = extract_balanced(clean, open_paren, "(", ")")
            j = each_close + 1
            while j < n and clean[j].isspace():
                j += 1
            if j >= n or clean[j] != "(":
                continue
            open_paren = j
        m_name = name_re.match(clean[open_paren + 1 :])
        if not m_name:
            continue
        test_name = m_name.group(2)
        test_line = clean.count("\n", 0, m.start()) + 1
        after_comma = open_paren + 1 + m_name.end()
        blocks.append((test_name, test_line, after_comma, open_paren))
    return blocks


def _extract_impl_return_expr(raw_arg: str) -> str | None:
    """Extract returned expression from `mockImplementation((...) => expr)` or `{ return expr; }`."""
    s = raw_arg.strip()
    arrow_idx = s.find("=>")
    if arrow_idx != -1:
        rest = s[arrow_idx + 2 :].strip()
        if rest.startswith("("):
            inner, _ = extract_balanced(rest, 0, "(", ")")
            return inner.strip() if inner is not None else None
        if rest.startswith("{"):
            body, _ = extract_balanced(rest, 0, "{", "}")
            if body is None:
                return None
            ret_m = re.search(r"\breturn\s+", body)
            if not ret_m:
                return None
            after_ret = body[ret_m.end() :].strip()
            if after_ret.startswith("{"):
                obj, _ = extract_balanced(after_ret, 0, "{", "}")
                return ("{" + obj + "}") if obj is not None else None
            return after_ret.split(";")[0].strip()
        return rest
    if s.startswith("function") or s.startswith("async function"):
        b_idx = s.find("{")
        if b_idx != -1:
            body, _ = extract_balanced(s, b_idx, "{", "}")
            if body:
                ret_m = re.search(r"\breturn\s+", body)
                if ret_m:
                    after_ret = body[ret_m.end() :].strip()
                    if after_ret.startswith("{"):
                        obj, _ = extract_balanced(after_ret, 0, "{", "}")
                        return ("{" + obj + "}") if obj is not None else None
                    return after_ret.split(";")[0].strip()
    return None


def _check_ts_mock_payload(
    fspec: FuncSpec,
    method_kind: str,
    raw_arg: str,
    mline: int,
    rel: str,
    test_name: str,
    obj_factories: dict[str, str],
    index: TsRepoIndex,
    result: TsAuditResult,
    add_finding,
) -> None:
    expr_str = raw_arg.strip()
    if method_kind.startswith("mockRejectedValue"):
        # Rejected value represents a thrown/rejected error, not the return-type schema; count in blindspots.
        result.rejected_value_mocks += 1
        return
    if method_kind.startswith("mockImplementation"):
        extracted = _extract_impl_return_expr(expr_str)
        if extracted is None:
            result.unknown_payloads += 1
            return
        expr_str = extracted
    pval = parse_js_literal(expr_str, mline, obj_factories)
    if pval.kind == "unknown":
        result.unknown_payloads += 1
        return
    nested_unk = count_nested_unknowns(pval)
    if nested_unk:
        result.unknown_payloads += nested_unk
    for certainty, msg in check_payload_against_func(fspec, pval, index.schemas):
        add_finding(
            "MRC002",
            "HIGH",
            certainty,
            rel,
            mline,
            test_name,
            f"Mock 返回值与 TS 契约漂移：`{fspec.name}`",
            msg,
            target_ref=f"{fspec.file}:{fspec.line}",
            fix_hint=f"按 `{fspec.file}:{fspec.line}` 的 TS 类型契约补齐或修正 Mock 字段。",
        )


def _check_chained_mock_calls(
    tbody: str,
    start_pos: int,
    body_base_line: int,
    fspec: FuncSpec,
    rel: str,
    test_name: str,
    obj_factories: dict[str, str],
    index: TsRepoIndex,
    result: TsAuditResult,
    add_finding,
) -> None:
    """Follow arbitrary `.mockReturnValueOnce(...).mockReturnValueOnce(...)` chains after an anchor expression."""
    pos = start_pos
    while True:
        m_chain = MOCK_CHAIN_RE.match(tbody[pos:])
        if not m_chain:
            break
        chain_open = pos + m_chain.end() - 1
        arg_str, close_p = extract_balanced(tbody, chain_open, "(", ")")
        if arg_str is None:
            break
        link_line = body_base_line + tbody.count("\n", 0, pos + m_chain.start(1))
        _check_ts_mock_payload(
            fspec,
            m_chain.group(1),
            arg_str,
            link_line,
            rel,
            test_name,
            obj_factories,
            index,
            result,
            add_finding,
        )
        pos = close_p + 1


def _scan_ts_block_mocks(
    tbody: str,
    body_base_line: int,
    rel: str,
    test_name: str,
    sym_map: dict[str, tuple[str, str]],
    ns_map: dict[str, str],
    base_spies: dict[str, FuncSpec],
    obj_factories: dict[str, str],
    index: TsRepoIndex,
    result: TsAuditResult,
    add_finding,
) -> dict[str, FuncSpec]:
    spy_vars: dict[str, FuncSpec] = dict(base_spies)
    tbody_str_spans = compute_ts_string_spans(tbody)

    for m_spy in SPY_ON_RE.finditer(tbody):
        if in_ts_spans(m_spy.start(), tbody_str_spans):
            continue
        obj_name, method_name = m_spy.group(1), m_spy.group(2)
        sline = body_base_line + tbody.count("\n", 0, m_spy.start())
        result.checked_mocks += 1
        fspec: FuncSpec | None = None

        if obj_name in ns_map:
            mkey = ns_map[obj_name]
            real_exports = index.module_exports.get(mkey, set())
            if real_exports and "*" not in real_exports and method_name not in real_exports:
                result.ts_unresolved_mocks += 1
                add_finding(
                    "MRC001",
                    "HIGH",
                    "DEFINITE",
                    rel,
                    sline,
                    test_name,
                    f"幽灵 Spy 目标：`{obj_name}.{method_name}` 不存在",
                    f"模块 `{mkey}` 中不存在导出符号 `{method_name}`。",
                    fix_hint="检查真实模块导出的函数名。",
                )
                continue
            fspec = index.functions.get(f"{mkey}::{method_name}")
        elif obj_name.endswith(".prototype"):
            cls_alias = obj_name[: -len(".prototype")]
            if cls_alias in sym_map:
                mkey, orig_cls = sym_map[cls_alias]
                cls_qname = f"{mkey}::{orig_cls}"
                fspec = index.functions.get(f"{cls_qname}.{method_name}")
                if fspec is None and cls_qname in index.classes and method_name not in index.classes[cls_qname]:
                    result.ts_unresolved_mocks += 1
                    add_finding(
                        "MRC001",
                        "HIGH",
                        "DEFINITE",
                        rel,
                        sline,
                        test_name,
                        f"幽灵原型 Spy 目标：`{obj_name}.{method_name}` 不存在",
                        f"类 `{orig_cls}`（模块 `{mkey}`）中未定义方法 `{method_name}`。",
                        fix_hint="核对类原型上的真实方法名。",
                    )
                    continue

        if fspec:
            result.resolved_mocks += 1
            spy_vars[f"{obj_name}.{method_name}"] = fspec
            prefix_line = tbody[: m_spy.start()].splitlines()[-1] if tbody[: m_spy.start()] else ""
            # Supports both `const spy = vi.spyOn(...)` and reassignment `spy = vi.spyOn(...)` in beforeEach
            m_assign = re.search(r"(?:(?:const|let|var)\s+)?([A-Za-z_$][\w$]*)\s*=\s*$", prefix_line)
            if m_assign:
                spy_vars[m_assign.group(1)] = fspec
            # Follow entire `.mockReturnValueOnce(...).mockReturnValueOnce(...)` chain
            _check_chained_mock_calls(
                tbody, m_spy.end(), body_base_line, fspec, rel, test_name, obj_factories, index, result, add_finding
            )
        else:
            result.ts_unresolved_mocks += 1

    # Direct `mockFn.mockResolvedValue(...)` / `mockImplementation(...)` (with chained `.mock*Once(...)`)
    for m_mv in MOCK_VALUE_CALL_RE.finditer(tbody):
        if in_ts_spans(m_mv.start(), tbody_str_spans):
            continue
        target_expr = m_mv.group(1)
        method_kind = m_mv.group(2)
        mline = body_base_line + tbody.count("\n", 0, m_mv.start())
        fspec = _resolve_ts_mock_func(target_expr, sym_map, ns_map, spy_vars, index)
        paren_idx = m_mv.end() - 1
        arg_str, close_p = extract_balanced(tbody, paren_idx, "(", ")")
        result.checked_mocks += 1
        if fspec and arg_str is not None:
            result.resolved_mocks += 1
            _check_ts_mock_payload(
                fspec,
                method_kind,
                arg_str,
                mline,
                rel,
                test_name,
                obj_factories,
                index,
                result,
                add_finding,
            )
            _check_chained_mock_calls(
                tbody, close_p + 1, body_base_line, fspec, rel, test_name, obj_factories, index, result, add_finding
            )
        else:
            result.ts_unresolved_mocks += 1

    # `vi.mocked(fn).mockResolvedValue(...)` / `mockImplementation(...)` / `mockRejectedValue(...)` (with chains)
    for m_vm in re.finditer(
        r"\b(?:vi|jest)\.mocked\s*\(\s*([A-Za-z_$][\w$.]*)\s*\)\s*\.\s*(mockResolvedValue|mockResolvedValueOnce|mockReturnValue|mockReturnValueOnce|mockImplementation|mockImplementationOnce|mockRejectedValue|mockRejectedValueOnce)\s*\(",
        tbody,
    ):
        if in_ts_spans(m_vm.start(), tbody_str_spans):
            continue
        target_expr = m_vm.group(1)
        method_kind = m_vm.group(2)
        mline = body_base_line + tbody.count("\n", 0, m_vm.start())
        fspec = _resolve_ts_mock_func(target_expr, sym_map, ns_map, spy_vars, index)
        paren_idx = m_vm.end() - 1
        arg_str, close_p = extract_balanced(tbody, paren_idx, "(", ")")
        result.checked_mocks += 1
        if fspec and arg_str is not None:
            result.resolved_mocks += 1
            _check_ts_mock_payload(
                fspec,
                method_kind,
                arg_str,
                mline,
                rel,
                test_name,
                obj_factories,
                index,
                result,
                add_finding,
            )
            _check_chained_mock_calls(
                tbody, close_p + 1, body_base_line, fspec, rel, test_name, obj_factories, index, result, add_finding
            )
        else:
            result.ts_unresolved_mocks += 1

    return spy_vars


def _is_internal_ts_specifier(imp_path: str, ts_aliases: list[tuple[str, list[str]]]) -> bool:
    if imp_path.startswith("."):
        return True
    for pat, _ in ts_aliases:
        if pat.endswith("*"):
            if imp_path.startswith(pat[:-1]):
                return True
        elif imp_path == pat:
            return True
    return False


def _resolve_ts_import(
    root: Path,
    test_path: Path,
    imp_path: str,
    index: TsRepoIndex,
    ts_aliases: list[tuple[str, list[str]]],
) -> str | None:
    root_resolved = root.resolve()
    candidate_bases: list[Path] = []
    if imp_path.startswith("."):
        candidate_bases.append((test_path.parent / imp_path).resolve())
    else:
        for pat, targets in ts_aliases:
            if pat.endswith("*"):
                prefix = pat[:-1]
                if imp_path.startswith(prefix):
                    rest = imp_path[len(prefix) :]
                    for tgt in targets:
                        base = (root_resolved / tgt / rest).resolve() if tgt else (root_resolved / rest).resolve()
                        candidate_bases.append(base)
            elif imp_path == pat:
                for tgt in targets:
                    candidate_bases.append((root_resolved / tgt).resolve())

    for cand_base in candidate_bases:
        try:
            rel = cand_base.relative_to(root_resolved).as_posix()
        except ValueError:
            continue
        for suffix in ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
            key = rel[: -len(suffix)] if suffix and rel.endswith(suffix) else rel
            if key.endswith("/index"):
                key = key[:-6]
            if key in index.known_modules:
                return key
    return None


def _extract_file_obj_factories(clean: str, str_spans: list[tuple[int, int]] | None = None) -> dict[str, str]:
    """Capture file-local arrow/function helpers returning object literals: `const mk = (...) => ({ ... })`."""
    spans = str_spans if str_spans is not None else compute_ts_string_spans(clean)
    factories: dict[str, str] = {}
    for m in ARROW_OBJ_FACTORY_RE.finditer(clean):
        if in_ts_spans(m.start(), spans):
            continue
        fname = m.group(1)
        brace_open = m.end() - 1
        obj_body, _ = extract_balanced(clean, brace_open, "{", "}")
        if obj_body is not None:
            factories[fname] = "{" + obj_body + "}"
    for m in FUNC_HELPER_RE.finditer(clean):
        if in_ts_spans(m.start(), spans):
            continue
        fname = m.group(1)
        brace_open = m.end() - 1
        fbody, _ = extract_balanced(clean, brace_open, "{", "}")
        if fbody:
            m_ret = re.search(r"\breturn\s*\{", fbody)
            if m_ret:
                ret_open = fbody.find("{", m_ret.start())
                obj_body, _ = extract_balanced(fbody, ret_open, "{", "}")
                if obj_body is not None:
                    factories[fname] = "{" + obj_body + "}"
    return factories


def _extract_assertion_helpers(clean: str, str_spans: list[tuple[int, int]] | None = None) -> set[str]:
    """Identify local helper functions in the test file whose body executes `expect(` or `assert`."""
    spans = str_spans if str_spans is not None else compute_ts_string_spans(clean)
    helpers: set[str] = set()
    for regex in (FUNC_HELPER_RE, ARROW_HELPER_RE):
        for m in regex.finditer(clean):
            if in_ts_spans(m.start(), spans):
                continue
            hname = m.group(1)
            brace_open = m.end() - 1
            hbody, _ = extract_balanced(clean, brace_open, "{", "}")
            if hbody and re.search(r"\b(?:expect\s*\(|assert(?:\.[A-Za-z]+)?\s*\()", hbody):
                helpers.add(hname)
    return helpers


def _extract_test_callback_body(text: str, after_comma_idx: int, open_call_paren: int) -> tuple[str | None, int]:
    """Extract callback body from `it('name', [opts,] async ({ page }) => { ... })` or braceless `() => expr`."""
    n = len(text)
    i = after_comma_idx
    while i < n and text[i].isspace():
        i += 1
    # Optional Playwright/Vitest options object `{ timeout: 5000 },` before callback
    if i < n and text[i] == "{":
        _, close_opt = extract_balanced(text, i, "{", "}")
        j = close_opt + 1
        while j < n and text[j].isspace():
            j += 1
        if j < n and text[j] == ",":
            i = j + 1
            while i < n and text[i].isspace():
                i += 1

    if text.startswith("async", i) and (i + 5 < n and not (text[i + 5].isalnum() or text[i + 5] == "_")):
        i += 5
        while i < n and text[i].isspace():
            i += 1

    if text.startswith("function", i):
        p_idx = text.find("(", i)
        if p_idx == -1:
            return None, i
        _, p_close = extract_balanced(text, p_idx, "(", ")")
        b_idx = text.find("{", p_close + 1)
        if b_idx == -1:
            return None, i
        body, _ = extract_balanced(text, b_idx, "{", "}")
        return body, b_idx

    # Arrow function parameters: `(...) =>` or `ident =>`
    if i < n and text[i] == "(":
        _, p_close = extract_balanced(text, i, "(", ")")
        i = p_close + 1
    else:
        m_ident = re.match(r"^[A-Za-z_$][\w$]*", text[i:])
        if m_ident:
            i += m_ident.end()

    arrow_idx = text.find("=>", i)
    if arrow_idx == -1 or arrow_idx - i > 200:
        return None, i
    j = arrow_idx + 2
    while j < n and text[j].isspace():
        j += 1
    if j < n and text[j] == "{":
        body, _ = extract_balanced(text, j, "{", "}")
        return body, j

    # Braceless arrow expression up to matching `)` of outer `it(...)`
    if open_call_paren != -1 and text[open_call_paren] == "(":
        full_args, call_close = extract_balanced(text, open_call_paren, "(", ")")
        if full_args is not None and call_close > j:
            # Trim optional trailing `, timeout` argument at top level
            expr_and_rest = text[j:call_close]
            parts = _split_top_level(expr_and_rest, seps={","})
            return parts[0], j
    return None, j


def _extract_factory_object_literal(call_body: str) -> str | None:
    # Split `vi.mock(path, factory)` at top-level comma to locate factory expression
    top_args = _split_top_level(call_body, seps={","})
    if len(top_args) < 2:
        return None
    factory_src = ",".join(top_args[1:]).strip()
    idx = factory_src.find("=>")
    if idx == -1:
        return None
    rest = factory_src[idx + 2 :].strip()
    if rest.startswith("("):
        inner, _ = extract_balanced(rest, 0, "(", ")")
        inner_s = (inner or "").strip()
        if inner_s.startswith("{"):
            obj, _ = extract_balanced(inner_s, 0, "{", "}")
            if obj is not None:
                return "{" + obj + "}"
        return None
    if rest.startswith("{"):
        obj, _ = extract_balanced(rest, 0, "{", "}")
        if obj is None:
            return None
        # Find top-level (depth 0) `return { ... }` inside factory block body
        ret_brace = _find_top_level_return_brace(obj)
        if ret_brace != -1:
            ret_obj, _ = extract_balanced(obj, ret_brace, "{", "}")
            if ret_obj is not None:
                return "{" + ret_obj + "}"
    return None


def _find_top_level_return_brace(block_body: str) -> int:
    depth = 0
    in_str: str | None = None
    i = 0
    n = len(block_body)
    while i < n:
        ch = block_body[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            i += 1
            continue
        if ch in ("{", "(", "["):
            depth += 1
        elif ch in ("}", ")", "]"):
            if depth > 0:
                depth -= 1
        elif depth == 0 and block_body.startswith("return", i):
            before_ok = i == 0 or not (block_body[i - 1].isalnum() or block_body[i - 1] == "_")
            after_idx = i + 6
            after_ok = after_idx < n and not (block_body[after_idx].isalnum() or block_body[after_idx] == "_")
            if before_ok and after_ok:
                k = after_idx
                while k < n and block_body[k].isspace():
                    k += 1
                if k < n and block_body[k] == "{":
                    return k
        i += 1
    return -1


def _resolve_ts_mock_func(
    expr: str,
    sym_map: dict[str, tuple[str, str]],
    ns_map: dict[str, str],
    spy_vars: dict[str, FuncSpec],
    index: TsRepoIndex,
) -> FuncSpec | None:
    if expr in spy_vars:
        return spy_vars[expr]
    if expr in sym_map:
        mkey, orig = sym_map[expr]
        return index.functions.get(f"{mkey}::{orig}")
    if "." in expr:
        ns, _, fn = expr.partition(".")
        if ns in ns_map:
            return index.functions.get(f"{ns_map[ns]}::{fn}")
    return None


def parse_js_literal(
    raw: str, line: int = 0, obj_factories: dict[str, str] | None = None, _depth: int = 0
) -> PayloadValue:
    if _depth > 100:
        return PayloadValue(kind="unknown", type_tag="any", line=line)
    """Parse a JS/TS object, array, primitive literal, or local factory call into PayloadValue."""
    s = raw.strip()
    s = re.sub(r"\s+as\s+[A-Za-z_$][\w$<>|\[\]\s.]*$", "", s).strip()
    if not s:
        return PayloadValue(kind="unknown", type_tag="any", line=line)

    if obj_factories:
        m_call = re.match(r"^([A-Za-z_$][\w$]*)\s*\(", s)
        if m_call and m_call.group(1) in obj_factories:
            return parse_js_literal(obj_factories[m_call.group(1)], line, None)

    if s in ("null", "undefined"):
        return PayloadValue(kind="primitive", type_tag="none", literal_val=None, line=line)
    if s in ("true", "false"):
        return PayloadValue(kind="primitive", type_tag="bool", literal_val=(s == "true"), line=line)
    if re.fullmatch(r"-?\d+", s):
        return PayloadValue(kind="primitive", type_tag="int", literal_val=int(s), line=line)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return PayloadValue(kind="primitive", type_tag="float", literal_val=float(s), line=line)
    if (s.startswith("'") and s.endswith("'")) or (s.startswith('"') and s.endswith('"')) or (
        s.startswith("`") and s.endswith("`") and "${" not in s
    ):
        return PayloadValue(kind="primitive", type_tag="str", literal_val=s[1:-1], line=line)

    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return PayloadValue(kind="list", type_tag="list", list_items=[], line=line)
        items = [parse_js_literal(chunk, line, obj_factories, _depth + 1) for chunk in _split_top_level(inner, seps={","}) if chunk.strip()]
        return PayloadValue(kind="list", type_tag="list", list_items=items, line=line)

    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return PayloadValue(kind="dict", type_tag="dict", dict_entries={}, line=line)
        entries: dict[str, PayloadValue] = {}
        for chunk in _split_top_level(inner, seps={","}):
            tok = chunk.strip()
            if not tok:
                continue
            if tok.startswith("..."):
                return PayloadValue(kind="unknown", type_tag="any", line=line)
            # ES6 getter/setter or shorthand method: `get API_CONFIG() { ... }` or `async foo(...) { ... }`
            m_getter = re.match(r"^(?:(?:get|set|async)\s+)?([A-Za-z_$][\w$]*)\s*\(", tok)
            if m_getter and (":" not in tok or tok.index("(") < tok.index(":")):
                entries[m_getter.group(1)] = PayloadValue(kind="unknown", type_tag="any", line=line)
                continue
            colon_parts = _split_top_level(tok, seps={":"})
            if len(colon_parts) == 1:
                if re.fullmatch(r"[A-Za-z_$][\w$]*", tok):
                    entries[tok] = PayloadValue(kind="unknown", type_tag="any", line=line)
                continue
            key = colon_parts[0].strip().strip("'\"")
            v_part = ":".join(colon_parts[1:]).strip()
            entries[key] = parse_js_literal(v_part, line, obj_factories, _depth + 1)
        return PayloadValue(kind="dict", type_tag="dict", dict_entries=entries, line=line)

    return PayloadValue(kind="unknown", type_tag="any", line=line)


def _audit_ts_expectations_and_calls(
    tbody: str,
    body_base_line: int,
    rel_file: str,
    test_line: int,
    test_name: str,
    has_mocks: bool,
    sym_map: dict[str, tuple[str, str]],
    ns_map: dict[str, str],
    spy_vars: dict[str, FuncSpec],
    assertion_helpers: set[str],
    index: TsRepoIndex,
    add_finding,
    test_line_range: tuple[int, int] | None = None,
) -> None:
    real_cnt = 0
    taut_cnt = 0
    weak_cnt = 0

    # 1. Balanced scan of all `expect(...)` chains (ignore matches inside string/regex literals)
    tbody_str_spans = compute_ts_string_spans(tbody)
    dangling_cnt = 0
    for m_exp in re.finditer(r"\bexpect\.(?:assertions|hasAssertions)\s*\(", tbody):
        if not in_ts_spans(m_exp.start(), tbody_str_spans):
            real_cnt += 1

    for m_exp in re.finditer(r"\bexpect(?:\.(?:poll|soft))?\s*\(", tbody):
        if in_ts_spans(m_exp.start(), tbody_str_spans):
            continue
        open_p = m_exp.end() - 1
        subj_raw, close_p = extract_balanced(tbody, open_p, "(", ")")
        if subj_raw is None:
            continue
        subj = subj_raw.strip()
        subj_parts = _split_top_level(subj, seps={","})
        primary_subj = subj_parts[0].strip() if subj_parts else subj

        tail = tbody[close_p + 1 :]
        m_chain = re.match(r"^\s*(?:\.\s*(?:not|resolves|rejects)\b\s*)*\.\s*([A-Za-z_$][\w$]*)\s*\(", tail)
        if not m_chain:
            # Dangling `expect(x)` with no matcher attached!
            dangling_cnt += 1
            continue
        matcher = m_chain.group(1)
        m_open = close_p + 1 + m_chain.end() - 1
        arg_raw, _ = extract_balanced(tbody, m_open, "(", ")")
        arg = (arg_raw or "").strip()
        prefix_chain = m_chain.group(0)[: m_chain.start(1) - m_chain.start(0)]
        has_not = bool(re.search(r"\.\s*not\b", prefix_chain))

        # Check `toHaveBeenCalledWith` / `OnceWith` / `LastCalledWith` / `NthCalledWith` signature binding (MRC003)
        if matcher in CALL_MATCHERS and not has_not and arg_raw is not None:
            cline = body_base_line + tbody.count("\n", 0, m_exp.start())
            unwrapped_subj = re.sub(r"^(?:vi|jest)\.mocked\s*\(\s*|\s*\)$", "", primary_subj).strip()
            fspec = _resolve_ts_mock_func(unwrapped_subj, sym_map, ns_map, spy_vars, index)
            if fspec:
                args = [a.strip() for a in _split_top_level(arg, seps={","}) if a.strip()]
                if matcher == "toHaveBeenNthCalledWith" and args:
                    args = args[1:]  # First argument is 1-based call index
                has_spread = any(a.startswith("...") for a in args)
                ca = CallAssertion(
                    pos_count=len(args),
                    has_star_args=has_spread,
                    kw_names=set(),
                    has_double_star=False,
                    line=cline,
                )
                sig_err = check_call_against_signature(fspec, ca, bound_method=False)
                if sig_err:
                    add_finding(
                        "MRC003",
                        "HIGH",
                        "DEFINITE",
                        rel_file,
                        cline,
                        test_name,
                        f"`{matcher}` 参数数量与真实签名冲突：`{fspec.name}`",
                        sig_err,
                        target_ref=f"{fspec.file}:{fspec.line}",
                        fix_hint="对齐真实函数参数列表。",
                    )

        if not has_not and primary_subj == "true" and matcher in ("toBe", "toEqual", "toBeTruthy") and arg in ("true", ""):
            taut_cnt += 1
        elif not has_not and primary_subj and "(" not in primary_subj and primary_subj == arg and matcher in ("toBe", "toEqual"):
            taut_cnt += 1
        elif not has_not and matcher in ("toBeDefined", "toHaveBeenCalled", "toHaveBeenCalledOnce"):
            weak_cnt += 1
        else:
            real_cnt += 1

    # 2. Node `node:assert` / Chai `assert(...)` & `assert.<method>(...)`
    for m_as in re.finditer(r"\bassert(?:\.([A-Za-z]+))?\s*\(", tbody):
        if in_ts_spans(m_as.start(), tbody_str_spans):
            continue
        method = m_as.group(1) or "ok"
        a_open = m_as.end() - 1
        a_arg, _ = extract_balanced(tbody, a_open, "(", ")")
        first_arg = _split_top_level(a_arg or "", seps={","})[0].strip() if a_arg else ""
        if method in ("ok", "") and first_arg == "true":
            taut_cnt += 1
        else:
            real_cnt += 1

    # 3. Calls to file-local assertion helpers (e.g. `await audit(page, path)`)
    if real_cnt == 0 and assertion_helpers:
        for hname in assertion_helpers:
            if re.search(rf"\b{re.escape(hname)}\s*\(", tbody):
                real_cnt += 1
                break

    if real_cnt + taut_cnt + weak_cnt == 0:
        title = "悬空无 Matcher 假断言（如 `expect(x);`）" if dangling_cnt > 0 else "零断言空壳测试"
        add_finding(
            "MRC006",
            "HIGH",
            "DEFINITE",
            rel_file,
            test_line,
            test_name,
            title,
            f"测试 `{test_name}` 未包含任何有效 `expect(...).matcher(...)` 或 `assert` 断言。",
            fix_hint="添加针对返回结果、DOM 状态或异常的明确断言。",
            line_range=test_line_range,
        )
    elif taut_cnt > 0 and real_cnt == 0:
        add_finding(
            "MRC006",
            "HIGH",
            "DEFINITE",
            rel_file,
            test_line,
            test_name,
            "永真恒等式假断言（如 `expect(true).toBe(true)`）",
            f"测试 `{test_name}` 仅包含恒真断言。",
            fix_hint="替换为针对业务返回值的断言。",
            line_range=test_line_range,
        )
    elif real_cnt == 0 and has_mocks and weak_cnt > 0:
        add_finding(
            "MRC006",
            "MED",
            "DEFINITE",
            rel_file,
            test_line,
            test_name,
            "弱断言测试：仅检查了 `toBeDefined` 或 `toHaveBeenCalled`",
            f"测试 `{test_name}` 配置了 Mock，但未校验任何具体业务返回值或状态。",
            fix_hint="使用 `toEqual` / `toMatchObject` 校验实际业务输出字段。",
            line_range=test_line_range,
        )
