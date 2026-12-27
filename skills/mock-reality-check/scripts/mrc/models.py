"""Core data structures for mock-reality-check."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class FieldSpec:
    name: str
    type_tag: str  # "int", "float", "str", "bool", "list", "dict", "none", "any", "literal:..."
    required: bool = True
    literals: tuple[Any, ...] = ()


@dataclass
class SchemaSpec:
    name: str
    qualified_name: str
    file: str
    line: int
    fields: dict[str, FieldSpec] = field(default_factory=dict)
    strict_keys: bool = True  # True for dataclass/TypedDict/BaseModel/TS interface; False for heuristic dict
    access_mode: str = "dict"  # "dict" (TypedDict / TS interface) or "attr" (dataclass / BaseModel / NamedTuple)


@dataclass
class ParamSpec:
    name: str
    kind: str  # "posonly", "pos_or_kw", "vararg", "kwonly", "kwarg"
    has_default: bool = False
    type_tag: str = "any"


@dataclass
class FuncSpec:
    name: str
    qualified_name: str  # e.g. "app.services.payment.charge_card" or "src/api/user.ts::fetchUser"
    module_key: str
    file: str
    line: int
    params: list[ParamSpec] = field(default_factory=list)
    return_schema: str | None = None  # Name or qualified_name of SchemaSpec, or primitive tag
    return_is_collection: bool = False
    return_allows_none: bool = False
    inferred_dict_keys: set[str] = field(default_factory=set)
    is_method: bool = False


@dataclass
class PayloadValue:
    kind: str  # "dict", "attr_bag", "partial_mock_bag", "list", "primitive", "unknown"
    type_tag: str  # "dict", "list", "int", "float", "str", "bool", "none", "any"
    literal_val: Any = None
    dict_entries: dict[str, PayloadValue] = field(default_factory=dict)
    list_items: list[PayloadValue] = field(default_factory=list)
    line: int = 0


def count_nested_unknowns(payload: PayloadValue) -> int:
    """Count unknown nested values inside dict/attr_bag/list payloads (excluding root itself)."""
    cnt = 0
    for val in payload.dict_entries.values():
        if val.kind == "unknown":
            cnt += 1
        else:
            cnt += count_nested_unknowns(val)
    for item in payload.list_items:
        if item.kind == "unknown":
            cnt += 1
        else:
            cnt += count_nested_unknowns(item)
    return cnt


@dataclass
class CallAssertion:
    pos_count: int
    has_star_args: bool
    kw_names: set[str]
    has_double_star: bool
    line: int


@dataclass
class Finding:
    finding_id: str
    rule_id: str
    severity: str  # "HIGH" | "MED" | "LOW"
    certainty: str  # "DEFINITE" | "POSSIBLE"
    file: str
    line: int
    test_name: str
    title: str
    detail: str
    target_ref: str | None = None  # e.g. "app/services/user.py:14"
    fix_hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MutantOutcome:
    mutant_id: str
    operator: str
    file: str
    line: int
    original_line: str
    mutated_line: str
    status: str  # "KILLED" | "SURVIVED" | "TIMEOUT" | "ERROR" | "SKIPPED"
    duration_ms: int
    exit_code: int | None = None
    output_tail: str = ""
    classification_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AuditSummary:
    repo: str
    scanned_source_files: int
    scanned_test_files: int
    indexed_functions: int
    indexed_schemas: int
    checked_mocks: int
    checked_tests: int
    resolved_mocks: int = 0
    unknown_counts: dict[str, int] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    mutants: list[MutantOutcome] = field(default_factory=list)
    blindspots: list[str] = field(default_factory=list)
    mutation_meta: dict[str, Any] = field(default_factory=dict)
    report_meta: dict[str, Any] = field(default_factory=dict)

    @property
    def total_unknowns(self) -> int:
        # Exclude sub-counters already represented in parent counters (avoid double counting)
        sub_keys = {"undeclared_alias_mocks", "rejected_value_mocks"}
        return sum(v for k, v in self.unknown_counts.items() if k not in sub_keys and isinstance(v, int) and v > 0)

    @property
    def mutation_counts(self) -> dict[str, int]:
        counts = {"KILLED": 0, "SURVIVED": 0, "TIMEOUT": 0, "ERROR": 0, "SKIPPED": 0}
        for m in self.mutants:
            counts[m.status] = counts.get(m.status, 0) + 1
        return counts

    @property
    def mutation_score(self) -> float | None:
        executed = [m for m in self.mutants if m.status in ("KILLED", "SURVIVED", "TIMEOUT", "ERROR")]
        if not executed:
            return None
        killed = sum(1 for m in executed if m.status == "KILLED")
        return round(killed / len(executed), 4)
