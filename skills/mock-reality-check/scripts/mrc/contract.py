"""Cross-language contract matching: payload-vs-schema and call-vs-signature."""

from __future__ import annotations

import difflib
from collections.abc import Iterable

from .models import CallAssertion, FieldSpec, FuncSpec, PayloadValue, SchemaSpec

PRIMITIVE_TAGS = {"int", "float", "str", "bool", "list", "dict", "none"}


def type_compatible(expected_tag: str, actual: PayloadValue, expected_literals: tuple = ()) -> tuple[bool, str]:
    """Check whether a mock PayloadValue conforms to expected type_tag / literals."""
    if expected_tag in ("any", "") or actual.kind == "unknown" or actual.type_tag == "any":
        return True, ""

    # Union tags separated by "|"
    if "|" in expected_tag:
        parts = [p.strip() for p in expected_tag.split("|") if p.strip()]
        if any(type_compatible(part, actual, expected_literals)[0] for part in parts):
            return True, ""
        return False, f"期望类型 `{expected_tag}`，实际 Mock 值为 `{actual.type_tag}`"

    if expected_tag == "literal" and expected_literals:
        if any(type(actual.literal_val) is type(lit) and actual.literal_val == lit for lit in expected_literals):
            return True, ""
        allowed = ", ".join(repr(v) for v in expected_literals)
        return False, f"期望字面量枚举 `Literal[{allowed}]`，实际 Mock 值为 `{actual.literal_val!r}`"

    if expected_tag == "float" and actual.type_tag in ("int", "float"):
        return True, ""

    if expected_tag != actual.type_tag:
        return False, f"期望类型 `{expected_tag}`，实际 Mock 值为 `{actual.type_tag}`"
    return True, ""


def _allows_none_tag(type_tag: str | None, flag: bool = False) -> bool:
    if flag:
        return True
    if not type_tag:
        return False
    parts = [p.strip() for p in type_tag.split("|") if p.strip()]
    return "none" in parts


def check_payload_against_func(
    func: FuncSpec,
    payload: PayloadValue,
    schemas: dict[str, SchemaSpec],
) -> list[tuple[str, str]]:
    """Validate a mocked return payload against a function's return contract.

    Returns a list of (certainty, human_message) mismatches.
    """
    issues: list[tuple[str, str]] = []
    if payload.kind == "unknown":
        return issues

    # Collection expectation check (e.g. list[User] vs dict)
    if func.return_is_collection:
        if payload.type_tag == "none":
            if func.return_allows_none:
                return issues
            issues.append(
                (
                    "DEFINITE",
                    f"真实函数 `{func.name}` 返回非空集合/列表类型，但 Mock 返回了 `None`",
                )
            )
            return issues
        if payload.kind != "list":
            issues.append(
                (
                    "DEFINITE",
                    f"真实函数 `{func.name}` 返回集合/列表类型，但 Mock 返回了 `{payload.type_tag}`",
                )
            )
            return issues
        items_to_check = payload.list_items
    else:
        if func.return_schema and payload.kind == "list" and func.return_schema not in ("list", "any", "list|none", "none|list"):
            issues.append(
                (
                    "DEFINITE",
                    f"真实函数 `{func.name}` 返回单对象 `{func.return_schema}`，但 Mock 返回了 `list`",
                )
            )
            return issues
        items_to_check = [payload]

    # Resolve target SchemaSpec if available
    schema = _resolve_schema(func.return_schema, schemas) if func.return_schema else None

    if schema is not None:
        item_allows_none = (
            _allows_none_tag(func.return_schema)
            if func.return_is_collection
            else _allows_none_tag(func.return_schema, func.return_allows_none)
        )
        for idx, item in enumerate(items_to_check):
            prefix = f"列表元素[{idx}] " if func.return_is_collection else ""
            issues.extend(
                _check_item_against_schema(
                    item,
                    schema,
                    schemas,
                    prefix=prefix,
                    allows_none=item_allows_none,
                )
            )
        return issues

    # Primitive return type check (e.g. -> bool, -> int, -> str)
    if func.return_schema and func.return_schema in PRIMITIVE_TAGS | {"int|none", "str|none", "bool|none", "float|none"}:
        for item in items_to_check:
            ok, msg = type_compatible(func.return_schema, item)
            if not ok:
                issues.append(("DEFINITE", f"真实函数 `{func.name}` 返回注解校验失败：{msg}"))
        return issues

    # Fallback: heuristic dict key comparison from function body `return {...}`
    if func.inferred_dict_keys:
        for idx, item in enumerate(items_to_check):
            if item.kind != "dict":
                continue
            prefix = f"列表元素[{idx}] " if func.return_is_collection else ""
            mock_keys = set(item.dict_entries.keys())
            unknown = sorted(mock_keys - func.inferred_dict_keys)
            missing = sorted(func.inferred_dict_keys - mock_keys)
            if unknown:
                hints = _suggest_keys(unknown, func.inferred_dict_keys)
                issues.append(
                    (
                        "POSSIBLE",
                        f"{prefix}Mock 字典含真实函数 `return` 语句未出现的键 `{unknown}`{hints}（真实返回键集合：`{sorted(func.inferred_dict_keys)}`）",
                    )
                )
            elif missing and mock_keys:
                issues.append(
                    (
                        "POSSIBLE",
                        f"{prefix}Mock 字典缺少真实函数 `return` 语句包含的键 `{missing}`",
                    )
                )

    return issues


def _resolve_schema(schema_ref: str | None, schemas: dict[str, SchemaSpec]) -> SchemaSpec | None:
    if not schema_ref:
        return None
    parts = [p.strip() for p in schema_ref.split("|") if p.strip() and p.strip() != "none"]
    if len(parts) != 1:
        return None
    clean = parts[0]
    if clean in schemas:
        return schemas[clean]
    # Try short name match, deduplicating by qualified_name so multi-key aliases of the same SchemaSpec don't collide
    short = clean.split(".")[-1].split("::")[-1]
    unique_matches = {s.qualified_name: s for s in schemas.values() if s.name == short}
    return next(iter(unique_matches.values())) if len(unique_matches) == 1 else None


def _check_item_against_schema(
    item: PayloadValue,
    schema: SchemaSpec,
    all_schemas: dict[str, SchemaSpec],
    prefix: str = "",
    allows_none: bool = False,
    _depth: int = 0,
) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    if _depth > 100:
        return issues
    if item.kind == "unknown":
        return issues
    if item.type_tag == "none":
        if allows_none:
            return issues
        issues.append(
            (
                "DEFINITE",
                f"{prefix}真实契约为非空结构化模型 `{schema.name}` ({schema.file}:{schema.line})，但 Mock 返回了 `None`",
            )
        )
        return issues
    if item.kind not in ("dict", "attr_bag", "partial_mock_bag"):
        if item.type_tag in PRIMITIVE_TAGS or item.kind == "list":
            issues.append(
                (
                    "DEFINITE",
                    f"{prefix}真实返回契约为结构化模型 `{schema.name}` ({schema.file}:{schema.line})，但 Mock 返回了基础类型 `{item.type_tag}`",
                )
            )
        return issues
    if schema.access_mode == "attr" and item.kind == "dict":
        issues.append(
            (
                "DEFINITE",
                f"{prefix}真实契约为属性模型 `{schema.name}` ({schema.file}:{schema.line}，通过 `.字段` 访问)，但 Mock 返回了裸 `dict`（生产代码访问属性将抛 `AttributeError`）",
            )
        )
    elif schema.access_mode == "dict" and item.kind in ("attr_bag", "partial_mock_bag"):
        issues.append(
            (
                "DEFINITE",
                f"{prefix}真实契约为字典契约 `{schema.name}` ({schema.file}:{schema.line}，通过 `['字段']` 访问)，但 Mock 返回了属性对象 `{item.type_tag}`",
            )
        )
    check_missing = item.kind != "partial_mock_bag"
    issues.extend(_diff_dict_against_schema(item, schema, all_schemas, prefix, check_missing=check_missing, _depth=_depth))
    return issues


def _diff_dict_against_schema(
    item: PayloadValue,
    schema: SchemaSpec,
    all_schemas: dict[str, SchemaSpec],
    prefix: str = "",
    check_missing: bool = True,
    _depth: int = 0,
) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    certainty = "DEFINITE" if schema.strict_keys else "POSSIBLE"
    real_keys = set(schema.fields.keys())
    mock_keys = set(item.dict_entries.keys())

    unknown = sorted(mock_keys - real_keys)
    if unknown and schema.strict_keys:
        hints = _suggest_keys(unknown, real_keys)
        issues.append(
            (
                certainty,
                f"{prefix}Mock 载荷包含幻觉/过期字段 `{unknown}`{hints}，不在契约 `{schema.name}` ({schema.file}:{schema.line}) 中",
            )
        )

    if check_missing:
        required_keys = {k for k, f in schema.fields.items() if f.required}
        missing = sorted(required_keys - mock_keys)
        if missing:
            issues.append(
                (
                    certainty,
                    f"{prefix}Mock 载荷缺失必填字段 `{missing}`（契约 `{schema.name}` 定义于 {schema.file}:{schema.line}）",
                )
            )

    for key in sorted(mock_keys & real_keys):
        fspec: FieldSpec = schema.fields[key]
        val = item.dict_entries[key]
        nested_schema = _resolve_schema(fspec.type_tag, all_schemas)
        if nested_schema is not None:
            issues.extend(
                _check_item_against_schema(
                    val,
                    nested_schema,
                    all_schemas,
                    prefix=f"{prefix}字段 `{key}` -> ",
                    allows_none=_allows_none_tag(fspec.type_tag),
                    _depth=_depth + 1,
                )
            )
            continue
        if fspec.type_tag in PRIMITIVE_TAGS or "|" in fspec.type_tag or fspec.type_tag == "literal":
            ok, msg = type_compatible(fspec.type_tag, val, fspec.literals)
            if not ok:
                issues.append(
                    (
                        "DEFINITE",
                        f"{prefix}字段 `{key}` 类型漂移（契约 `{schema.name}`）：{msg}",
                    )
                )
    return issues


def _suggest_keys(unknown_keys: Iterable[str], real_keys: set[str]) -> str:
    suggestions: list[str] = []
    real_list = sorted(real_keys)
    for uk in unknown_keys:
        close = difflib.get_close_matches(uk, real_list, n=1, cutoff=0.55)
        if close:
            suggestions.append(f"`{uk}` -> 疑似 `{close[0]}`")
    return f"（{'; '.join(suggestions)}）" if suggestions else ""


def check_call_against_signature(func: FuncSpec, call: CallAssertion, bound_method: bool = True) -> str | None:
    """Validate positional & keyword argument counts/names against real FuncSpec."""
    params = list(func.params)
    if func.is_method and bound_method and params and params[0].name in ("self", "cls"):
        params = params[1:]

    has_vararg = any(p.kind == "vararg" for p in params)
    has_kwarg = any(p.kind == "kwarg" for p in params)
    pos_params = [p for p in params if p.kind in ("posonly", "pos_or_kw")]
    kw_allowed = {p.name for p in params if p.kind in ("pos_or_kw", "kwonly")}

    if not call.has_star_args and not has_vararg and call.pos_count > len(pos_params):
        return (
            f"位置参数过多：真实函数 `{func.name}` ({func.file}:{func.line}) "
            f"最多接受 {len(pos_params)} 个位置参数，测试传入/断言了 {call.pos_count} 个"
        )

    if not has_kwarg:
        bad_kw = sorted(call.kw_names - kw_allowed)
        if bad_kw:
            hints = _suggest_keys(bad_kw, kw_allowed)
            return (
                f"未知关键字参数 `{bad_kw}`{hints}：真实函数 `{func.name}` ({func.file}:{func.line}) "
                f"仅接受 `{sorted(kw_allowed)}`"
            )

    # 仅 pos_or_kw 参数会与同名关键字重复绑定；posonly 同名关键字进入 **kwargs，合法
    pos_names = {p.name for p in pos_params[: call.pos_count] if p.kind == "pos_or_kw"}
    dup_args = sorted(pos_names & call.kw_names)
    if dup_args:
        return (
            f"参数重复绑定 `{dup_args}`：真实函数 `{func.name}` ({func.file}:{func.line}) "
            f"同时以位置参数和关键字参数传入，运行时将抛 TypeError"
        )

    if not call.has_star_args and not call.has_double_star:
        # Check required parameters satisfied
        filled_pos = pos_params[: call.pos_count]
        filled_names = {p.name for p in filled_pos} | call.kw_names
        missing_req = [
            p.name
            for p in params
            if p.kind in ("posonly", "pos_or_kw", "kwonly") and not p.has_default and p.name not in filled_names
        ]
        if missing_req:
            return (
                f"缺少必填参数 `{missing_req}`：真实函数 `{func.name}` ({func.file}:{func.line}) 调用签名不满足"
            )

    return None
