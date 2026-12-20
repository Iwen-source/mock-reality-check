"""TypeScript / JavaScript structural indexer for interfaces, type aliases, and exported functions."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .models import FieldSpec, FuncSpec, ParamSpec, SchemaSpec

TS_PRIMITIVE_MAP = {
    "string": "str",
    "number": "float",
    "boolean": "bool",
    "null": "none",
    "undefined": "none",
    "void": "none",
    "any": "any",
    "unknown": "any",
    "Record": "dict",
    "object": "dict",
}

INTERFACE_RE = re.compile(
    r"\b(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?(?:\s+extends\s+([^{]+))?\s*\{"
)
TYPE_OBJ_RE = re.compile(r"\b(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*=\s*\{")
FUNC_HEAD_RE = re.compile(r"\b(export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*(?:<[^>(]*>)?\s*\(")
ARROW_HEAD_RE = re.compile(r"\b(export\s+)?(?:const|let)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:<[^>(]*>)?\s*\(")
CLASS_HEAD_RE = re.compile(
    r"\b(export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?(?:\s+extends\s+[^{]+)?(?:\s+implements\s+[^{]+)?\s*\{"
)
CLASS_METHOD_RE = re.compile(
    r"(?:^|[;\n}])\s*(?:(?:public|private|protected|static|readonly|override|async)\s+)*([A-Za-z_$][\w$]*)\s*(?:<[^>(]*>)?\s*\("
)
_TS_CTRL_KEYWORDS = frozenset({"if", "for", "while", "switch", "catch", "constructor", "return", "new", "function"})
EXPORT_CONST_RE = re.compile(r"\bexport\s+(?:const|let|var|class|enum|type|interface)\s+([A-Za-z_$][\w$]*)")


def compute_ts_string_spans(text: str) -> list[tuple[int, int]]:
    """Return sorted [(start, end)] intervals of all string / template / regex literals."""
    spans: list[tuple[int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"', "`"):
            quote = ch
            start = i
            i += 1
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c == quote:
                    spans.append((start, i))
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and _is_regex_start(text, i):
            end_rx = _skip_regex_literal(text, i)
            if end_rx > i:
                spans.append((i, end_rx))
                i = end_rx + 1
                continue
        i += 1
    return spans


def in_ts_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    lo, hi = 0, len(spans) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        s, e = spans[mid]
        if pos < s:
            hi = mid - 1
        elif pos > e:
            lo = mid + 1
        else:
            return True
    return False


@dataclass
class TsRepoIndex:
    schemas: dict[str, SchemaSpec] = field(default_factory=dict)
    functions: dict[str, FuncSpec] = field(default_factory=dict)  # "rel_mod::fn_name" -> FuncSpec
    classes: dict[str, set[str]] = field(default_factory=dict)  # "rel_mod::ClassName" -> {method_names}
    module_exports: dict[str, set[str]] = field(default_factory=dict)  # "lib/user" -> {"fetchUser", ...}
    known_modules: set[str] = field(default_factory=set)
    has_default_export: set[str] = field(default_factory=set)
    ambiguous_schemas: list[str] = field(default_factory=list)
    unsupported_constructs: dict[str, int] = field(default_factory=dict)


def strip_ts_comments(src: str) -> str:
    """Replace comments with spaces while preserving all newlines for exact line numbers."""
    out: list[str] = []
    i = 0
    n = len(src)
    in_str: str | None = None
    while i < n:
        ch = src[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(src[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            out.append("  ")
            i += 2
            while i < n and not (src[i] == "*" and i + 1 < n and src[i + 1] == "/"):
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            if i < n:
                out.append("  ")
                i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def ts_module_key(root: Path, path: Path) -> str:
    rel = path.resolve().relative_to(root.resolve()).as_posix()
    for suffix in (".d.ts", ".tsx", ".ts", ".mjs", ".cjs", ".jsx", ".js"):
        if rel.endswith(suffix):
            rel = rel[: -len(suffix)]
            break
    if rel.endswith("/index"):
        rel = rel[:-6]
    return rel


def index_ts_sources(root: Path, ts_files: list[Path]) -> TsRepoIndex:
    idx = TsRepoIndex()
    raw_interface_bases: dict[str, tuple[str, list[str]]] = {}  # qname -> (mkey, [base_names])
    short_schema_owners: dict[str, set[str]] = {}

    for path in ts_files:
        rel_file = path.resolve().relative_to(root.resolve()).as_posix()
        mkey = ts_module_key(root, path)
        idx.known_modules.add(mkey)
        idx.module_exports.setdefault(mkey, set())

        raw = path.read_text(encoding="utf-8", errors="replace")
        clean = strip_ts_comments(raw)
        str_spans = compute_ts_string_spans(clean)

        # Count unsupported JS/TS constructs (CommonJS exports, re-export-from) for blindspot reporting
        if any(not in_ts_spans(m.start(), str_spans) for m in re.finditer(r"\b(?:module\.exports|exports\.[A-Za-z_$][\w$]*)\s*=", clean)):
            idx.unsupported_constructs["commonjs_exports_files"] = idx.unsupported_constructs.get("commonjs_exports_files", 0) + 1
        if any(not in_ts_spans(m.start(), str_spans) for m in re.finditer(r"\bexport\s*\{[^}]+\}\s*from\s*['\"]", clean)):
            idx.unsupported_constructs["reexport_from_files"] = idx.unsupported_constructs.get("reexport_from_files", 0) + 1

        if any(not in_ts_spans(m.start(), str_spans) for m in re.finditer(r"\bexport\s+default\b", clean)):
            idx.has_default_export.add(mkey)
            idx.module_exports[mkey].add("default")

        for m_ec in EXPORT_CONST_RE.finditer(clean):
            if not in_ts_spans(m_ec.start(), str_spans):
                idx.module_exports[mkey].add(m_ec.group(1))

        # 1. Extract interfaces (with optional `extends`) & object type aliases
        for match in INTERFACE_RE.finditer(clean):
            if in_ts_spans(match.start(), str_spans):
                continue
            sname = match.group(1)
            extends_raw = match.group(2)
            brace_open = match.end() - 1
            body, _ = extract_balanced(clean, brace_open, "{", "}")
            if body is None:
                continue
            line = clean.count("\n", 0, match.start()) + 1
            fields = _parse_ts_interface_fields(body)
            bases = (
                [b.strip().split("<")[0].strip() for b in extends_raw.split(",") if b.strip()]
                if extends_raw
                else []
            )
            if fields or bases:
                qname = f"{mkey}::{sname}"
                spec = SchemaSpec(
                    name=sname,
                    qualified_name=qname,
                    file=rel_file,
                    line=line,
                    fields=fields,
                    strict_keys=True,
                    access_mode="dict",
                )
                idx.schemas[qname] = spec
                short_schema_owners.setdefault(sname, set()).add(qname)
                idx.module_exports[mkey].add(sname)
                if bases:
                    raw_interface_bases[qname] = (mkey, bases)

        for match in TYPE_OBJ_RE.finditer(clean):
            if in_ts_spans(match.start(), str_spans):
                continue
            sname = match.group(1)
            brace_open = match.end() - 1
            body, _ = extract_balanced(clean, brace_open, "{", "}")
            if body is None:
                continue
            line = clean.count("\n", 0, match.start()) + 1
            fields = _parse_ts_interface_fields(body)
            if fields:
                qname = f"{mkey}::{sname}"
                spec = SchemaSpec(
                    name=sname,
                    qualified_name=qname,
                    file=rel_file,
                    line=line,
                    fields=fields,
                    strict_keys=True,
                    access_mode="dict",
                )
                idx.schemas[qname] = spec
                short_schema_owners.setdefault(sname, set()).add(qname)
                idx.module_exports[mkey].add(sname)

        # 2. Extract standard functions (balanced multi-line params & return types)
        for match in FUNC_HEAD_RE.finditer(clean):
            if in_ts_spans(match.start(), str_spans):
                continue
            is_exported = bool(match.group(1))
            fname = match.group(2)
            paren_open = match.end() - 1
            raw_params, paren_close = extract_balanced(clean, paren_open, "(", ")")
            if raw_params is None:
                continue
            raw_ret = _extract_func_return_annotation(clean, paren_close + 1, stop_tokens={"{", ";"})
            line = clean.count("\n", 0, match.start()) + 1
            _register_ts_func(idx, mkey, rel_file, fname, raw_params, raw_ret, line, is_exported)

        # 3. Extract arrow functions (balanced multi-line params & return types)
        for match in ARROW_HEAD_RE.finditer(clean):
            if in_ts_spans(match.start(), str_spans):
                continue
            is_exported = bool(match.group(1))
            fname = match.group(2)
            paren_open = match.end() - 1
            raw_params, paren_close = extract_balanced(clean, paren_open, "(", ")")
            if raw_params is None:
                continue
            tail = clean[paren_close + 1 : paren_close + 300]
            arrow_pos = _find_top_level_arrow(tail)
            if arrow_pos == -1:
                continue
            ret_chunk = tail[:arrow_pos].strip()
            raw_ret = ret_chunk[1:].strip() if ret_chunk.startswith(":") else ""
            line = clean.count("\n", 0, match.start()) + 1
            _register_ts_func(idx, mkey, rel_file, fname, raw_params, raw_ret, line, is_exported)

        # 3a. Single-param unparenthesized arrow: `export const fn = x => ...`
        for match in re.finditer(
            r"\b(export\s+)?(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s+)?([A-Za-z_$][\w$]*)\s*=>",
            clean,
        ):
            if in_ts_spans(match.start(), str_spans):
                continue
            is_exported = bool(match.group(1))
            fname = match.group(2)
            pname = match.group(3)
            line = clean.count("\n", 0, match.start()) + 1
            _register_ts_func(idx, mkey, rel_file, fname, pname, "", line, is_exported)

        # 3b. Extract class methods (`export class Foo { bar(x: number): Ret { ... } }`)
        for match in CLASS_HEAD_RE.finditer(clean):
            if in_ts_spans(match.start(), str_spans):
                continue
            is_exported = bool(match.group(1))
            cls_name = match.group(2)
            idx.classes.setdefault(f"{mkey}::{cls_name}", set())
            if is_exported:
                idx.module_exports[mkey].add(cls_name)
            brace_open = match.end() - 1
            cls_body, _ = extract_balanced(clean, brace_open, "{", "}")
            if cls_body is None:
                continue
            cls_body_base_line = clean.count("\n", 0, brace_open + 1) + 1
            _index_ts_class_methods(idx, mkey, rel_file, cls_name, cls_body, cls_body_base_line)

        # 4. Record `export { a, b as c }` and `export * from '...'`
        for exp_match in re.finditer(r"\bexport\s*(?:type\s*)?\{([^}]+)\}", clean):
            if in_ts_spans(exp_match.start(), str_spans):
                continue
            for part in exp_match.group(1).split(","):
                tok = part.replace("type ", "").strip()
                if not tok:
                    continue
                if " as " in tok:
                    _, alias = tok.split(" as ", 1)
                    idx.module_exports[mkey].add(alias.strip())
                else:
                    idx.module_exports[mkey].add(tok)

        if any(not in_ts_spans(m.start(), str_spans) for m in re.finditer(r"\bexport\s+\*\s+from\b", clean)):
            # Wildcard re-export module: mark exports open by clearing strict emptiness
            idx.module_exports[mkey].add("*")

    # Register unambiguous short schema names only (avoid cross-file short-name collisions!)
    for sname, owners in short_schema_owners.items():
        if len(owners) == 1:
            only_qname = next(iter(owners))
            idx.schemas[sname] = idx.schemas[only_qname]
        else:
            idx.ambiguous_schemas.append(sname)

    # Pass 2: Merge inherited `interface extends` fields (prefer same-module base, then unambiguous short name)
    for _ in range(3):
        changed_any = False
        for qname, (mkey, bases) in raw_interface_bases.items():
            child = idx.schemas.get(qname)
            if child is None:
                continue
            merged: dict[str, FieldSpec] = {}
            for bname in bases:
                bspec = idx.schemas.get(f"{mkey}::{bname}") or idx.schemas.get(bname)
                if bspec is not None:
                    merged.update(bspec.fields)
            merged.update(child.fields)
            if merged != child.fields:
                child.fields = merged
                changed_any = True
        if not changed_any:
            break

    return idx


def _index_ts_class_methods(
    idx: TsRepoIndex,
    mkey: str,
    rel_file: str,
    cls_name: str,
    cls_body: str,
    body_base_line: int,
) -> None:
    """Scan top-level methods inside a TS/JS class body."""
    i = 0
    n = len(cls_body)
    depth = 0
    in_str: str | None = None
    while i < n:
        ch = cls_body[i]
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
        if ch == "{":
            depth += 1
            i += 1
            continue
        if ch == "}":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0:
            m = CLASS_METHOD_RE.match(cls_body, i)
            if m:
                mname = m.group(1)
                if mname not in _TS_CTRL_KEYWORDS:
                    paren_open = m.end() - 1
                    raw_params, paren_close = extract_balanced(cls_body, paren_open, "(", ")")
                    if raw_params is not None:
                        raw_ret = _extract_func_return_annotation(cls_body, paren_close + 1, stop_tokens={"{", ";"})
                        line = body_base_line + cls_body.count("\n", 0, m.start(1))
                        params = _parse_ts_params(raw_params)
                        ret_schema, is_coll = _parse_ts_return_type(raw_ret)
                        qname = f"{mkey}::{cls_name}.{mname}"
                        idx.classes.setdefault(f"{mkey}::{cls_name}", set()).add(mname)
                        idx.functions[qname] = FuncSpec(
                            name=f"{cls_name}.{mname}",
                            qualified_name=qname,
                            module_key=mkey,
                            file=rel_file,
                            line=line,
                            params=params,
                            return_schema=ret_schema,
                            return_is_collection=is_coll,
                            is_method=True,
                        )
                        # Advance past method body `{ ... }` if present
                        body_brace = cls_body.find("{", paren_close + 1)
                        semi_pos = cls_body.find(";", paren_close + 1)
                        if body_brace != -1 and (semi_pos == -1 or body_brace < semi_pos):
                            _, close_b = extract_balanced(cls_body, body_brace, "{", "}")
                            i = close_b + 1
                            continue
                        i = paren_close + 1
                        continue
        i += 1


def _register_ts_func(
    idx: TsRepoIndex,
    mkey: str,
    rel_file: str,
    fname: str,
    raw_params: str,
    raw_ret: str,
    line: int,
    is_exported: bool,
) -> None:
    params = _parse_ts_params(raw_params)
    ret_schema, is_coll = _parse_ts_return_type(raw_ret)
    qname = f"{mkey}::{fname}"
    fspec = FuncSpec(
        name=fname,
        qualified_name=qname,
        module_key=mkey,
        file=rel_file,
        line=line,
        params=params,
        return_schema=ret_schema,
        return_is_collection=is_coll,
        is_method=False,
    )
    idx.functions[qname] = fspec
    if is_exported:
        idx.module_exports[mkey].add(fname)


def _extract_func_return_annotation(text: str, pos: int, stop_tokens: set[str]) -> str:
    n = len(text)
    i = pos
    while i < n and text[i].isspace():
        i += 1
    if i >= n or text[i] != ":":
        return ""
    i += 1
    start = i
    depth = 0
    while i < n:
        ch = text[i]
        if ch in ("<", "(", "[", "{"):
            if ch == "{" and depth == 0 and "{" in stop_tokens:
                # Object literal return type `: { a: number } {` vs function body `{`
                after_brace = ""
                _, close_b = extract_balanced(text, i, "{", "}")
                if close_b < n:
                    rest = text[close_b + 1 : close_b + 40].lstrip()
                    if rest.startswith("{") or rest.startswith(";"):
                        i = close_b + 1
                        continue
                break
            depth += 1
        elif ch in (">", ")", "]", "}"):
            if depth > 0:
                depth -= 1
        elif depth == 0 and ch in stop_tokens:
            break
        i += 1
    return text[start:i].strip()


def _find_top_level_arrow(tail: str) -> int:
    depth = 0
    i = 0
    n = len(tail)
    while i < n - 1:
        ch = tail[i]
        if ch == "=" and tail[i + 1] == ">" and depth == 0:
            return i
        if ch in ("<", "(", "[", "{"):
            depth += 1
        elif ch in (">", ")", "]", "}"):
            if depth > 0:
                depth -= 1
        elif depth == 0 and ch == ";":
            return -1
        i += 1
    return -1


def _is_regex_start(text: str, slash_idx: int) -> bool:
    """Heuristic: `/` starts a JS regex literal when preceded by an operator/delimiter/keyword, not a value."""
    if slash_idx + 1 >= len(text) or text[slash_idx + 1] in ("/", "*"):
        return False
    j = slash_idx - 1
    while j >= 0 and text[j].isspace():
        j -= 1
    if j < 0:
        return True
    prev = text[j]
    if prev in ("(", ",", "=", ":", "[", "!", "&", "|", "?", "{", "}", ";", "~", "^"):
        return True
    # Check preceding keyword like `return /foo/`
    m_kw = re.search(r"([A-Za-z_$][\w$]*)$", text[max(0, j - 12) : j + 1])
    if m_kw and m_kw.group(1) in ("return", "throw", "case", "typeof", "void", "delete", "await"):
        return True
    return False


def _skip_regex_literal(text: str, slash_idx: int) -> int:
    """Return index of closing `/` of a JS regex literal, or `slash_idx` if unclosed on same line."""
    i = slash_idx + 1
    n = len(text)
    in_class = False
    while i < n and text[i] != "\n":
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            return i
        i += 1
    return slash_idx


def extract_balanced(text: str, open_idx: int, open_ch: str, close_ch: str) -> tuple[str | None, int]:
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != open_ch:
        return None, open_idx
    depth = 0
    in_str: str | None = None
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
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
        if ch == "/" and _is_regex_start(text, i):
            end_rx = _skip_regex_literal(text, i)
            if end_rx > i:
                i = end_rx + 1
                continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            if close_ch == ">" and i > 0 and text[i - 1] == "=":
                i += 1
                continue
            depth -= 1
            if depth == 0:
                return text[open_idx + 1 : i], i
        i += 1
    return None, n


def _parse_ts_interface_fields(body: str) -> dict[str, FieldSpec]:
    fields: dict[str, FieldSpec] = {}
    members = _split_top_level(body, seps={";", ",", "\n"})
    prop_re = re.compile(r"^(?:readonly\s+)?(['\"]?[A-Za-z_$][\w$-]*['\"]?)(\?)?\s*:\s*(.+)$")
    for mem in members:
        m = prop_re.match(mem.strip())
        if not m:
            continue
        fname = m.group(1).strip("'\"")
        opt_q, raw_type = m.group(2), m.group(3).strip()
        tag, allows_null, lits = _parse_ts_type_expr(raw_type)
        # In TypeScript, `x: T | undefined` still requires key `x` (unlike `x?: T`).
        required = opt_q != "?"
        if allows_null and tag != "any" and "none" not in tag:
            tag = f"{tag}|none"
        fields[fname] = FieldSpec(name=fname, type_tag=tag, required=required, literals=lits)
    return fields


def _has_undefined_union(raw_type: str) -> bool:
    parts = [p.strip() for p in _split_top_level(raw_type, seps={"|"})]
    return "undefined" in parts


def _parse_ts_params(raw_params: str) -> list[ParamSpec]:
    params: list[ParamSpec] = []
    if not raw_params.strip():
        return params
    for chunk in _split_top_level(raw_params, seps={","}):
        tok = chunk.strip()
        if not tok:
            continue
        if tok.startswith("..."):
            pname = tok[3:].split(":", 1)[0].strip()
            params.append(ParamSpec(name=pname, kind="vararg", has_default=True))
            continue
        eq_parts = _split_top_level(tok, seps={"="})
        has_def = len(eq_parts) > 1
        left = eq_parts[0].strip()
        colon_parts = _split_top_level(left, seps={":"})
        name_part = colon_parts[0].strip()
        type_part = ":".join(colon_parts[1:]).strip() if len(colon_parts) > 1 else ""
        if name_part.endswith("?"):
            name_part = name_part[:-1].strip()
            has_def = True
        if name_part == "this":
            continue
        if name_part.startswith("{") or name_part.startswith("["):
            name_part = "_destructured"
        tag, _, _ = _parse_ts_type_expr(type_part) if type_part else ("any", False, ())
        params.append(ParamSpec(name=name_part, kind="pos_or_kw", has_default=has_def, type_tag=tag))
    return params


def _parse_ts_return_type(raw_ret: str) -> tuple[str | None, bool]:
    if not raw_ret:
        return None, False
    t = " ".join(raw_ret.split()).strip()
    m_prom = re.match(r"^Promise\s*<(.+)>$", t)
    if m_prom:
        return _parse_ts_return_type(m_prom.group(1).strip())

    parts = [p.strip() for p in _split_top_level(t, seps={"|"}) if p.strip()]
    allows_null = any(p in ("null", "undefined") for p in parts)
    non_null = [p for p in parts if p not in ("null", "undefined")]
    if len(non_null) == 1:
        core = non_null[0]
        if core.endswith("[]"):
            elem_tag, _, _ = _parse_ts_type_expr(core[:-2].strip())
            return elem_tag, True
        m_arr = re.match(r"^(?:Readonly)?Array\s*<(.+)>$", core)
        if m_arr:
            elem_tag, _, _ = _parse_ts_type_expr(m_arr.group(1).strip())
            return elem_tag, True
        tag, _, _ = _parse_ts_type_expr(core)
        if tag == "any":
            return None, False
        return (f"{tag}|none" if allows_null and "none" not in tag else tag), False

    tag, a_null, _ = _parse_ts_type_expr(t)
    if tag == "any":
        return None, False
    return (f"{tag}|none" if a_null and "none" not in tag else tag), False


def _parse_ts_type_expr(raw: str) -> tuple[str, bool, tuple]:
    parts = [p.strip() for p in _split_top_level(raw, seps={"|"}) if p.strip()]
    allows_null = any(p in ("null", "undefined") for p in parts)
    non_null = [p for p in parts if p not in ("null", "undefined")]
    if not non_null:
        return "none", True, ()

    lits: list = []
    all_lit = True
    for p in non_null:
        if (p.startswith("'") and p.endswith("'")) or (p.startswith('"') and p.endswith('"')):
            lits.append(p[1:-1])
        elif re.fullmatch(r"-?\d+", p):
            lits.append(int(p))
        elif p in ("true", "false"):
            lits.append(p == "true")
        else:
            all_lit = False
            break
    if all_lit and lits:
        return "literal", allows_null, tuple(lits)

    tags: list[str] = []
    for p in non_null:
        if p.endswith("[]") or re.match(r"^(?:Readonly)?Array\s*<", p):
            tags.append("list")
        elif re.match(r"^Record\s*<", p) or p.startswith("{"):
            tags.append("dict")
        else:
            base = p.split("<", 1)[0].strip()
            tags.append(TS_PRIMITIVE_MAP.get(base, base))

    uniq = list(dict.fromkeys(tags))
    return "|".join(uniq), allows_null, ()


def _split_top_level(text: str, seps: set[str]) -> list[str]:
    chunks: list[str] = []
    cur: list[str] = []
    depth = 0
    in_str: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_str = ch
            cur.append(ch)
            i += 1
            continue
        if ch == "/" and _is_regex_start(text, i):
            end_rx = _skip_regex_literal(text, i)
            if end_rx > i:
                cur.append(text[i : end_rx + 1])
                i = end_rx + 1
                continue
        if ch in ("{", "(", "[", "<"):
            depth += 1
        elif ch in ("}", ")", "]", ">"):
            if ch == ">" and i > 0 and text[i - 1] == "=":
                # Arrow `=>` is never a closing generic bracket
                pass
            elif depth > 0:
                depth -= 1
        if depth == 0 and ch in seps:
            chunks.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    if cur:
        chunks.append("".join(cur))
    return chunks
