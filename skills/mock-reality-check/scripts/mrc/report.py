"""Report serialization (Markdown + JSON) and rule dictionary for explain command."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .models import AuditSummary, redact_secrets


def _md_code_span(text: str, escape_pipe: bool = False) -> str:
    """Wrap text in a Markdown inline code span that safely handles embedded backticks and table pipes."""
    # 文件名/测试名含换行时折叠，避免破版注入新行结构
    s = " ".join(text.splitlines())
    s = s.replace("|", "\\|") if escape_pipe else s
    runs = re.findall(r"`+", s)
    fence_len = (max(len(r) for r in runs) + 1) if runs else 1
    fence = "`" * fence_len
    pad = " " if s.startswith("`") or s.endswith("`") else ""
    return f"{fence}{pad}{s}{pad}{fence}"


def _md_escape_inline(text: str) -> str:
    """Escape code-derived text so it cannot inject links/images/HTML/headings into the report.

    Collapses whitespace (no injected headings/lists) and escapes Markdown/HTML
    metacharacters; the rendered text stays readable as plain prose.
    """
    collapsed = " ".join(redact_secrets(text).split())
    out: list[str] = []
    for ch in collapsed:
        if ch in "\\`*_[]<>!#|":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _redact_value(value: object) -> object:
    """Recursively redact strings inside mutation_meta/blindspots before persisting."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    return value


def _md_fenced_block(text: str, lang: str = "text") -> list[str]:
    """Wrap text in a Markdown fenced code block whose fence cannot be broken by embedded backticks."""
    runs = re.findall(r"`+", text)
    fence_len = max(3, (max(len(r) for r in runs) + 1) if runs else 3)
    fence = "`" * fence_len
    return [f"{fence}{lang}", text, fence]

RULE_CATALOG: dict[str, dict[str, str]] = {
    "MRC001": {
        "name": "GHOST_PATCH_TARGET（幽灵 Patch / Spy 目标）",
        "severity": "HIGH",
        "summary": "测试 Patch / Spy / vi.mock 指向了目标模块中不存在的幻觉符号、未导入符号或已删除路径。",
        "remediation": "核查被测模块实际导入的符号命名（遵循 Patch where it is used 原则），并在 Python 中添加 `autospec=True`。",
    },
    "MRC002": {
        "name": "MOCK_RETURN_SHAPE_DRIFT（Mock 返回契约漂移）",
        "severity": "HIGH",
        "summary": "Mock 伪造的返回值与真实函数的返回类型契约（dataclass / Pydantic / TypedDict / TS interface / 真实 return 字典）不一致，包括幻觉字段、缺失必填字段、字段类型冲突或裸 dict 冒充属性模型。",
        "remediation": "直接使用真实模型构造函数或共享测试工厂构造返回值，禁止手写残缺/过期的裸字典。",
    },
    "MRC003": {
        "name": "CALL_SIGNATURE_DRIFT（Mock 调用参数签名冲突）",
        "severity": "HIGH",
        "summary": "`assert_called_with` / `toHaveBeenCalledWith` 或对 Mock 的调用传入了超过真实签名上限的位置参数、未知关键字参数或漏传必填参数。",
        "remediation": "对照真实函数定义更新调用参数断言，并开启 `autospec=True` 让运行时自动拦截签名不匹配。",
    },
    "MRC004": {
        "name": "UNCONSTRAINED_INTERNAL_MOCK（内部符号未开启规格约束）",
        "severity": "MED",
        "summary": "对仓库内部模块使用 `patch(...)` 时未开启 `autospec=True` / `spec_set`，后续接口变更时 MagicMock 会静默吞掉参数错误与属性拼写错误。",
        "remediation": "在所有针对内部模块/类的 `patch(...)` 调用中显式加上 `autospec=True`。",
    },
    "MRC005": {
        "name": "TAUTOLOGICAL_SUT_MOCK（被测对象自 Mock）",
        "severity": "HIGH",
        "summary": "测试把被测函数（SUT）自身 Mock 掉并直接调用 Mock 对象断言返回值，业务代码 0 行被真实执行。",
        "remediation": "删除对被测函数自身的 Patch，调用真实被测函数，仅隔离其外部 I/O 或下游边界依赖。",
    },
    "MRC006": {
        "name": "HOLLOW_ASSERTION（空壳/恒真/弱存在性断言）",
        "severity": "HIGH / MED",
        "summary": "测试无任何断言、仅含恒真断言（`assert True`）、或在配置了 Mock 后仅断言 `is not None` / `assert_called()` 而未核验任何业务输出。",
        "remediation": "对业务返回值的核心字段、状态变更或抛出异常类型与消息添加精确断言。",
    },
    "MRC007": {
        "name": "SURVIVING_MUTANT（存活变异体 / 假绿灯测试）",
        "severity": "HIGH",
        "summary": "在工作副本（非安全隔离环境）中故意篡改业务代码的条件分支、算术运算符或返回值后，所选测试命令仍返回 0，提示测试可能未覆盖或未有效校验该逻辑。",
        "remediation": "针对存活变异体所在的分支与返回值补充反向用例和精确值断言，复跑 `mutate` 直至该变异体被 KILLED。",
    },
}


def write_reports(summary: AuditSummary, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "report.json"
    md_path = out_dir / "report.md"

    counts = summary.mutation_counts
    executed_mutants = counts["KILLED"] + counts["SURVIVED"] + counts["TIMEOUT"] + counts["ERROR"]

    payload = {
        "report_meta": summary.report_meta,
        "repo": summary.repo,
        "metrics": {
            "scanned_source_files": summary.scanned_source_files,
            "scanned_test_files": summary.scanned_test_files,
            "indexed_functions": summary.indexed_functions,
            "indexed_schemas": summary.indexed_schemas,
            "checked_mocks": summary.checked_mocks,
            "resolved_mocks": summary.resolved_mocks,
            "unresolved_mocks": (
                summary.unknown_counts.get("unresolved_targets", 0)
                + summary.unknown_counts.get("ts_unresolved_mocks", 0)
            ),
            "checked_mocks_definition": "attempted mock/patch/spy/mockValue sites across Python and TS; invariant: checked_mocks == resolved_mocks + unresolved_mocks",
            "checked_tests": summary.checked_tests,
            "total_unknowns": summary.total_unknowns,
            "total_unknowns_note": "Excludes sub-counters already represented in parent counters (undeclared_alias_mocks in ts_unresolved_mocks; rejected_value_mocks in resolved_mocks) to avoid double counting.",
            "unknown_counts": summary.unknown_counts,
            "unknown_counts_by_level": {
                "file_level": {
                    k: summary.unknown_counts[k]
                    for k in ("parse_failed_files", "skipped_conftest_files", "skipped_external_symlinks", "skipped_inrepo_dir_symlinks", "skipped_generic_dir_files", "unclassified_test_dir_files", "oversized_files", "star_import_files", "commonjs_exports_files", "reexport_from_files")
                    if summary.unknown_counts.get(k, 0) > 0
                },
                "mock_level": {
                    k: summary.unknown_counts[k]
                    for k in ("unresolved_targets", "ts_unresolved_mocks", "undeclared_alias_mocks", "rejected_value_mocks", "conftest_dynamic_mocks")
                    if summary.unknown_counts.get(k, 0) > 0
                },
                "payload_and_schema_level": {
                    k: summary.unknown_counts[k]
                    for k in ("unknown_payloads", "ambiguous_schemas", "unresolved_base_schemas")
                    if summary.unknown_counts.get(k, 0) > 0
                },
            },
            "total_findings": len(summary.findings),
            "high_findings": sum(1 for f in summary.findings if f.severity == "HIGH"),
            "med_findings": sum(1 for f in summary.findings if f.severity == "MED"),
            "total_mutants": len(summary.mutants),
            "executed_mutants": executed_mutants,
            "killed_mutants": counts["KILLED"],
            "survived_mutants": counts["SURVIVED"],
            "timeout_mutants": counts["TIMEOUT"],
            "error_mutants": counts["ERROR"],
            "skipped_mutants": counts["SKIPPED"],
            "mutation_score": summary.mutation_score,
            "mutation_score_formula": "KILLED / (KILLED + SURVIVED + TIMEOUT + ERROR)",
        },
        "findings": [f.to_dict() for f in summary.findings],
        "mutants": [m.to_dict() for m in summary.mutants],
        "mutation_meta": _redact_value(summary.mutation_meta),
        "blindspots": _redact_value(summary.blindspots),
    }
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(summary), encoding="utf-8")
    return md_path, json_path


def render_markdown(summary: AuditSummary) -> str:
    high_cnt = sum(1 for f in summary.findings if f.severity == "HIGH")
    med_cnt = sum(1 for f in summary.findings if f.severity == "MED")
    lines: list[str] = [
        "# Mock 契约漂移与测试真伪审计报告",
        "",
    ]
    if summary.report_meta:
        rm = summary.report_meta
        diff_part = f" | Diff 基线：{_md_code_span(str(rm['diff_ref']))}" if rm.get("diff_ref") else ""
        lines.append(
            f"> 工具版本：`{rm.get('tool_version', 'unknown')}` | Schema：`{rm.get('schema_version', '1.1')}` | "
            f"命令：`{rm.get('command', '')}` | 生成时间：`{rm.get('generated_at', '')}`{diff_part}"
        )
        lines.append("")
    lines.extend([
        "## 1. 扫描概览",
        "",
        f"- 仓库：{_md_code_span(summary.repo)}",
        f"- 索引业务源文件：`{summary.scanned_source_files}`（提取函数/方法 `{summary.indexed_functions}` 个，结构化契约 `{summary.indexed_schemas}` 个）",
        f"- 审计测试文件：`{summary.scanned_test_files}`（检查测试用例 `{summary.checked_tests}` 个，尝试检查 Mock 站点 `{summary.checked_mocks}` 处 / 成功解析契约 `{summary.resolved_mocks}` 处，未解析/未知项 `{summary.total_unknowns}` 处）",
        f"- 检出问题总数：`{len(summary.findings)}`（HIGH: `{high_cnt}`，MED: `{med_cnt}`）",
    ])
    if summary.mutants:
        counts = summary.mutation_counts
        executed = counts["KILLED"] + counts["SURVIVED"] + counts["TIMEOUT"] + counts["ERROR"]
        score_pct = f"{(summary.mutation_score or 0.0) * 100:.1f}%"
        extra_skip = f" / 跳过 `{counts['SKIPPED']}`" if counts["SKIPPED"] else ""
        lines.append(
            f"- 工作副本微变异击杀率：`{score_pct}`"
            f"（KILLED `{counts['KILLED']}` / SURVIVED `{counts['SURVIVED']}` / "
            f"TIMEOUT `{counts['TIMEOUT']}` / ERROR `{counts['ERROR']}`{extra_skip} / 执行分母 `{executed}`）"
        )
        lines.append("- 计分口径：`KILLED / (KILLED + SURVIVED + TIMEOUT + ERROR)`（TIMEOUT 与 ERROR 不计入击杀，SKIPPED 不计入分母）。")
        total_cands = summary.mutation_meta.get("total_candidates")
        cov_files = summary.mutation_meta.get("covered_source_files")
        tot_files = summary.mutation_meta.get("total_source_files")
        if total_cands is not None and cov_files is not None and tot_files is not None:
            lines.append(
                f"- 变异采样覆盖：从 `{total_cands}` 个候选中按文件轮询抽取 `{len(summary.mutants)}` 个，"
                f"覆盖业务源文件 `{cov_files}/{tot_files}` 个。"
            )
        if summary.mutation_meta.get("inconclusive_mutation"):
            lines.append("- **警告**：本次变异无有效结论（全部变异体均为 TIMEOUT / ERROR / SKIPPED），不构成有效变异验证。")
    elif summary.mutation_meta.get("baseline_failed"):
        lines.append("- **变异未执行：基线测试失败**（静态审计发现已保留；请先修复基线测试或通过 `--env` 放行必需环境变量）。")
        base_tail = summary.mutation_meta.get("baseline_output_tail") or ""
        if base_tail:
            lines.append("")
            lines.extend(_md_fenced_block(redact_secrets(str(base_tail))))
    elif summary.mutation_meta.get("zero_candidates"):
        lines.append("- **警告**：未生成有效变异候选，本报告不构成变异验证。")
    if summary.mutation_meta:
        lines.append("")
        lines.append("> **工作副本边界提示**：微变异在工作副本（非安全隔离环境）中运行，继承当前用户权限与网络访问能力，仅对可信项目执行。报告输出尾部按 2KB 截断并尽力脱敏（best-effort，不保证覆盖所有凭据形态，公开分享前请复核）。")
        passed_envs = summary.mutation_meta.get("passed_env_names") or []
        if passed_envs:
            lines.append(f"- 透传环境变量名（仅名称，不含值）：{_md_code_span(', '.join(passed_envs))}")
        shared_dirs = summary.mutation_meta.get("shared_dirs") or []
        if shared_dirs:
            lines.append(f"- 链接共享目录（测试写入会落回原仓库，默认不共享，由 `--share-deps` 开启）：{_md_code_span(', '.join(shared_dirs))}")
        else:
            lines.append("- 共享目录策略：默认全复制模式（不链接原仓库目录，不写回原仓库）。")
        dotenv_skipped = summary.mutation_meta.get("dotenv_skipped") or []
        if dotenv_skipped:
            lines.append(f"- 默认排除的 `.env*` 文件：{_md_code_span(', '.join(dotenv_skipped))}")
        elif summary.mutation_meta.get("copy_dotenv"):
            lines.append("- 注意：已启用 `--copy-dotenv`，`.env*` 与凭据文件已复制到工作副本中。")
        credential_skipped = summary.mutation_meta.get("credential_skipped") or []
        if credential_skipped:
            lines.append(
                f"- 默认排除的凭据文件（.npmrc/.pypirc/*.pem/*.key/id_rsa 等，`--copy-dotenv` 可显式包含）："
                f"{_md_code_span(', '.join(credential_skipped))}"
            )
        oversized_targets = summary.mutation_meta.get("oversized_target_files") or []
        if oversized_targets:
            lines.append(
                f"- 超过变异源文件大小上限（5MB）而未生成变异的目标文件：{_md_code_span(', '.join(oversized_targets))}"
            )
        skipped_paths = summary.mutation_meta.get("skipped_paths") or []
        if skipped_paths:
            lines.append(f"- 工作副本中跳过的目录/文件：{_md_code_span(', '.join(skipped_paths))}")
        skipped_other_lang = summary.mutation_meta.get("skipped_other_lang_sources") or []
        if skipped_other_lang:
            lines.append(
                f"- 混合仓库按探测运行器自动跳过的异语言源文件（不在本次变异覆盖内）：{_md_code_span(', '.join(skipped_other_lang))}"
            )

    lines.extend(["", "## 2. 问题清单", ""])
    if not summary.findings:
        lines.append(
            f"在已检查的 `{summary.checked_tests}` 个测试用例、`{summary.checked_mocks}` 处 Mock"
            f"（成功解析契约 `{summary.resolved_mocks}` 处）中，未检出命中当前规则的问题；"
            f"另有 `{summary.total_unknowns}` 处未解析/未知项不在本次结论覆盖范围内（详见盲区章节）。"
        )
    else:
        for f in summary.findings:
            cert_tag = "" if f.certainty == "DEFINITE" else " `[可能]`"
            ref_part = f"（真实契约：{_md_code_span(f.target_ref)}）" if f.target_ref else ""
            lines.append(f"### [{f.finding_id}] [{f.severity}] `{f.rule_id}` {_md_escape_inline(f.title)}{cert_tag}")
            lines.append(f"- 位置：{_md_code_span(f'{f.file}:{f.line}')}（测试：{_md_code_span(f.test_name)}）{ref_part}")
            lines.append(f"- 证据：{_md_escape_inline(f.detail)}")
            if f.fix_hint:
                lines.append(f"- 修复建议：{_md_escape_inline(f.fix_hint)}")
            lines.append("")

    if summary.mutants:
        lines.extend(["## 3. 微变异执行明细", "", "| ID | 算子 | 位置 | 状态 | 退出码 | 原始代码 | 变异后代码 | 耗时 |", "|---|---|---|---|---|---|---|---|"])
        for m in summary.mutants:
            orig_c = _md_code_span(redact_secrets(m.original_line), escape_pipe=True)
            mut_c = _md_code_span(redact_secrets(m.mutated_line), escape_pipe=True)
            loc_c = _md_code_span(f"{m.file}:{m.line}", escape_pipe=True)
            ec_str = str(m.exit_code) if m.exit_code is not None else "-"
            lines.append(f"| `{m.mutant_id}` | `{m.operator}` | {loc_c} | **{m.status}** | `{ec_str}` | {orig_c} | {mut_c} | {m.duration_ms}ms |")
        lines.append("")
        detail_mutants = [m for m in summary.mutants if m.status in ("SURVIVED", "ERROR", "TIMEOUT") and (m.output_tail or m.classification_note)]
        if detail_mutants:
            lines.extend(["### 异常/存活变异体输出尾部", ""])
            for m in detail_mutants:
                note_part = f"（{_md_escape_inline(m.classification_note)}）" if m.classification_note else ""
                lines.append(f"#### `{m.mutant_id}` [{m.status}] {_md_code_span(f'{m.file}:{m.line}')}{note_part}")
                if m.output_tail:
                    lines.extend(_md_fenced_block(redact_secrets(m.output_tail)))
                lines.append("")

    if summary.blindspots or summary.total_unknowns > 0:
        lines.extend(["## 4. 静态盲区与未解析统计", ""])
        if summary.total_unknowns > 0:
            unk_labels = {
                "parse_failed_files": "[文件级] 语法错误跳过的文件数",
                "skipped_conftest_files": "[文件级] 跳过未审的 conftest.py 文件数",
                "skipped_external_symlinks": "[文件级] 跳过的仓库外或悬空符号链接数",
                "skipped_inrepo_dir_symlinks": "[文件级] 未进入的仓内目录符号链接数",
                "skipped_generic_dir_files": "[文件级] 通用目录名（build/dist/env/coverage/.tmp）跳过的源码/测试文件数",
                "unclassified_test_dir_files": "[文件级] 测试目录下未分类（非测试命名且无测试定义）文件数",
                "oversized_files": "[文件级] 超过扫描大小上限（2MB）跳过的文件数",
                "star_import_files": "[文件级] 含 `from ... import *` 的源文件数",
                "commonjs_exports_files": "[文件级] 使用 CommonJS (`module.exports`/`exports.*`) 未索引的文件数",
                "reexport_from_files": "[文件级] 使用 `export { ... } from` 重导出未链接函数体的文件数",
                "unresolved_targets": "[Mock级] Python 未解析/外部/幽灵 Patch 数",
                "ts_unresolved_mocks": "[Mock级] TS/JS 未解析/外部/幽灵 Mock/Spy 数",
                "undeclared_alias_mocks": "[Mock级] 未在 tsconfig 声明的 `@/` 别名 Mock 数（已计入 TS 未解析）",
                "rejected_value_mocks": "[Mock级] TS `mockRejectedValue` 异常载荷数（已计入成功解析 Mock，不重复计入 total_unknowns，不按正常返回契约校验）",
                "conftest_dynamic_mocks": "[Mock级] conftest 模块级 `.start()` 动态 Mock 数",
                "unknown_payloads": "[载荷级] 动态/未知/嵌套未知 Mock 返回载荷数",
                "ambiguous_schemas": "[Schema级] 同名 Schema 短名冲突数",
                "unresolved_base_schemas": "[Schema级] 未解析的外部/动态基类数",
            }
            for key, label in unk_labels.items():
                val = summary.unknown_counts.get(key, 0)
                if val > 0:
                    lines.append(f"- {label}：`{val}`")
        for b in summary.blindspots:
            lines.append(f"- {redact_secrets(b)}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
