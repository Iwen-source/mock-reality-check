"""Core data structures for mock-reality-check."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

# 尽力脱敏（best-effort）：覆盖主流凭据形态，但不可能完备；
# 报告仍不应直接贴到公开渠道而不复核。顺序敏感：先整块/整串形态，再键值形态。
_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # PEM 私钥块（含未闭合到文本末尾的截断块）
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        "[REDACTED PRIVATE KEY]",
    ),
    # URL 内嵌凭据 scheme://user:pass@host（scheme 限长+起点锚定防回溯）
    (
        re.compile(r"((?<![A-Za-z0-9+.\-])[A-Za-z][A-Za-z0-9+.\-]{0,31}://)[^\s/@:]{1,256}:[^\s/@]{1,256}@"),
        r"\1[REDACTED]@",
    ),
    # Authorization: Bearer/Basic/Token <value>（Basic 须带 Authorization 前缀，避免误伤英文 prose）
    (
        re.compile(
            r"((?:Authorization\s*:\s*(?:Bearer|Basic|Token)|Bearer)\s+)[A-Za-z0-9._\-+/=]{8,}",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # JWT
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{4,}\.[A-Za-z0-9_\-]{4,}\b"), "[REDACTED]"),
    # 主流 token 前缀
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_\-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|"
            r"xox[baprs]-[A-Za-z0-9\-]{8,}|(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[A-Za-z0-9_\-]{20,}|"
            r"glpat-[A-Za-z0-9_\-]{12,}|npm_[A-Za-z0-9]{20,}|pypi-[A-Za-z0-9_\-]{16,}|hf_[A-Za-z0-9]{20,})\b"
        ),
        "[REDACTED]",
    ),
    # 键值形态：键名任一分段含敏感词（含 AWS_SECRET_ACCESS_KEY 这类复合名），
    # 值可为带引号多词串、JSON 风格 "key": "value"，或裸 token。
    (
        # (?<![...]) 锚定键名起点 + 键长上限，避免长字母串上的灾难性回溯
        re.compile(
            r"((?<![A-Za-z0-9_.\-])[\"']?[A-Za-z0-9_.\-]{0,64}?(?:api[_-]?key|secret|token|password|passwd|credential|"
            r"private[_-]?key|access[_-]?key|auth)[A-Za-z0-9_.\-]{0,64}[\"']?\s*(?:==|[:=])\s*)"
            r"(?!(?:Basic|Bearer|Token)\s+\[REDACTED\])(?:\"[^\"]*\"|'[^']*'|[^\s'\",;\[\]]{4,})",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
)


def redact_secrets(text: str) -> str:
    """Best-effort redaction of common credential shapes before text is persisted in reports."""
    if not text:
        return text
    cleaned = text
    for pat, repl in _REDACT_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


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
    stack: list[PayloadValue] = [*payload.dict_entries.values(), *payload.list_items]
    while stack:
        val = stack.pop()
        if val.kind == "unknown":
            cnt += 1
        else:
            stack.extend(val.dict_entries.values())
            stack.extend(val.list_items)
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
        data = asdict(self)
        # title/detail 等可能内嵌被审代码片段，落盘前尽力脱敏
        for key in ("title", "detail", "fix_hint", "test_name", "target_ref"):
            if isinstance(data.get(key), str):
                data[key] = redact_secrets(data[key])
        return data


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
        data = asdict(self)
        # original_line/mutated_line 是被审源码原行，可能含硬编码凭据
        for key in ("original_line", "mutated_line", "output_tail", "classification_note"):
            if isinstance(data.get(key), str):
                data[key] = redact_secrets(data[key])
        return data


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
