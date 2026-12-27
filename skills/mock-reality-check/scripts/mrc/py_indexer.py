"""Python source AST indexer: extracts schemas, functions, methods, and module exports."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

from .discover import py_module_names, safe_rel_posix
from .models import FieldSpec, FuncSpec, ParamSpec, SchemaSpec

SCHEMA_BASES = {"BaseModel", "TypedDict", "NamedTuple", "SQLModel", "Struct"}
PRIMITIVE_MAP = {
    "int": "int",
    "float": "float",
    "str": "str",
    "bool": "bool",
    "dict": "dict",
    "Dict": "dict",
    "Mapping": "dict",
    "list": "list",
    "List": "list",
    "Sequence": "list",
    "Iterable": "list",
    "tuple": "list",
    "Tuple": "list",
    "set": "list",
    "Set": "list",
    "None": "none",
    "Any": "any",
    "object": "any",
}


@dataclass
class PyRepoIndex:
    schemas: dict[str, SchemaSpec] = field(default_factory=dict)
    functions: dict[str, FuncSpec] = field(default_factory=dict)
    classes: dict[str, set[str]] = field(default_factory=dict)  # qualified_class -> {method_names}
    module_symbols: dict[str, dict[str, str]] = field(default_factory=dict)  # mod -> {symbol_name -> target_qname}
    known_modules: set[str] = field(default_factory=set)
    parse_failed_files: list[str] = field(default_factory=list)
    ambiguous_schemas: list[str] = field(default_factory=list)
    star_import_files: list[str] = field(default_factory=list)
    unresolved_base_schemas: int = 0


def index_python_sources(root: Path, py_files: list[Path]) -> PyRepoIndex:
    idx = PyRepoIndex()
    parsed_trees: list[tuple[Path, str, list[str], ast.Module]] = []

    for path in py_files:
        try:
            src = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(src, filename=str(path))
        except (SyntaxError, ValueError, RecursionError, OSError):
            rel_err = safe_rel_posix(root, path)
            idx.parse_failed_files.append(rel_err)
            continue
        rel = safe_rel_posix(root, path)
        mod_names = py_module_names(root, path)
        for m in mod_names:
            idx.known_modules.add(m)
            idx.module_symbols.setdefault(m, {})
        parsed_trees.append((path, rel, mod_names, tree))

    # Pass 1: Extract classes (schemas & methods) and top-level functions + imports
    raw_imports: list[tuple[list[str], str, str, str]] = []  # (mod_names, local_alias, from_mod, orig_name)
    raw_class_bases: dict[str, tuple[list[str], list[str]]] = {}  # cls_qname -> (mod_names, [base_expr_str])
    raw_class_nodes: dict[str, tuple[ast.ClassDef, str, str, list[str]]] = {}
    short_schema_owners: dict[str, set[str]] = {}

    for _path, rel, mod_names, tree in parsed_trees:
        if not mod_names:
            continue
        primary_mod = mod_names[-1]  # Prefer stripped `src.` module name as canonical

        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    as_name = alias.asname or alias.name.split(".")[0]
                    for m in mod_names:
                        idx.module_symbols[m][as_name] = alias.name
            elif isinstance(node, ast.ImportFrom):
                from_mod = _resolve_relative_import(primary_mod, node.module, node.level, rel.endswith("__init__.py"))
                for alias in node.names:
                    if alias.name == "*":
                        if rel not in idx.star_import_files:
                            idx.star_import_files.append(rel)
                        continue
                    as_name = alias.asname or alias.name
                    raw_imports.append((mod_names, as_name, from_mod, alias.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fspec = _extract_func_spec(node, primary_mod, rel, is_method=False)
                for m in mod_names:
                    qname = f"{m}.{node.name}"
                    idx.functions[qname] = fspec
                    idx.module_symbols[m][node.name] = fspec.qualified_name
            elif isinstance(node, ast.ClassDef):
                cls_qname = f"{primary_mod}.{node.name}"
                idx.classes.setdefault(cls_qname, set())
                for m in mod_names:
                    idx.classes.setdefault(f"{m}.{node.name}", set())
                    idx.module_symbols[m][node.name] = cls_qname

                base_exprs = [b_name for b in node.bases if (b_name := _expr_dotted_or_short(b))]
                raw_class_bases[cls_qname] = (mod_names, base_exprs)
                raw_class_nodes[cls_qname] = (node, primary_mod, rel, mod_names)

                schema = _try_extract_class_schema(node, primary_mod, rel)
                if schema:
                    idx.schemas[cls_qname] = schema
                    short_schema_owners.setdefault(node.name, set()).add(cls_qname)
                    for m in mod_names:
                        idx.schemas[f"{m}.{node.name}"] = schema

                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        for m in mod_names:
                            idx.classes[f"{m}.{node.name}"].add(item.name)
                        if _is_property_accessor(item):
                            continue
                        mspec = _extract_func_spec(
                            item,
                            f"{primary_mod}.{node.name}",
                            rel,
                            is_method=not _has_decorator(item, "staticmethod"),
                        )
                        for m in mod_names:
                            idx.functions[f"{m}.{node.name}.{item.name}"] = mspec
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        for m in mod_names:
                            idx.module_symbols[m][target.id] = f"{primary_mod}.{target.id}"
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                for m in mod_names:
                    idx.module_symbols[m][node.target.id] = f"{primary_mod}.{node.target.id}"

    # Pass 2: Link `from X import Y` aliases so `@patch("consumer_mod.Y")` resolves to `X.Y`'s FuncSpec
    for _ in range(16):
        changed_imports = False
        for mod_names, as_name, from_mod, orig_name in raw_imports:
            target_qname = f"{from_mod}.{orig_name}" if from_mod else orig_name
            if from_mod in idx.module_symbols and orig_name in idx.module_symbols[from_mod]:
                target_qname = idx.module_symbols[from_mod][orig_name]
            for m in mod_names:
                if idx.module_symbols[m].get(as_name) != target_qname:
                    idx.module_symbols[m][as_name] = target_qname
                    changed_imports = True
                if target_qname in idx.functions and f"{m}.{as_name}" not in idx.functions:
                    idx.functions[f"{m}.{as_name}"] = idx.functions[target_qname]
                    changed_imports = True
                if target_qname in idx.classes:
                    if f"{m}.{as_name}" not in idx.classes:
                        idx.classes[f"{m}.{as_name}"] = idx.classes[target_qname]
                        changed_imports = True
                    for method_name in idx.classes[target_qname]:
                        orig_method = idx.functions.get(f"{target_qname}.{method_name}")
                        if orig_method and f"{m}.{as_name}.{method_name}" not in idx.functions:
                            idx.functions[f"{m}.{as_name}.{method_name}"] = orig_method
                            changed_imports = True
        if not changed_imports:
            break

    # Pass 3: Merge inherited schema fields from resolved base classes (supports multi-level inheritance & Python MRO)
    for _ in range(16):
        changed_any = False
        for cls_qname, (mod_names, base_exprs) in raw_class_bases.items():
            primary_mod = mod_names[-1]
            resolved_base_schemas: list[SchemaSpec] = []
            for bexpr in base_exprs:
                bschema = _resolve_base_schema(bexpr, primary_mod, idx)
                if bschema is not None:
                    resolved_base_schemas.append(bschema)
            if not resolved_base_schemas:
                continue
            child_schema = idx.schemas.get(cls_qname)
            if child_schema is None:
                node, pmod, rel, mnames = raw_class_nodes[cls_qname]
                inferred_td = any(bs.access_mode == "dict" for bs in resolved_base_schemas)
                child_schema = _try_extract_class_schema(
                    node, pmod, rel, force_model=True, force_typed_dict=inferred_td
                )
                if child_schema is None:
                    continue
                idx.schemas[cls_qname] = child_schema
                short_schema_owners.setdefault(node.name, set()).add(cls_qname)
                for m in mnames:
                    idx.schemas[f"{m}.{node.name}"] = child_schema
                changed_any = True
            merged_fields: dict[str, FieldSpec] = {}
            # Python MRO: leftmost base class takes precedence over rightmost base classes
            for bs in reversed(resolved_base_schemas):
                merged_fields.update(bs.fields)
            merged_fields.update(child_schema.fields)
            if merged_fields != child_schema.fields:
                child_schema.fields = merged_fields
                changed_any = True
        if not changed_any:
            break

    # Pass 4: Pre-resolve module-qualified schema references in FuncSpec.return_schema & SchemaSpec.fields
    seen_funcs: set[int] = set()
    for fspec in idx.functions.values():
        if id(fspec) in seen_funcs:
            continue
        seen_funcs.add(id(fspec))
        if fspec.return_schema:
            owner_mod = _func_owner_module(fspec.module_key, idx.known_modules)
            if owner_mod:
                fspec.return_schema = _qualify_schema_ref(fspec.return_schema, owner_mod, idx)

    seen_schemas: set[int] = set()
    for schema in idx.schemas.values():
        if id(schema) in seen_schemas:
            continue
        seen_schemas.add(id(schema))
        owner_mod = schema.qualified_name.rsplit(".", 1)[0] if "." in schema.qualified_name else ""
        if not owner_mod:
            continue
        updated_fields: dict[str, FieldSpec] = {}
        changed_f = False
        for fname, fspec_field in schema.fields.items():
            resolved_tag = _qualify_schema_ref(fspec_field.type_tag, owner_mod, idx)
            if resolved_tag != fspec_field.type_tag:
                updated_fields[fname] = FieldSpec(
                    name=fspec_field.name,
                    type_tag=resolved_tag,
                    required=fspec_field.required,
                    literals=fspec_field.literals,
                )
                changed_f = True
            else:
                updated_fields[fname] = fspec_field
        if changed_f:
            schema.fields = updated_fields

    # Register unambiguous short schema names only; record ambiguous collisions
    for sname, owners in short_schema_owners.items():
        if len(owners) == 1:
            only_qname = next(iter(owners))
            idx.schemas.setdefault(sname, idx.schemas[only_qname])
        else:
            idx.ambiguous_schemas.append(sname)

    # Count unresolved non-builtin base classes on indexed schemas
    builtin_bases = SCHEMA_BASES | {"object", "Generic", "Protocol", "ABC", "Exception"}
    for cls_qname, (mod_names, base_exprs) in raw_class_bases.items():
        if cls_qname not in idx.schemas:
            continue
        primary_mod = mod_names[-1]
        for bexpr in base_exprs:
            short_b = bexpr.split(".")[-1]
            if short_b in builtin_bases:
                continue
            if _resolve_base_schema(bexpr, primary_mod, idx) is None:
                idx.unresolved_base_schemas += 1

    return idx


def _expr_dotted_or_short(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        left = _expr_dotted_or_short(expr.value)
        return f"{left}.{expr.attr}" if left else expr.attr
    if isinstance(expr, ast.Subscript):
        return _expr_dotted_or_short(expr.value)
    return None


def _resolve_base_schema(base_expr: str, cur_mod: str, idx: PyRepoIndex) -> SchemaSpec | None:
    if base_expr in idx.schemas:
        return idx.schemas[base_expr]
    sym_table = idx.module_symbols.get(cur_mod, {})
    if base_expr in sym_table:
        target = sym_table[base_expr]
        if target in idx.schemas:
            return idx.schemas[target]
    if "." in base_expr:
        head, tail = base_expr.split(".", 1)
        if head in sym_table:
            candidate = f"{sym_table[head]}.{tail}"
            if candidate in idx.schemas:
                return idx.schemas[candidate]
    local_qname = f"{cur_mod}.{base_expr}"
    if local_qname in idx.schemas:
        return idx.schemas[local_qname]
    return None


def _resolve_relative_import(cur_mod: str, module: str | None, level: int, is_init: bool) -> str:
    if level == 0:
        return module or ""
    parts = cur_mod.split(".")
    if not is_init:
        parts = parts[:-1]
    up = level - 1
    if up > 0:
        parts = parts[:-up] if up <= len(parts) else []
    if module:
        parts.extend(module.split("."))
    return ".".join(parts)


def _has_decorator(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef, name: str) -> bool:
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name) and target.id == name:
            return True
        if isinstance(target, ast.Attribute) and target.attr == name:
            return True
    return False


def _func_owner_module(module_key: str, known_modules: set[str]) -> str | None:
    if module_key in known_modules:
        return module_key
    if "." in module_key:
        parent = module_key.rsplit(".", 1)[0]
        if parent in known_modules:
            return parent
    return None


def _qualify_schema_ref(ref: str, cur_mod: str, idx: PyRepoIndex) -> str:
    """Resolve module-qualified or imported schema names (e.g. `models.User|none` -> `pkg.models.User|none`)."""
    parts = [p.strip() for p in ref.split("|") if p.strip()]
    resolved_parts: list[str] = []
    for part in parts:
        if part == "none" or part in PRIMITIVE_MAP.values() or part == "literal":
            resolved_parts.append(part)
            continue
        bs = _resolve_base_schema(part, cur_mod, idx)
        if bs is not None:
            resolved_parts.append(bs.qualified_name)
        else:
            resolved_parts.append(part)
    return "|".join(resolved_parts)


def _is_property_accessor(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for dec in node.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if isinstance(target, ast.Name) and target.id in ("property", "cached_property"):
            return True
        if isinstance(target, ast.Attribute) and target.attr in ("property", "cached_property", "setter", "deleter", "getter"):
            return True
    return False


def _is_classvar_annotation(ann: ast.expr) -> bool:
    if isinstance(ann, ast.Subscript):
        return _expr_short_name(ann.value) == "ClassVar"
    return _expr_short_name(ann) == "ClassVar"


def _is_initvar_annotation(ann: ast.expr) -> bool:
    if isinstance(ann, ast.Subscript):
        return _expr_short_name(ann.value) == "InitVar"
    return _expr_short_name(ann) == "InitVar"


def _try_extract_class_schema(
    node: ast.ClassDef,
    mod: str,
    rel_file: str,
    force_model: bool = False,
    force_typed_dict: bool = False,
) -> SchemaSpec | None:
    is_dc = _has_decorator(node, "dataclass")
    base_names = {_expr_short_name(b) for b in node.bases}
    is_typed_dict = force_typed_dict or ("TypedDict" in base_names)
    is_model = force_model or is_dc or is_typed_dict or bool(base_names & SCHEMA_BASES)
    if not is_model:
        return None

    total_default = True
    if is_typed_dict:
        for kw in node.keywords:
            if kw.arg == "total" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                total_default = False

    fields: dict[str, FieldSpec] = {}
    for stmt in node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            fname = stmt.target.id
            if fname.startswith("_"):
                continue
            if _is_classvar_annotation(stmt.annotation) or _is_initvar_annotation(stmt.annotation):
                continue
            tag, allows_none, literals, explicit_req = _parse_type_annotation(stmt.annotation)
            has_default = stmt.value is not None and not _is_required_field_descriptor(stmt.value)
            if is_typed_dict:
                if explicit_req is not None:
                    req = explicit_req
                else:
                    req = total_default
            else:
                req = not has_default
            if allows_none and tag != "any" and "none" not in tag:
                tag = f"{tag}|none"
            fields[fname] = FieldSpec(name=fname, type_tag=tag, required=req, literals=literals)

    if not fields and not force_model:
        return None
    qname = f"{mod}.{node.name}"
    access_mode = "dict" if is_typed_dict else "attr"
    return SchemaSpec(
        name=node.name,
        qualified_name=qname,
        file=rel_file,
        line=node.lineno,
        fields=fields,
        strict_keys=True,
        access_mode=access_mode,
    )


def _is_required_field_descriptor(val: ast.expr) -> bool:
    """Detect Pydantic `Field(...)` or dataclasses `field(...)` without default / default_factory."""
    if not isinstance(val, ast.Call):
        return False
    fn = _expr_short_name(val.func)
    if fn == "Field":
        if val.args:
            first = val.args[0]
            return isinstance(first, ast.Constant) and first.value is Ellipsis
        kw_names = {kw.arg for kw in val.keywords if kw.arg}
        if "default" in kw_names:
            for kw in val.keywords:
                if kw.arg == "default" and isinstance(kw.value, ast.Constant) and kw.value.value is Ellipsis:
                    return True
            return False
        return "default_factory" not in kw_names
    if fn == "field":
        if val.args:
            return False
        kw_names = {kw.arg for kw in val.keywords if kw.arg}
        if "default" in kw_names:
            for kw in val.keywords:
                if kw.arg == "default" and _expr_short_name(kw.value) == "MISSING":
                    return True
            return False
        if "default_factory" in kw_names:
            for kw in val.keywords:
                if kw.arg == "default_factory" and _expr_short_name(kw.value) == "MISSING":
                    return True
            return False
        return True
    return False


def _extract_func_spec(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    owner: str,
    rel_file: str,
    is_method: bool,
) -> FuncSpec:
    params: list[ParamSpec] = []
    args = node.args

    pos_all = list(args.posonlyargs) + list(args.args)
    num_pos_defaults = len(args.defaults)
    default_start = len(pos_all) - num_pos_defaults

    for idx_p, arg in enumerate(pos_all):
        kind = "posonly" if idx_p < len(args.posonlyargs) else "pos_or_kw"
        has_def = idx_p >= default_start
        ptag, _, _, _ = _parse_type_annotation(arg.annotation) if arg.annotation else ("any", False, (), None)
        params.append(ParamSpec(name=arg.arg, kind=kind, has_default=has_def, type_tag=ptag))

    if args.vararg:
        params.append(ParamSpec(name=args.vararg.arg, kind="vararg", has_default=True))

    for kw_arg, kw_def in zip(args.kwonlyargs, args.kw_defaults):
        ptag, _, _, _ = _parse_type_annotation(kw_arg.annotation) if kw_arg.annotation else ("any", False, (), None)
        params.append(ParamSpec(name=kw_arg.arg, kind="kwonly", has_default=kw_def is not None, type_tag=ptag))

    if args.kwarg:
        params.append(ParamSpec(name=args.kwarg.arg, kind="kwarg", has_default=True))

    ret_schema, is_coll, ret_allows_none = _parse_return_annotation(node.returns)
    inferred_keys = _extract_returned_dict_keys(node)

    return FuncSpec(
        name=node.name,
        qualified_name=f"{owner}.{node.name}",
        module_key=owner,
        file=rel_file,
        line=node.lineno,
        params=params,
        return_schema=ret_schema,
        return_is_collection=is_coll,
        return_allows_none=ret_allows_none,
        inferred_dict_keys=inferred_keys,
        is_method=is_method,
    )


def _extract_returned_dict_keys(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Collect consistent string literal keys from direct `return {...}` statements inside the function."""
    dict_returns: list[set[str]] = []
    stack: list[ast.AST] = list(reversed(func_node.body))
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(cur, ast.Return) and isinstance(cur.value, ast.Dict):
            if all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in cur.value.keys if k is not None):
                keys = {k.value for k in cur.value.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
                if keys:
                    dict_returns.append(keys)
            continue
        children = list(ast.iter_child_nodes(cur))
        stack.extend(reversed(children))
    if not dict_returns:
        return set()
    # Intersection of non-error returns or union if single return site
    if len(dict_returns) == 1:
        return dict_returns[0]
    common = set.intersection(*dict_returns)
    return common if common else set()


def _parse_return_annotation(ann: ast.expr | None) -> tuple[str | None, bool, bool]:
    """Return (return_schema, is_collection, allows_none)."""
    if ann is None:
        return None, False, False
    # Unwrap Awaitable[T] / Coroutine[..., T] / Annotated[T, ...]
    if isinstance(ann, ast.Subscript):
        head = _expr_short_name(ann.value)
        if head in ("Awaitable", "Coroutine"):
            inner = _subscript_args(ann)[-1]
            return _parse_return_annotation(inner)
        if head == "Annotated":
            args = _subscript_args(ann)
            if args:
                return _parse_return_annotation(args[0])
        if head in ("list", "List", "Sequence", "Iterable", "set", "Set", "tuple", "Tuple"):
            args = _subscript_args(ann)
            if args and head not in ("tuple", "Tuple"):
                tag, allows_none, _, _ = _parse_type_annotation(args[0])
                if allows_none and tag != "any" and "none" not in tag:
                    tag = f"{tag}|none"
                return tag, True, False
            return "list", True, False
        if head == "Optional":
            args = _subscript_args(ann)
            if args:
                inner_schema, is_coll, _ = _parse_return_annotation(args[0])
                if inner_schema and not is_coll:
                    return (inner_schema if "none" in inner_schema else f"{inner_schema}|none"), False, True
                return inner_schema, is_coll, True
        if head == "Union":
            args = _subscript_args(ann)
            parsed = [_parse_return_annotation(a) for a in args]
            has_none = any(s == "none" or an for s, _, an in parsed)
            non_none = [(s, c) for s, c, _ in parsed if s != "none"]
            if len(non_none) == 1:
                inner_schema, is_coll = non_none[0]
                if inner_schema and not is_coll and has_none and "none" not in inner_schema:
                    return f"{inner_schema}|none", False, True
                return inner_schema, is_coll, has_none

    # Handle `X | None`
    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        left_s, left_c, left_n = _parse_return_annotation(ann.left)
        right_s, right_c, right_n = _parse_return_annotation(ann.right)
        if right_s == "none" and left_s:
            if left_c:
                return left_s, True, True
            return (left_s if "none" in left_s else f"{left_s}|none"), False, True
        if left_s == "none" and right_s:
            if right_c:
                return right_s, True, True
            return (right_s if "none" in right_s else f"{right_s}|none"), False, True
        if left_s and right_s and not left_c and not right_c:
            allows_n = left_n or right_n
            merged = "|".join(dict.fromkeys([*left_s.split("|"), *right_s.split("|")]))
            return merged, False, allows_n

    tag, allows_none, _, _ = _parse_type_annotation(ann)
    if tag == "any":
        return None, False, allows_none
    if allows_none and "none" not in tag:
        tag = f"{tag}|none"
    return tag, False, allows_none


def _parse_type_annotation(ann: ast.expr | None) -> tuple[str, bool, tuple, bool | None]:
    """Return (type_tag, allows_none, literals, explicit_required_flag)."""
    if ann is None:
        return "any", False, (), None

    if isinstance(ann, ast.Constant):
        if ann.value is None:
            return "none", True, (), None
        if isinstance(ann.value, str):
            # Forward reference string annotation e.g. "UserProfile"
            return PRIMITIVE_MAP.get(ann.value, ann.value), False, (), None

    if isinstance(ann, ast.Name):
        mapped = PRIMITIVE_MAP.get(ann.id, ann.id)
        return mapped, mapped == "none", (), None

    if isinstance(ann, ast.Attribute):
        full = _expr_dotted_name(ann) or ann.attr
        short = ann.attr
        if short in PRIMITIVE_MAP:
            return PRIMITIVE_MAP[short], short == "None", (), None
        return full, False, (), None

    if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
        lt, ln, ll, _ = _parse_type_annotation(ann.left)
        rt, rn, rl, _ = _parse_type_annotation(ann.right)
        allows_none = ln or rn or lt == "none" or rt == "none"
        tags = [t for t in (lt, rt) if t != "none"]
        if not tags:
            return "none", True, (), None
        if len(tags) == 1:
            return tags[0], allows_none, ll or rl, None
        return "|".join(tags), allows_none, (), None

    if isinstance(ann, ast.Subscript):
        head = _expr_short_name(ann.value)
        sub_args = _subscript_args(ann)
        if head in ("Required", "NotRequired") and sub_args:
            t, n, lits, _ = _parse_type_annotation(sub_args[0])
            return t, n, lits, (head == "Required")
        if head == "Annotated" and sub_args:
            return _parse_type_annotation(sub_args[0])
        if head == "Optional" and sub_args:
            t, _, lits, _ = _parse_type_annotation(sub_args[0])
            return t, True, lits, None
        if head == "Union" and sub_args:
            parsed = [_parse_type_annotation(a) for a in sub_args]
            allows_none = any(p[1] or p[0] == "none" for p in parsed)
            non_none = [p for p in parsed if p[0] != "none"]
            if len(non_none) == 1:
                return non_none[0][0], allows_none, non_none[0][2], None
            if non_none and all(p[0] == "literal" for p in non_none):
                merged_lits = tuple(lit for p in non_none for lit in p[2])
                return "literal", allows_none, merged_lits, None
            tags = list(dict.fromkeys(p[0] for p in non_none))
            return "|".join(tags) if tags else "any", allows_none, (), None
        if head == "Literal" and sub_args:
            lits = tuple(a.value for a in sub_args if isinstance(a, ast.Constant))
            return "literal", False, lits, None
        if head in ("dict", "Dict", "Mapping"):
            return "dict", False, (), None
        if head in ("list", "List", "Sequence", "Iterable", "Set", "set", "Tuple", "tuple"):
            return "list", False, (), None

    return "any", False, (), None


def _subscript_args(node: ast.Subscript) -> list[ast.expr]:
    sl = node.slice
    if isinstance(sl, ast.Tuple):
        return list(sl.elts)
    return [sl]


def _expr_short_name(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return ""


def _expr_dotted_name(expr: ast.expr) -> str | None:
    parts: list[str] = []
    cur = expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None
