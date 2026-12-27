"""CLI orchestration for mock-reality-check (scan, mutate, verify, explain)."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .discover import RepoLayout, discover_repo, git_changed_lines, safe_rel_posix
from .models import AuditSummary, Finding
from .mutator import BaselineFailureError, DEFAULT_MAX_MUTANT_TIMEOUT, run_micro_mutations
from .py_auditor import audit_python_tests
from .py_indexer import index_python_sources
from .report import RULE_CATALOG, _md_code_span, write_reports
from .ts_auditor import audit_ts_tests
from .ts_indexer import index_ts_sources

SEVERITY_RANK = {"LOW": 1, "MED": 2, "HIGH": 3}
# 数值参数硬上限：拒绝 nan/inf 与离谱值，避免超时/预算上限被绕过（M-4）
MAX_MUTANTS_CAP = 10000
MAX_MUTANT_TIMEOUT_CAP = 3600.0
MUTATION_BUDGET_CAP = 86400.0
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_()]*")


class _MrcArgumentParser(argparse.ArgumentParser):
    """参数错误统一退出 3（文档语义），与「发现达阈值」的 2 区分；--help 仍为 0。"""

    def error(self, message: str) -> None:  # type: ignore[override]
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: error: {message}\n")


def main(argv: list[str] | None = None) -> int:
    # 兼顾脚本和 wheel 的 mrc 入口，避免 Windows 重定向输出采用 ASCII/CP1252。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "explain":
            return _cmd_explain(args)
        if args.command in ("scan", "mutate", "verify"):
            return _cmd_audit(args)
        parser.print_help()
        return 3
    except Exception as exc:
        print(f"[mrc ERROR] {exc}", file=sys.stderr)
        return 3


def _build_parser() -> argparse.ArgumentParser:
    p = _MrcArgumentParser(
        prog="mrc.py",
        description=(
            "mock-reality-check: Static Mock-Contract Drift (deterministic) & "
            "Working-Copy Micro-Mutation Auditor (non-isolated; run only on trusted repos)"
        ),
    )
    sub = p.add_subparsers(dest="command", required=True, parser_class=_MrcArgumentParser)

    for cmd_name, help_text, desc_text in (
        (
            "scan",
            "Static AST audit for hallucinated mocks, schema drift, and hollow assertions (MRC001-MRC006)",
            "Static audit (reads source and tests only; never executes target project code).",
        ),
        (
            "mutate",
            "Working-copy (non-isolated) micro-mutation audit on trusted repos to expose fake green tests (MRC007)",
            "WARNING: Runs project tests in a working copy (NOT a security sandbox; inherits current user permissions and network). Run ONLY on trusted repos.",
        ),
        (
            "verify",
            "Run both static AST contract scan and working-copy (non-isolated) micro-mutation audit on trusted repos",
            "WARNING: Runs static scan plus project tests in a working copy (NOT a security sandbox; inherits current user permissions and network). Run ONLY on trusted repos.",
        ),
    ):
        sp = sub.add_parser(cmd_name, help=help_text, description=desc_text)
        sp.add_argument("repo", help="Path to target repository")
        sp.add_argument("--out", help="Output report directory (default: <repo>/.mrc/report)")
        sp.add_argument("--diff", help="Only audit files/lines changed since git ref (e.g. HEAD or main; keeps drift caused by changed source contracts)")
        sp.add_argument("--fail-on", choices=["HIGH", "MED", "LOW"], default="HIGH", help="Blocking severity threshold")
        sp.add_argument("--json-stdout", action="store_true", help="Print JSON summary to stdout")
        if cmd_name in ("mutate", "verify"):
            sp.add_argument("--target", nargs="*", help="Specific source file(s) relative to repo to mutate")
            sp.add_argument("--tests", nargs="*", help="Specific test file(s) relative to repo to execute")
            sp.add_argument("--cmd", help="Custom test command string (auto-detected if omitted; parsed with platform shlex rules)")
            sp.add_argument("--max-mutants", type=int, default=20, help=f"Maximum mutants to run (1..{MAX_MUTANTS_CAP}; default: 20)")
            sp.add_argument(
                "--max-mutant-timeout",
                type=float,
                default=DEFAULT_MAX_MUTANT_TIMEOUT,
                help=f"Per-mutant timeout cap in seconds (finite, <= {int(MAX_MUTANT_TIMEOUT_CAP)}; default: {int(DEFAULT_MAX_MUTANT_TIMEOUT)}s; baseline capped at min(this, 60s))",
            )
            sp.add_argument(
                "--mutation-budget",
                type=float,
                default=0.0,
                help=f"Soft total mutation budget in seconds (0 = unlimited, finite, <= {int(MUTATION_BUDGET_CAP)}; checked before each mutant, so total may exceed it by up to one mutant timeout; remaining mutants marked SKIPPED)",
            )
            sp.add_argument(
                "--env",
                action="append",
                default=[],
                metavar="NAME",
                help="Allowlist an extra environment variable name to pass to test subprocesses (repeatable; values are never logged)",
            )
            sp.add_argument(
                "--share-deps",
                action="store_true",
                help="Opt in to linking root node_modules/.cache/.turbo to speed up copy (WARNING: test writes to shared dirs affect original repo)",
            )
            sp.add_argument(
                "--no-share",
                action="store_true",
                help="Deprecated (now the default): copy root node_modules/.cache/.turbo instead of linking",
            )
            sp.add_argument(
                "--copy-dotenv",
                action="store_true",
                help="Include .env* and credential files (.npmrc/.pypirc/*.pem/*.key/id_rsa etc.) in the working copy (excluded by default; use only on trusted repos)",
            )

    ep = sub.add_parser("explain", help="Explain a specific rule ID (MRC001..MRC007) or finding ID (F-001)")
    ep.add_argument("repo", nargs="?", default=".", help="Path to target repository")
    ep.add_argument("--rule", help="Rule ID such as MRC002")
    ep.add_argument("--finding", help="Finding ID such as F-001 from existing report.json")
    ep.add_argument("--out", help="Report directory where report.json resides (default: <repo>/.mrc/report)")
    return p


def _validate_audit_args(args: argparse.Namespace) -> None:
    """显式传参但为空/非法必须报错（退出 3），不能静默回退为全部/自动（M-5）。"""
    if not str(args.repo).strip():
        raise RuntimeError("仓库路径不能为空。")
    if getattr(args, "out", None) is not None and not str(args.out).strip():
        raise RuntimeError("--out 不能为空。")
    if getattr(args, "diff", None) is not None and not str(args.diff).strip():
        raise RuntimeError("--diff 不能为空。")
    if args.command in ("mutate", "verify"):
        if getattr(args, "target", None) is not None and len(args.target) == 0:
            raise RuntimeError("--target 已指定但没有给出任何文件；如需变异全部源码请省略 --target。")
        if getattr(args, "tests", None) is not None and len(args.tests) == 0:
            raise RuntimeError("--tests 已指定但没有给出任何文件；如需自动探测测试请省略 --tests。")
        if getattr(args, "cmd", None) is not None and not str(args.cmd).strip():
            raise RuntimeError("--cmd 不能为空；如需自动探测测试命令请省略 --cmd。")
        for name in getattr(args, "env", None) or []:
            if not _ENV_NAME_RE.fullmatch(str(name).strip()):
                raise RuntimeError(f"非法的环境变量名：{name!r}（--env 只接受变量名，如 --env MY_TOKEN）")
        max_mutants = getattr(args, "max_mutants", 20)
        if not 1 <= max_mutants <= MAX_MUTANTS_CAP:
            raise RuntimeError(f"--max-mutants 必须在 1..{MAX_MUTANTS_CAP} 之间，当前值为：{max_mutants}")
        timeout = float(getattr(args, "max_mutant_timeout", DEFAULT_MAX_MUTANT_TIMEOUT))
        if not math.isfinite(timeout) or not 0 < timeout <= MAX_MUTANT_TIMEOUT_CAP:
            raise RuntimeError(
                f"--max-mutant-timeout 必须为有限正数且 <= {MAX_MUTANT_TIMEOUT_CAP:.0f}，当前值为：{timeout}"
            )
        budget = float(getattr(args, "mutation_budget", 0.0))
        if not math.isfinite(budget) or not 0 <= budget <= MUTATION_BUDGET_CAP:
            raise RuntimeError(
                f"--mutation-budget 必须为有限非负数且 <= {MUTATION_BUDGET_CAP:.0f}（0=不限），当前值为：{budget}"
            )


def _cmd_audit(args: argparse.Namespace) -> int:
    _validate_audit_args(args)
    repo_root = Path(args.repo).resolve()
    if not repo_root.is_dir():
        raise RuntimeError(f"仓库路径不存在或不是目录：{repo_root}")

    out_dir = Path(args.out).resolve() if args.out else (repo_root / ".mrc" / "report")
    changed = git_changed_lines(repo_root, args.diff) if args.diff else None
    layout = discover_repo(repo_root)

    findings: list[Finding] = []
    blindspots: list[str] = []
    indexed_funcs = 0
    indexed_schemas = 0
    checked_mocks = 0
    resolved_mocks = 0
    checked_tests = 0
    unknown_counts: dict[str, int] = {
        "parse_failed_files": 0,
        "unknown_payloads": 0,
        "unresolved_targets": 0,
        "skipped_conftest_files": 0,
        "ts_unresolved_mocks": 0,
    }

    if args.command in ("scan", "verify"):
        py_idx = index_python_sources(repo_root, layout.py_sources)
        ts_idx = index_ts_sources(repo_root, layout.ts_sources)
        indexed_funcs = len({id(v) for v in py_idx.functions.values()}) + len(ts_idx.functions)
        indexed_schemas = len({id(v) for v in py_idx.schemas.values()}) + len({id(v) for v in ts_idx.schemas.values()})

        py_res = audit_python_tests(
            repo_root,
            layout.py_tests,
            py_idx,
            changed_lines=changed,
            conftest_files=layout.py_conftests,
        )
        ts_res = audit_ts_tests(
            repo_root,
            layout.ts_tests,
            ts_idx,
            changed_lines=changed,
            start_seq=len(py_res.findings) + 1,
        )
        checked_mocks = py_res.checked_mocks + ts_res.checked_mocks
        resolved_mocks = py_res.resolved_mocks + ts_res.resolved_mocks
        checked_tests = py_res.checked_tests + ts_res.checked_tests
        parse_failed = py_idx.parse_failed_files + py_res.parse_failed_files + ts_idx.parse_failed_files + ts_res.parse_failed_files
        unknown_counts["parse_failed_files"] = len(parse_failed)
        unknown_counts["unknown_payloads"] = py_res.unknown_payloads + ts_res.unknown_payloads
        unknown_counts["unresolved_targets"] = py_res.unresolved_targets
        unknown_counts["skipped_conftest_files"] = max(
            0,
            len(layout.py_conftests) - py_res.audited_conftest_files - py_res.diff_skipped_conftest_files,
        )
        unknown_counts["ts_unresolved_mocks"] = ts_res.ts_unresolved_mocks
        if layout.skipped_external_symlinks:
            unknown_counts["skipped_external_symlinks"] = len(layout.skipped_external_symlinks)
            blindspots.append(
                f"跳过 {len(layout.skipped_external_symlinks)} 个指向仓库外或悬空的符号链接："
                f"{_md_code_span(', '.join(layout.skipped_external_symlinks[:10]))}"
            )
        if layout.skipped_inrepo_dir_symlinks:
            unknown_counts["skipped_inrepo_dir_symlinks"] = len(layout.skipped_inrepo_dir_symlinks)
            blindspots.append(
                f"未进入 {len(layout.skipped_inrepo_dir_symlinks)} 个仓内目录符号链接（防循环/重复索引，"
                f"其真实路径若在仓内仍会被发现）：{_md_code_span(', '.join(layout.skipped_inrepo_dir_symlinks[:10]))}"
            )
        if layout.skipped_generic_dir_file_count:
            unknown_counts["skipped_generic_dir_files"] = layout.skipped_generic_dir_file_count
            capped_note = "（计数已达上限，实际可能更多）" if layout.skipped_generic_count_capped else ""
            blindspots.append(
                f"通用目录名（build/dist/env/coverage/.tmp）整棵跳过，其中 {layout.skipped_generic_dir_file_count} "
                f"个源码/测试文件不在审计覆盖内{capped_note}："
                f"{_md_code_span(', '.join(layout.skipped_generic_dir_samples[:10]))}"
            )
        if layout.unclassified_test_dir_files:
            unknown_counts["unclassified_test_dir_files"] = len(layout.unclassified_test_dir_files)
            blindspots.append(
                f"测试目录下 {len(layout.unclassified_test_dir_files)} 个文件既非测试命名也未检出测试定义，"
                f"未纳入审计：{_md_code_span(', '.join(layout.unclassified_test_dir_files[:10]))}"
            )
        if layout.oversized_files:
            unknown_counts["oversized_files"] = len(layout.oversized_files)
            blindspots.append(
                f"跳过 {len(layout.oversized_files)} 个超过扫描大小上限（2MB）的文件："
                f"{_md_code_span(', '.join(layout.oversized_files[:10]))}"
            )
        if py_idx.ambiguous_schemas or ts_idx.ambiguous_schemas:
            unknown_counts["ambiguous_schemas"] = len(py_idx.ambiguous_schemas) + len(ts_idx.ambiguous_schemas)
        if py_idx.unresolved_base_schemas:
            unknown_counts["unresolved_base_schemas"] = py_idx.unresolved_base_schemas
        if py_idx.star_import_files:
            unknown_counts["star_import_files"] = len(py_idx.star_import_files)
        if py_res.conftest_dynamic_mocks:
            unknown_counts["conftest_dynamic_mocks"] = py_res.conftest_dynamic_mocks
        if ts_res.undeclared_alias_mocks:
            unknown_counts["undeclared_alias_mocks"] = ts_res.undeclared_alias_mocks
        if ts_res.rejected_value_mocks:
            unknown_counts["rejected_value_mocks"] = ts_res.rejected_value_mocks
        for k, v in ts_idx.unsupported_constructs.items():
            if v > 0:
                unknown_counts[k] = v
        if parse_failed:
            blindspots.append(
                f"以下 {len(parse_failed)} 个文件因语法错误或不可读未能解析（不在审计覆盖内）：{_md_code_span(', '.join(parse_failed[:10]))}"
            )
        if py_res.audited_conftest_files > 0:
            blindspots.append(
                f"已将 {py_res.audited_conftest_files} 个 `conftest.py` 纳入 Mock 配置审计（含类内 fixture；仅检查 Mock 目标/契约/约束，跳过断言空壳规则）。"
            )
        if py_idx.ambiguous_schemas or ts_idx.ambiguous_schemas:
            amb = sorted(set(py_idx.ambiguous_schemas + ts_idx.ambiguous_schemas))
            blindspots.append(f"存在同名 Schema 冲突（短名解析已跳过，需全限定名引用）：{_md_code_span(', '.join(amb[:10]))}")
        findings.extend(py_res.findings)
        findings.extend(ts_res.findings)
        blindspots.extend(_detect_blindspots(layout))

    mutants = []
    mutation_meta: dict[str, object] = {}
    baseline_failed = False
    baseline_err_msg = ""
    if args.command in ("mutate", "verify"):
        # 数值/空参校验已在 _validate_audit_args 完成（扫描前报错）
        max_mutants = getattr(args, "max_mutants", 20)
        max_mutant_timeout = float(getattr(args, "max_mutant_timeout", DEFAULT_MAX_MUTANT_TIMEOUT))
        mutation_budget = float(getattr(args, "mutation_budget", 0.0))
        target_paths = [_resolve_rel_file(repo_root, t) for t in args.target] if getattr(args, "target", None) else None
        test_paths = [_resolve_rel_file(repo_root, t) for t in args.tests] if getattr(args, "tests", None) else None
        sandbox_dir = out_dir.parent / ".sandbox"
        share_deps = bool(getattr(args, "share_deps", False)) and not bool(getattr(args, "no_share", False))
        try:
            mutants, mut_findings, mutation_meta = run_micro_mutations(
                layout=layout,
                sandbox_root=sandbox_dir,
                target_files=target_paths,
                test_files=test_paths,
                changed_lines=changed,
                custom_cmd=getattr(args, "cmd", None),
                max_mutants=max_mutants,
                start_seq=len(findings) + 1,
                extra_env_names=getattr(args, "env", None),
                no_share=not share_deps,
                copy_dotenv=bool(getattr(args, "copy_dotenv", False)),
                max_mutant_timeout=max_mutant_timeout,
                mutation_budget=mutation_budget,
            )
            if not mutants:
                mutation_meta["zero_candidates"] = True
            else:
                k_cnt = sum(1 for m in mutants if m.status == "KILLED")
                s_cnt = sum(1 for m in mutants if m.status == "SURVIVED")
                if k_cnt == 0 and s_cnt == 0:
                    mutation_meta["inconclusive_mutation"] = True
            findings.extend(mut_findings)
        except BaselineFailureError as exc:
            baseline_failed = True
            baseline_err_msg = str(exc)
            mutation_meta = {
                **exc.meta,
                "working_copy_isolated": False,
                "baseline_failed": True,
                "baseline_exit_code": exc.exit_code,
                "baseline_error": baseline_err_msg,
                "baseline_output_tail": exc.output_tail,
            }

    # Renumber sequentially
    for idx_f, item in enumerate(findings, start=1):
        item.finding_id = f"F-{idx_f:03d}"

    report_meta = {
        "schema_version": "1.1",
        "tool_version": __version__,
        "command": args.command,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "diff_ref": args.diff if getattr(args, "diff", None) else None,
        "determinism_scope": "static_scan_only",
    }

    summary = AuditSummary(
        repo=repo_root.name or ".",
        scanned_source_files=len(layout.py_sources) + len(layout.ts_sources),
        scanned_test_files=len(layout.py_tests) + len(layout.ts_tests),
        indexed_functions=indexed_funcs,
        indexed_schemas=indexed_schemas,
        checked_mocks=checked_mocks,
        resolved_mocks=resolved_mocks,
        checked_tests=checked_tests,
        unknown_counts=unknown_counts,
        findings=findings,
        mutants=mutants,
        blindspots=blindspots,
        mutation_meta=mutation_meta,
        report_meta=report_meta,
    )
    md_path, json_path = write_reports(summary, out_dir)

    if args.json_stdout:
        print(json_path.read_text(encoding="utf-8"))
    else:
        _print_concise_summary(summary, md_path)

    if baseline_failed:
        print(f"[mrc ERROR] {baseline_err_msg}", file=sys.stderr)
        return 3

    return _compute_exit_code(
        findings,
        args.fail_on,
        zero_candidates=bool(mutation_meta.get("zero_candidates")),
        inconclusive_mutation=bool(mutation_meta.get("inconclusive_mutation")),
    )


def _resolve_rel_file(root: Path, raw_path: str) -> Path:
    p = Path(raw_path)
    resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
    try:
        resolved.relative_to(root.resolve())
    except ValueError as exc:
        raise RuntimeError(f"指定文件必须位于目标仓库目录内：{raw_path}") from exc
    if not resolved.is_file():
        raise RuntimeError(f"指定文件不存在：{raw_path}")
    return resolved


def _detect_blindspots(layout: RepoLayout) -> list[str]:
    notes: list[str] = []
    for tfile in layout.py_tests:
        try:
            txt = tfile.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = safe_rel_posix(layout.root, tfile)
        if "responses.add(" in txt or "httpx_mock" in txt or "respx" in txt:
            notes.append(f"{_md_code_span(rel)} 使用了第三方 HTTP 拦截器（responses/respx/httpx_mock），外部服务 URL 载荷需结合 OpenAPI 规范人工核对。")
    for tfile in layout.ts_tests:
        try:
            txt = tfile.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = safe_rel_posix(layout.root, tfile)
        if "msw" in txt or "setupServer(" in txt:
            notes.append(f"{_md_code_span(rel)} 使用了 MSW 网络层拦截，跨仓库后端接口契约请结合 OpenAPI Schema 核对。")
    return notes


def _print_concise_summary(summary: AuditSummary, md_path: Path) -> None:
    high = sum(1 for f in summary.findings if f.severity == "HIGH")
    med = sum(1 for f in summary.findings if f.severity == "MED")
    mut_part = ""
    if summary.mutants:
        counts = summary.mutation_counts
        executed = counts["KILLED"] + counts["SURVIVED"] + counts["TIMEOUT"] + counts["ERROR"]
        mut_part = (
            f" | Mutants Killed: {counts['KILLED']}/{executed} "
            f"({(summary.mutation_score or 0.0) * 100:.1f}%, "
            f"SURVIVED={counts['SURVIVED']}, TIMEOUT={counts['TIMEOUT']}, ERROR={counts['ERROR']})"
        )
    elif summary.mutation_meta.get("zero_candidates"):
        mut_part = " | Mutants: 0 (UNVERIFIED: zero candidates)"
    print(
        f"[mrc] Tests={summary.checked_tests} Mocks={summary.checked_mocks} "
        f"Findings={len(summary.findings)} (HIGH={high}, MED={med}){mut_part} -> {md_path.as_posix()}"
    )


def _compute_exit_code(
    findings: list[Finding],
    fail_on: str,
    zero_candidates: bool = False,
    inconclusive_mutation: bool = False,
) -> int:
    threshold = SEVERITY_RANK[fail_on]
    if any(SEVERITY_RANK.get(f.severity, 0) >= threshold for f in findings):
        return 2
    if any(SEVERITY_RANK.get(f.severity, 0) >= SEVERITY_RANK["MED"] for f in findings):
        return 1
    if zero_candidates or inconclusive_mutation:
        return 1
    return 0


def _cmd_explain(args: argparse.Namespace) -> int:
    if args.rule:
        rid = args.rule.upper()
        info = RULE_CATALOG.get(rid)
        if not info:
            raise RuntimeError(f"未知规则编号：{rid}（支持：{', '.join(sorted(RULE_CATALOG))}）")
        print(f"[{rid}] {info['name']} (默认级别: {info['severity']})")
        print(f"判定逻辑: {info['summary']}")
        print(f"修复规范: {info['remediation']}")
        return 0

    if args.finding:
        if not str(args.repo).strip():
            raise RuntimeError("仓库路径不能为空。")
        if getattr(args, "out", None) is not None and not str(args.out).strip():
            raise RuntimeError("--out 不能为空。")
        repo_root = Path(args.repo).resolve()
        out_dir = Path(args.out).resolve() if args.out else (repo_root / ".mrc" / "report")
        jpath = out_dir / "report.json"
        if not jpath.is_file():
            raise RuntimeError(f"未找到报告文件：{jpath}，请先运行 scan 或 verify。")
        try:
            data = json.loads(jpath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"报告文件读取或 JSON 解析失败（{jpath}）：{exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
            raise RuntimeError(f"报告文件格式无效（{jpath}）：缺少合法的顶层对象或 findings 列表。")
        fid = args.finding.upper()
        match = next(
            (
                f
                for f in data["findings"]
                if isinstance(f, dict) and isinstance(f.get("finding_id"), str) and f["finding_id"].upper() == fid
            ),
            None,
        )
        if not match:
            raise RuntimeError(f"报告中不存在问题编号：{fid}")
        rule_id = str(match.get("rule_id") or "")
        rule_info = RULE_CATALOG.get(rule_id, {})
        print(f"[{match.get('finding_id', fid)}] [{match.get('severity', 'UNKNOWN')}] {rule_id} - {match.get('title', '')}")
        print(f"测试位置: {match.get('file', '<unknown>')}:{match.get('line', 0)} (用例: {match.get('test_name', '<unknown>')})")
        if match.get("target_ref"):
            print(f"真实契约: {match['target_ref']}")
        print(f"详细证据: {match.get('detail', '')}")
        print(f"修复建议: {match.get('fix_hint') or rule_info.get('remediation', '')}")
        return 0

    raise RuntimeError("请指定 --rule <MRC001..MRC007> 或 --finding <F-001>。")
