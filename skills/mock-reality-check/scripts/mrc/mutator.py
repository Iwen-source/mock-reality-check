"""工作副本微变异执行器；部分资源可能共享，不提供安全隔离。"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .discover import IGNORE_DIRS, MAX_SCAN_FILE_BYTES, RepoLayout, safe_rel_posix
from .models import Finding, MutantOutcome, redact_secrets
from .ts_lexer import compute_ts_string_spans, in_ts_spans, strip_ts_comments

# Cross-platform minimal environment variable allowlist (matched case-insensitively).
DEFAULT_ENV_ALLOWLIST: frozenset[str] = frozenset({
    # Common POSIX / cross-platform
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
    "TZ", "TERM", "COLORTERM", "NO_COLOR", "FORCE_COLOR", "CI",
    # Python runtime
    "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV",
    "UV_CACHE_DIR", "PYTHONUTF8", "PYTHONIOENCODING",
    # Node / JS runtime
    "NODE_PATH", "NODE_OPTIONS", "NVM_DIR", "NPM_CONFIG_CACHE", "PNPM_HOME", "VOLTA_HOME",
    # Windows system essentials
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE",
    "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "COMMONPROGRAMFILES", "PROGRAMDATA",
    "OS", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "SYSTEMDRIVE",
    # macOS / Linux runtime
    "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "SHELL",
    "DYLD_LIBRARY_PATH", "LD_LIBRARY_PATH",
})

MAX_SINGLE_COPY_BYTES = 50 * 1024 * 1024  # 50 MB per-file copy cap
MAX_TOTAL_COPY_BYTES = 1024 * 1024 * 1024  # 1 GiB total working-copy budget; excess files skipped & listed
MAX_OUTPUT_TAIL_CHARS = 2048
# 子进程输出有界捕获：每流保留头+尾各 64K 字符供分类，报告只留末 2KB 脱敏尾部。
MAX_CAPTURE_HEAD_CHARS = 64 * 1024
MAX_CAPTURE_TAIL_CHARS = 64 * 1024
MAX_MUTANT_SOURCE_BYTES = 5 * 1024 * 1024  # 变异生成整读源文件上限（显式 --target 亦然）
DEFAULT_MAX_MUTANT_TIMEOUT = 120.0
SHARED_CACHE_DIRS: tuple[str, ...] = ("node_modules", ".cache", ".turbo")


_PYTEST_IMPORT_CHECK_PLUGIN = '''
import json
import sys
from pathlib import Path


def pytest_sessionfinish(session, exitstatus):
    errors = []
    checked = []
    original_files = {Path(p).resolve() for p in ORIGINAL_FILES}
    for name, module in list(sys.modules.items()):
        origin = getattr(module, "__file__", None)
        if not isinstance(origin, str):
            continue
        actual = Path(origin).resolve()
        expected = EXPECTED_MODULES.get(name)
        if expected:
            checked.append(name)
            if actual not in {Path(p).resolve() for p in expected}:
                errors.append(f"{name}: 目标模块未从工作副本的对应文件导入")
        elif actual in original_files:
            errors.append(f"{name}: 模块仍从原仓库导入")
    Path(RESULT_FILE).write_text(
        json.dumps({"errors": sorted(set(errors)), "checked_modules": sorted(checked)}, ensure_ascii=False),
        encoding="utf-8",
    )
    if errors:
        session.exitstatus = 3
'''


_INFRA_ERROR_RE = re.compile(
    r"(?:ERROR collecting|Interrupted: \d+ errors? during collection|"
    r"fixture ['\"][^'\"]+['\"] not found|"
    r"SyntaxError:|IndentationError:|ImportError:|ModuleNotFoundError:|"
    r"ERR_MODULE_NOT_FOUND|ERR_UNKNOWN_FILE_EXTENSION|"
    r"Cannot find module|Transform failed|Failed to load url|"
    r"MemoryError|ENOMEM|FATAL ERROR:.*heap limit|Killed\b|"
    r"\bTS\d{4}:)",
    re.IGNORECASE,
)

_ASSERTION_FAIL_RE = re.compile(
    r"(?:AssertionError|AssertionFailed|Assertion\b|\bFAIL\b|\bFAILED\b|not ok\b|✖|Expected\b|assert\s)",
    re.IGNORECASE,
)

def _sanitize_output_tail(text: str) -> str:
    """Best-effort redaction before persisting test output into reports (see models.redact_secrets)."""
    return redact_secrets(text)


def _tail_output(stdout: str, stderr: str, limit: int = MAX_OUTPUT_TAIL_CHARS) -> str:
    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part).strip()
    combined = _sanitize_output_tail(combined)
    if len(combined) <= limit:
        return combined
    prefix = "...[truncated]...\n"
    return prefix + combined[-(limit - len(prefix)) :]


def _is_pytest_command(cmd: list[str]) -> bool:
    """Return True only when the command actually invokes pytest (executable or `-m pytest`), not substring matches."""
    if not cmd:
        return False
    exe = Path(cmd[0]).name.lower()
    if exe in ("pytest", "pytest.exe", "py.test", "py.test.exe"):
        return True
    for i, part in enumerate(cmd[:-1]):
        if part == "-m" and cmd[i + 1].lower() in ("pytest", "py.test"):
            return True
    return False


def _split_custom_cmd(custom_cmd: str, *, is_windows: bool | None = None) -> list[str]:
    """Split a custom command string, handling Windows quotes & mid-token `--opt="val space"` properly."""
    win = (os.name == "nt") if is_windows is None else is_windows
    if not win:
        return shlex.split(custom_cmd, posix=True)
    args: list[str] = []
    cur: list[str] = []
    in_quote: str | None = None
    has_token = False
    i = 0
    n = len(custom_cmd)
    while i < n:
        ch = custom_cmd[i]
        if in_quote is not None:
            if in_quote == '"' and ch == "\\" and i + 1 < n and custom_cmd[i + 1] == '"':
                cur.append('"')
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
                i += 1
                continue
            cur.append(ch)
            i += 1
            continue
        if ch.isspace():
            if has_token:
                args.append("".join(cur))
                cur = []
                has_token = False
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            has_token = True
            i += 1
            continue
        cur.append(ch)
        has_token = True
        i += 1
    if in_quote is not None:
        raise ValueError(f"命令行参数存在未闭合引号：{custom_cmd!r}")
    if has_token:
        args.append("".join(cur))
    return args


def _classify_mutant_failure(returncode: int, output: str, cmd: list[str]) -> tuple[str, str]:
    """Heuristically separate test assertion failures (KILLED) from collection/compile/OOM/infra errors (ERROR)."""
    is_pytest = _is_pytest_command(cmd)
    if is_pytest and returncode in (2, 3, 4, 5):
        return "ERROR", f"[POSSIBLE] heuristic: pytest exit={returncode} indicates collection/usage/internal error"
    if _INFRA_ERROR_RE.search(output):
        return "ERROR", "[POSSIBLE] heuristic: output matches syntax/import/collection/fixture/OOM error pattern"
    if not is_pytest:
        if _ASSERTION_FAIL_RE.search(output):
            return "KILLED", "[POSSIBLE] heuristic: non-pytest runner exited non-zero with assertion/test failure output"
        return "ERROR", "[POSSIBLE] heuristic: non-pytest runner exited non-zero without assertion failure signature; verify output_tail"
    return "KILLED", ""


class BaselineFailureError(RuntimeError):
    """Raised when baseline test execution fails, times out, or no runner is detected."""

    def __init__(
        self,
        message: str,
        exit_code: int | None = None,
        output_tail: str = "",
        meta: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.output_tail = output_tail
        self.meta = meta or {}


class _BoundedCapture:
    """Retain only head+tail of a stream so a chatty test cannot OOM the auditor.

    Classification (M-1) needs both ends: assertion/infra signatures may sit at
    the very start while the runner summary sits at the end.
    """

    def __init__(self) -> None:
        self._head: list[bytes] = []
        self._head_len = 0
        self._tail = b""
        self.total = 0

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        if self._head_len < MAX_CAPTURE_HEAD_CHARS:
            take = chunk[: MAX_CAPTURE_HEAD_CHARS - self._head_len]
            self._head.append(take)
            self._head_len += len(take)
            chunk = chunk[len(take) :]
        if chunk:
            self._tail = (self._tail + chunk)[-MAX_CAPTURE_TAIL_CHARS:]

    def text(self) -> str:
        head = b"".join(self._head)
        kept = len(head) + len(self._tail)
        if self.total <= kept:
            raw = head + self._tail
        else:
            marker = f"\n...[output truncated: {self.total - kept} bytes omitted]...\n".encode()
            raw = head + marker + self._tail
        return raw.decode("utf-8", errors="replace")


def _run_with_group_timeout(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
) -> tuple[int, str, str]:
    """Run subprocess in its own process group, bounded output capture, kill group/tree on timeout."""
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    captures = {"stdout": _BoundedCapture(), "stderr": _BoundedCapture()}

    def _pump(stream: Any, capture: _BoundedCapture) -> None:
        try:
            while True:
                chunk = stream.read1(65536)
                if not chunk:
                    break
                capture.feed(chunk)
        except (OSError, ValueError):
            pass

    threads = [
        threading.Thread(target=_pump, args=(proc.stdout, captures["stdout"]), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, captures["stderr"]), daemon=True),
    ]
    for t in threads:
        t.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
            )
            try:
                proc.kill()
            except OSError:
                pass
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        for t in threads:
            t.join(timeout=2)
        raise subprocess.TimeoutExpired(
            cmd=cmd,
            timeout=timeout,
            output=captures["stdout"].text(),
            stderr=captures["stderr"].text(),
        ) from exc
    for t in threads:
        t.join(timeout=5)
    return proc.returncode, captures["stdout"].text(), captures["stderr"].text()


def _select_round_robin(per_file_cands: list[list[CandidateMutant]], max_mutants: int) -> list[CandidateMutant]:
    """Deterministically sample up to max_mutants by round-robin across source files."""
    selected: list[CandidateMutant] = []
    idx = 0
    while len(selected) < max_mutants:
        progressed = False
        for bucket in per_file_cands:
            if idx < len(bucket):
                selected.append(bucket[idx])
                progressed = True
                if len(selected) >= max_mutants:
                    break
        if not progressed:
            break
        idx += 1
    return selected


def _decode_source_bytes(raw: bytes) -> tuple[str, str]:
    """Decode source bytes while remembering encoding for lossless mutation rewrite."""
    for enc in ("utf-8", "utf-8-sig", "gbk", "latin-1"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8"

@dataclass(frozen=True)
class CandidateMutant:
    operator: str
    rel_file: str
    line: int  # 1-based
    original_line: str
    mutated_line: str


def run_micro_mutations(
    layout: RepoLayout,
    sandbox_root: Path,
    target_files: list[Path] | None = None,
    test_files: list[Path] | None = None,
    changed_lines: dict[str, set[int]] | None = None,
    custom_cmd: str | None = None,
    max_mutants: int = 20,
    start_seq: int = 1,
    extra_env_names: list[str] | None = None,
    no_share: bool = True,
    copy_dotenv: bool = False,
    max_mutant_timeout: float = DEFAULT_MAX_MUTANT_TIMEOUT,
    mutation_budget: float = 0.0,
) -> tuple[list[MutantOutcome], list[Finding], dict[str, Any]]:
    """在工作副本改写目标源文件并运行测试；工作副本非安全隔离环境，仅对可信项目运行。"""
    root = layout.root
    sources = target_files if target_files else (layout.py_sources + layout.ts_sources)
    if changed_lines is not None and not target_files:
        sources = [p for p in sources if safe_rel_posix(root, p) in changed_lines]

    # When target_files is omitted on a mixed Py+TS repo, align auto-discovered sources with the detected runner
    # instead of raising an explicit-mixed-target error.
    skipped_other_lang: list[str] = []
    if target_files is None and not custom_cmd:
        has_py_src = any(p.suffix == ".py" for p in sources)
        has_ts_src = any(p.suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs") for p in sources)
        if has_py_src and has_ts_src:
            auto_cmd = _resolve_test_command(layout, test_files, None, target_files=None)
            if auto_cmd and _is_pytest_command(auto_cmd):
                skipped_other_lang = [safe_rel_posix(root, p) for p in sources if p.suffix != ".py"]
                sources = [p for p in sources if p.suffix == ".py"]
            elif auto_cmd:
                skipped_other_lang = [safe_rel_posix(root, p) for p in sources if p.suffix == ".py"]
                sources = [p for p in sources if p.suffix != ".py"]

    sorted_sources = sorted(sources, key=lambda p: safe_rel_posix(root, p))
    per_file_cands: list[list[CandidateMutant]] = []
    total_candidates = 0
    oversized_targets: list[str] = []
    for src_path in sorted_sources:
        rel = safe_rel_posix(root, src_path)
        try:
            if src_path.stat().st_size > MAX_MUTANT_SOURCE_BYTES:
                oversized_targets.append(rel)
                continue
        except OSError:
            continue
        line_filter = changed_lines.get(rel) if changed_lines is not None else None
        file_cands: list[CandidateMutant] = []
        if src_path.suffix == ".py":
            file_cands = _generate_py_mutants(src_path, rel, line_filter)
        elif src_path.suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs") and not src_path.name.endswith(".d.ts"):
            file_cands = _generate_ts_mutants(src_path, rel, line_filter)
        if file_cands:
            per_file_cands.append(file_cands)
            total_candidates += len(file_cands)

    candidates = _select_round_robin(per_file_cands, max_mutants)
    covered_files = sorted({c.rel_file for c in candidates})
    meta: dict[str, Any] = {
        "working_copy_isolated": False,
        "no_share": no_share,
        "share_deps": not no_share,
        "copy_dotenv": copy_dotenv,
        "passed_env_names": [],
        "shared_dirs": [],
        "skipped_paths": [],
        "dotenv_skipped": [],
        "skipped_other_lang_sources": skipped_other_lang,
        "oversized_target_files": oversized_targets,
        "credential_skipped": [],
        "sampling_strategy": "deterministic_round_robin_by_file",
        "total_candidates": total_candidates,
        "selected_mutants": len(candidates),
        "covered_source_files": len(covered_files),
        "total_source_files": len(sorted_sources),
        "max_mutant_timeout_sec": max_mutant_timeout,
        "mutation_budget_sec": mutation_budget,
    }
    if not candidates:
        return [], [], meta

    try:
        cmd = _resolve_test_command(layout, test_files, custom_cmd, target_files=target_files)
    except RuntimeError as exc:
        raise BaselineFailureError(str(exc), exit_code=None, output_tail="", meta=meta) from exc
    if not cmd:
        raise BaselineFailureError(
            "未检测到可执行的测试运行器（pytest / vitest / jest），请通过 --cmd 指定测试命令。",
            exit_code=None,
            output_tail="",
            meta=meta,
        )

    # 在调用方指定的目录下创建独立运行文件夹。
    run_sandbox = sandbox_root / f"run_{os.getpid()}_{int(time.time() * 1000)}"
    sandbox_work = run_sandbox / "repo"
    sandbox_tmp = run_sandbox / "tmp"
    sandbox_tmp.mkdir(parents=True, exist_ok=True)
    created_junctions: list[Path] = []

    outcomes: list[MutantOutcome] = []
    findings: list[Finding] = []
    seq = start_seq

    try:
        created_junctions, copy_meta = _copy_repo_to_sandbox(
            root,
            sandbox_work,
            no_share=no_share,
            copy_dotenv=copy_dotenv,
            sandbox_root=sandbox_root,
        )
        meta.update(copy_meta)
        env, passed_env_names = _build_sandbox_env(sandbox_tmp, extra_env_names=extra_env_names)
        meta["passed_env_names"] = passed_env_names
        import_check = None
        if any(c.rel_file.endswith(".py") for c in candidates):
            import_check = _prepare_python_imports(layout, sandbox_work, sandbox_tmp, candidates, cmd, env)
            meta["python_import_check"] = "pytest" if import_check else "unsupported_runner"

        # 1. Baseline check on unmutated code
        t0 = time.perf_counter()
        baseline_timeout = min(max_mutant_timeout, 60.0) if max_mutant_timeout > 0 else 60.0
        try:
            base_rc, base_out, base_err = _run_with_group_timeout(cmd, sandbox_work, env, timeout=baseline_timeout)
        except subprocess.TimeoutExpired as exc:
            out_tail = _tail_output(exc.output or "", exc.stderr or "")
            raise BaselineFailureError(
                f"基线测试超时（>{baseline_timeout:.1f}s），无法执行变异审计。",
                exit_code=None,
                output_tail=out_tail,
                meta=meta,
            ) from exc
        base_sec = time.perf_counter() - t0
        if import_check and (base_rc == 0 or import_check.is_file()):
            check = _read_import_check(import_check)
            meta["import_checked_modules"] = check.get("checked_modules", [])
            meta["import_path_errors"] = check["errors"]
            if check["errors"]:
                raise BaselineFailureError(
                    "基线测试导入来源检查失败，无法执行变异审计：" + "; ".join(check["errors"]),
                    exit_code=base_rc,
                    output_tail=_tail_output(base_out, base_err),
                    meta=meta,
                )
        if base_rc != 0:
            out_tail = _tail_output(base_out, base_err)
            raise BaselineFailureError(
                f"基线测试在未注入变异前已失败（exit={base_rc}），无法执行变异审计"
                f"（提示：默认仅透传必需环境变量且不复制 .env*，若测试依赖特定环境变量请使用 --env NAME 放行，或使用 --copy-dotenv）：\n{out_tail}",
                exit_code=base_rc,
                output_tail=out_tail,
                meta=meta,
            )

        per_timeout = min(max_mutant_timeout, max(5.0, base_sec * 4.0))
        meta["effective_per_mutant_timeout_sec"] = round(per_timeout, 2)
        budget_start = time.perf_counter()

        # 2. Execute each mutant in working copy
        for idx_m, cand in enumerate(candidates, start=1):
            mid = f"M-{idx_m:03d}"
            if mutation_budget > 0 and (time.perf_counter() - budget_start) >= mutation_budget:
                outcomes.append(
                    MutantOutcome(
                        mutant_id=mid,
                        operator=cand.operator,
                        file=cand.rel_file,
                        line=cand.line,
                        original_line=cand.original_line.strip(),
                        mutated_line=cand.mutated_line.strip(),
                        status="SKIPPED",
                        duration_ms=0,
                        exit_code=None,
                        output_tail="",
                        classification_note=f"skipped: mutation budget ({mutation_budget:.1f}s) exhausted",
                    )
                )
                continue

            sfile = sandbox_work / cand.rel_file
            try:
                orig_bytes = sfile.read_bytes()
            except OSError:
                orig_bytes = b""
            orig_text, orig_enc = _decode_source_bytes(orig_bytes)
            lines = orig_text.splitlines(keepends=True)
            if not orig_bytes or cand.line > len(lines):
                # 目标在副本中缺失（复制预算跳过/基线测试删除或改短）：记 ERROR，不崩溃丢报告
                outcomes.append(
                    MutantOutcome(
                        mutant_id=mid,
                        operator=cand.operator,
                        file=cand.rel_file,
                        line=cand.line,
                        original_line=cand.original_line.strip(),
                        mutated_line=cand.mutated_line.strip(),
                        status="ERROR",
                        duration_ms=0,
                        exit_code=None,
                        output_tail="",
                        classification_note="target file missing or truncated in working copy; mutant not executed",
                    )
                )
                continue
            line_ending = "\r\n" if lines[cand.line - 1].endswith("\r\n") else ("\n" if lines[cand.line - 1].endswith("\n") else "")
            lines[cand.line - 1] = cand.mutated_line + line_ending
            if sfile.exists():
                sfile.unlink()
            sfile.write_bytes("".join(lines).encode(orig_enc, errors="replace"))

            # Remove stale bytecode cache for mutated file so Python re-compiles immediately
            _purge_pyc_for(sfile)

            # Keep per-mutant timeout stable (do not artificially shrink to cause budget-dependent TIMEOUT drift)
            eff_timeout = per_timeout

            mt0 = time.perf_counter()
            exit_code: int | None = None
            output_tail = ""
            classification_note = ""
            try:
                if import_check:
                    import_check.unlink(missing_ok=True)
                mrc, mout, merr = _run_with_group_timeout(cmd, sandbox_work, env, timeout=eff_timeout)
                dur_ms = int((time.perf_counter() - mt0) * 1000)
                exit_code = mrc
                output_tail = _tail_output(mout, merr)
                if mrc == 0:
                    status = "SURVIVED"
                else:
                    # 分类看有界捕获的头+尾全文，2KB 尾部仅用于报告留存（长输出不误分类）
                    status, classification_note = _classify_mutant_failure(mrc, f"{mout}\n{merr}", cmd)
                if import_check:
                    check = _read_import_check(import_check)
                    if check["errors"]:
                        status = "ERROR"
                        classification_note = "导入来源检查失败：" + "; ".join(check["errors"])
            except subprocess.TimeoutExpired as exc:
                dur_ms = int((time.perf_counter() - mt0) * 1000)
                status = "TIMEOUT"
                out_s = exc.output.decode("utf-8", errors="replace") if isinstance(exc.output, bytes) else (exc.output or "")
                err_s = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                output_tail = _tail_output(out_s, err_s)
                classification_note = f"timed out after {eff_timeout:.1f}s (not counted as KILLED)"
            finally:
                # Byte-exact restore so non-UTF-8 files are never corrupted.
                # 若测试把目标换成了符号链接，先摘链再写，避免还原写穿到链接目标。
                if sfile.is_symlink():
                    sfile.unlink()
                sfile.write_bytes(orig_bytes)
                _purge_pyc_for(sfile)

            outcome = MutantOutcome(
                mutant_id=mid,
                operator=cand.operator,
                file=cand.rel_file,
                line=cand.line,
                original_line=cand.original_line.strip(),
                mutated_line=cand.mutated_line.strip(),
                status=status,
                duration_ms=dur_ms,
                exit_code=exit_code,
                output_tail=output_tail,
                classification_note=classification_note,
            )
            outcomes.append(outcome)

            if status == "SURVIVED":
                findings.append(
                    Finding(
                        finding_id=f"F-{seq:03d}",
                        rule_id="MRC007",
                        severity="HIGH",
                        certainty="DEFINITE",
                        file=cand.rel_file,
                        line=cand.line,
                        test_name="<test-suite>",
                        title=f"存活变异体 `{mid}` ({cand.operator})：破坏业务代码后测试依然全绿",
                        detail=(
                            f"将 `{cand.rel_file}:{cand.line}` 从 `{cand.original_line.strip()}` "
                            f"篡改为 `{cand.mutated_line.strip()}` 后，现有测试套件全部通过，未能捕获该逻辑破坏。"
                        ),
                        target_ref=f"{cand.rel_file}:{cand.line}",
                        fix_hint="针对该分支/返回值补充边界条件或精确结果断言，确保篡改后测试立即失败。",
                    )
                )
                seq += 1
    finally:
        _safe_cleanup_sandbox(run_sandbox, created_junctions)
        # Remove parent `.sandbox` if empty
        if sandbox_root.is_dir() and not any(sandbox_root.iterdir()):
            try:
                sandbox_root.rmdir()
            except OSError:
                pass

    return outcomes, findings, meta


def _safe_cleanup_sandbox(run_sandbox: Path, junctions: list[Path]) -> None:
    """先摘除已记录的目录链接，再清理工作副本；这不构成不可信测试隔离。"""
    for jpath in junctions:
        try:
            if os.name != "nt" and jpath.is_symlink():
                jpath.unlink()
            elif jpath.exists() or jpath.is_symlink():
                os.rmdir(jpath)
        except OSError:
            try:
                jpath.unlink(missing_ok=True)
            except OSError:
                pass

    def _on_rm_error(func, fpath, _exc_info):
        try:
            os.chmod(fpath, stat.S_IWRITE)
            func(fpath)
        except OSError:
            pass

    if run_sandbox.exists():
        shutil.rmtree(run_sandbox, onerror=_on_rm_error)


def _is_dotenv_file(name: str) -> bool:
    return name == ".env" or name.startswith(".env.")


_CREDENTIAL_FILE_NAMES = frozenset({
    ".npmrc", ".pypirc", ".netrc", ".git-credentials", ".dockercfg",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
})
_CREDENTIAL_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore")


def _is_credential_file(name: str, rel: str) -> bool:
    """Credential-bearing files excluded from the working copy by default (same opt-in as .env*)."""
    lowered = name.lower()
    if lowered in _CREDENTIAL_FILE_NAMES or lowered.endswith(_CREDENTIAL_SUFFIXES):
        return True
    return rel.replace("\\", "/") == ".docker/config.json"


def _copy_repo_to_sandbox(
    src_root: Path,
    dst_root: Path,
    no_share: bool = False,
    copy_dotenv: bool = False,
    sandbox_root: Path | None = None,
) -> tuple[list[Path], dict[str, Any]]:
    src_resolved = src_root.resolve()
    sandbox_resolved = sandbox_root.resolve() if sandbox_root else None
    junctions: list[Path] = []
    shared_dirs: list[str] = []
    skipped_paths: list[str] = []
    dotenv_skipped: list[str] = []
    credential_skipped: list[str] = []
    copied_bytes = 0
    budget_exceeded_files = 0

    def _logical_rel(p: Path) -> str:
        try:
            return p.relative_to(src_root).as_posix()
        except ValueError:
            try:
                return p.relative_to(src_resolved).as_posix()
            except ValueError:
                return p.name

    def _copy_function(src: str, dst: str) -> None:
        # Never hardlink files: always copy so in-place writes in tests cannot mutate original repo.
        nonlocal copied_bytes, budget_exceeded_files
        try:
            size = os.path.getsize(src)
        except OSError:
            size = 0
        if size > MAX_SINGLE_COPY_BYTES:
            skipped_paths.append(f"{_logical_rel(Path(src))} (>50MB)")
            return
        if copied_bytes + size > MAX_TOTAL_COPY_BYTES:
            budget_exceeded_files += 1
            if budget_exceeded_files <= 10:
                skipped_paths.append(f"{_logical_rel(Path(src))} (copy budget exceeded)")
            return
        copied_bytes += size
        shutil.copy2(src, dst)

    def _ignore(cur_dir: str, names: list[str]) -> set[str]:
        cur_logical = Path(cur_dir)
        try:
            cur_resolved = cur_logical.resolve()
        except (OSError, RuntimeError):
            cur_resolved = cur_logical
        ignored: set[str] = set()
        for n in names:
            entry = cur_logical / n
            rel = _logical_rel(entry)
            if n.startswith(".mrc"):
                ignored.add(n)
                continue
            if entry.is_symlink():
                try:
                    target_res = entry.resolve(strict=True)
                except (OSError, RuntimeError):
                    skipped_paths.append(f"{rel} (dangling/cyclic symlink skipped)")
                    ignored.add(n)
                    continue
                if not target_res.is_relative_to(src_resolved):
                    skipped_paths.append(f"{rel} (external symlink skipped)")
                    ignored.add(n)
                    continue
                if target_res.is_dir() and cur_resolved.is_relative_to(target_res):
                    skipped_paths.append(f"{rel} (cyclic symlink skipped)")
                    ignored.add(n)
                    continue
                if not copy_dotenv and (
                    _is_dotenv_file(target_res.name)
                    or _is_credential_file(target_res.name, target_res.name)
                ):
                    credential_skipped.append(rel)
                    ignored.add(n)
                    continue
            if n == ".sandbox":
                try:
                    target_p = entry.resolve()
                except (OSError, RuntimeError):
                    target_p = entry
                if sandbox_resolved is None or target_p != sandbox_resolved:
                    skipped_paths.append(f"{rel} (.sandbox dir skipped)")
                ignored.add(n)
                continue
            if sandbox_resolved is not None:
                try:
                    if entry.resolve() == sandbox_resolved:
                        ignored.add(n)
                        continue
                except (OSError, RuntimeError):
                    pass
            if n in IGNORE_DIRS:
                # When no_share=True (default), copy root node_modules instead of linking it.
                if no_share and cur_resolved == src_resolved and n == "node_modules":
                    continue
                if n == "node_modules" and cur_resolved != src_resolved:
                    skipped_paths.append(f"{rel} (nested node_modules skipped)")
                ignored.add(n)
                continue
            if not copy_dotenv and _is_dotenv_file(n):
                # 文件与同名目录都排除（.env 目录整棵不复制）
                dotenv_skipped.append(rel)
                ignored.add(n)
                continue
            if not copy_dotenv and _is_credential_file(n, rel):
                credential_skipped.append(rel)
                ignored.add(n)
                continue
            if not no_share and cur_resolved == src_resolved and n in SHARED_CACHE_DIRS:
                ignored.add(n)
        return ignored

    # symlinks=False：仓内链接一律解引用复制内容。保留绝对链接会让副本写入
    # 穿透回原仓库（H-2）；仓外/悬空/循环链接已在 _ignore 中跳过。
    shutil.copytree(
        src_root,
        dst_root,
        symlinks=False,
        ignore=_ignore,
        copy_function=_copy_function,
    )
    if budget_exceeded_files > 10:
        skipped_paths.append(f"... and {budget_exceeded_files - 10} more files (copy budget exceeded)")

    if not no_share:
        for link_dir_name in SHARED_CACHE_DIRS:
            d_src = src_root / link_dir_name
            d_dst = dst_root / link_dir_name
            if d_src.is_dir() and not d_dst.exists():
                if os.name == "nt":
                    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(d_dst), str(d_src)], capture_output=True)
                    if proc.returncode == 0:
                        junctions.append(d_dst)
                        shared_dirs.append(link_dir_name)
                else:
                    os.symlink(d_src, d_dst, target_is_directory=True)
                    junctions.append(d_dst)
                    shared_dirs.append(link_dir_name)

    copy_meta = {
        "shared_dirs": sorted(shared_dirs),
        "skipped_paths": sorted(skipped_paths),
        "dotenv_skipped": sorted(dotenv_skipped),
        "credential_skipped": sorted(credential_skipped),
        "copy_total_bytes": copied_bytes,
        "copy_budget_bytes": MAX_TOTAL_COPY_BYTES,
    }
    return junctions, copy_meta


def _build_sandbox_env(
    sandbox_tmp: Path,
    extra_env_names: list[str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    allow_upper = set(DEFAULT_ENV_ALLOWLIST)
    for name in extra_env_names or []:
        cleaned = name.strip()
        # 非法名（如 FOO=bar、含空格）必须报错，不能静默忽略导致变量未透传还以为已放行。
        # 允许括号以兼容 Windows 的 PROGRAMFILES(X86) 类名称。
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_()]*", cleaned):
            raise ValueError(f"非法的环境变量名：{name!r}（--env 只接受变量名，如 --env MY_TOKEN）")
        allow_upper.add(cleaned.upper())

    env: dict[str, str] = {}
    for k, v in os.environ.items():
        if k.upper() in allow_upper:
            env[k] = v

    tmp_str = str(sandbox_tmp.resolve())
    env["TMP"] = tmp_str
    env["TEMP"] = tmp_str
    env["TMPDIR"] = tmp_str
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # Use POSIX forward slashes because pytest parses PYTEST_ADDOPTS with posix shlex.split
    cache_dir = (sandbox_tmp / "pytest_cache").resolve().as_posix()
    existing_opts = env.get("PYTEST_ADDOPTS", "")
    env["PYTEST_ADDOPTS"] = f'{existing_opts} -o "cache_dir={cache_dir}"'.strip()
    passed_names = sorted(env.keys(), key=str.upper)
    return env, passed_names


def _purge_pyc_for(py_file: Path) -> None:
    cache_dir = py_file.parent / "__pycache__"
    if cache_dir.is_dir():
        shutil.rmtree(cache_dir, ignore_errors=True)


def _prepare_python_imports(
    layout: RepoLayout,
    work: Path,
    tmp: Path,
    candidates: list[CandidateMutant],
    cmd: list[str],
    env: dict[str, str],
) -> Path | None:
    """优先导入副本源码，并为 pytest 安装运行时导入来源检查。"""
    root, work = layout.root.resolve(), work.resolve()
    source_roots = {Path("src"), Path("lib")}
    for source in layout.py_sources:
        parts = tuple(safe_rel_posix(root, source).split("/")[:-1])
        for index, part in enumerate(parts):
            if part in ("src", "lib"):
                source_roots.add(Path(*parts[:index + 1]))
    import_roots = [work / p for p in sorted(source_roots) if (work / p).is_dir()] + [work]

    path_key = next((key for key in env if key.upper() == "PYTHONPATH"), "PYTHONPATH")
    inherited = env.pop(path_key, "")
    paths = [str(p) for p in import_roots]
    for entry in inherited.split(os.pathsep) if inherited else []:
        original = (root / entry).resolve()
        remapped = work / original.relative_to(root) if original.is_relative_to(root) else original
        paths.append(str(remapped))
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(paths))
    if not _is_pytest_command(cmd):
        return None

    expected: dict[str, list[str]] = {}
    for rel_file in sorted({c.rel_file for c in candidates if c.rel_file.endswith(".py")}):
        target = work / rel_file
        for import_root in import_roots:
            if not target.is_relative_to(import_root):
                continue
            parts = list(target.relative_to(import_root).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts.pop()
            if parts and all(p.isidentifier() for p in parts):
                expected.setdefault(".".join(parts), []).append(str(target))

    result_file = tmp / "import_paths.json"
    plugin = tmp / "_mrc_import_check.py"
    original_files = [str(p.resolve()) for p in layout.py_sources + layout.py_tests + layout.py_conftests]
    plugin.write_text(
        f"ORIGINAL_FILES = {original_files!r}\nRESULT_FILE = {str(result_file)!r}\nEXPECTED_MODULES = {expected!r}\n"
        + _PYTEST_IMPORT_CHECK_PLUGIN,
        encoding="utf-8",
    )
    env["PYTHONPATH"] = str(tmp.resolve()) + os.pathsep + env["PYTHONPATH"]
    plugins = env.get("PYTEST_PLUGINS", "")
    env["PYTEST_PLUGINS"] = ",".join(filter(None, [plugins, "_mrc_import_check"]))
    return result_file


def _read_import_check(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"errors": ["未取得 pytest 导入来源检查结果"]}


def _detect_js_runner(root: Path) -> str | None:
    """Detect vitest or jest from package.json dependencies or scripts (structured JSON parse)."""
    pkg_json = root / "package.json"
    if not pkg_json.is_file():
        return None
    try:
        if pkg_json.stat().st_size > MAX_SCAN_FILE_BYTES:
            return None
        data = json.loads(pkg_json.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    deps: set[str] = set()
    for section in ("devDependencies", "dependencies", "peerDependencies"):
        sec = data.get(section)
        if isinstance(sec, dict):
            deps.update(sec.keys())
    scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
    test_script = str(scripts.get("test", ""))
    if "vitest" in deps or re.search(r"\bvitest\b", test_script):
        return "vitest"
    if "jest" in deps or re.search(r"\bjest\b", test_script):
        return "jest"
    return None


def _resolve_test_command(
    layout: RepoLayout,
    test_files: list[Path] | None,
    custom_cmd: str | None,
    target_files: list[Path] | None = None,
) -> list[str] | None:
    if custom_cmd:
        return _split_custom_cmd(custom_cmd)

    rel_tests = [safe_rel_posix(layout.root, p) for p in test_files] if test_files else []
    ts_exts = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}

    # Detect mixed-language explicit targets/tests without --cmd, with an accurate message (L-3)
    def _langs(files: list[Path] | None) -> set[str]:
        langs: set[str] = set()
        for p in files or []:
            if p.suffix == ".py":
                langs.add("Python")
            elif p.suffix in ts_exts:
                langs.add("TS/JS")
        return langs

    target_langs, test_langs = _langs(target_files), _langs(test_files)
    if len(target_langs) > 1:
        raise RuntimeError("混合语言 --target（同时含 Python 与 TS/JS）无法自动探测单一测试命令，请拆分执行或通过 --cmd 指定。")
    if len(test_langs) > 1:
        raise RuntimeError("混合语言 --tests（同时含 Python 与 TS/JS）无法自动探测单一测试命令，请拆分执行或通过 --cmd 指定。")
    if target_langs and test_langs and target_langs != test_langs:
        raise RuntimeError(
            f"--target（{'/'.join(sorted(target_langs))}）与 --tests（{'/'.join(sorted(test_langs))}）"
            "语言不一致，无法自动探测单一测试命令，请对齐语言或通过 --cmd 指定。"
        )

    prefer_ts = False
    if test_files and all(p.suffix in ts_exts for p in test_files):
        prefer_ts = True
    elif not test_files and target_files and all(p.suffix in ts_exts for p in target_files):
        prefer_ts = True

    def _ts_cmd() -> list[str] | None:
        runner = _detect_js_runner(layout.root)
        if not runner:
            return None
        npx = "npx.cmd" if os.name == "nt" else "npx"
        if runner == "vitest":
            return [npx, "--no-install", "vitest", "run", *rel_tests]
        return [npx, "--no-install", "jest", "--runInBand", *rel_tests]

    def _py_cmd() -> list[str] | None:
        if layout.py_tests or (test_files and any(p.suffix == ".py" for p in test_files)):
            return [sys.executable, "-m", "pytest", "-q", "--tb=line", *rel_tests]
        return None

    if prefer_ts:
        # Never silently fall back to pytest when target/tests are TS/JS!
        return _ts_cmd()
    return _py_cmd() or _ts_cmd()


_OP_PRIORITY: dict[str, int] = {
    "COND_FLIP": 1,
    "LOGIC_OP_FLIP": 2,
    "ARITH_OP_FLIP": 3,
    "BOOL_CONST_FLIP": 4,
    "GUARD_NEGATE": 5,
    "RETURN_SABOTAGE": 6,
}


def _is_non_numeric_operand(expr: ast.expr) -> bool:
    if isinstance(expr, (ast.JoinedStr, ast.List, ast.Tuple)):
        return True
    if isinstance(expr, ast.Constant) and isinstance(expr.value, (str, bytes)):
        return True
    return False


def _is_zero_constant(expr: ast.expr) -> bool:
    return (
        isinstance(expr, ast.Constant)
        and isinstance(expr.value, (int, float))
        and not isinstance(expr.value, bool)
        and expr.value == 0
    )


def _should_mutate_binop(node: ast.BinOp) -> bool:
    if isinstance(node.op, ast.Add):
        return not (_is_non_numeric_operand(node.left) or _is_non_numeric_operand(node.right))
    if isinstance(node.op, ast.Mult):
        if _is_non_numeric_operand(node.left) or _is_non_numeric_operand(node.right):
            return False
        return not (_is_zero_constant(node.left) or _is_zero_constant(node.right))
    if isinstance(node.op, ast.Mod):
        # Skip old-style `"%s" % val` string formatting
        if isinstance(node.left, ast.JoinedStr):
            return False
        if isinstance(node.left, ast.Constant) and isinstance(node.left.value, (str, bytes)):
            return False
        return True
    if isinstance(node.op, ast.Div):
        # Skip `path / "sub"` pathlib joins
        if isinstance(node.right, ast.JoinedStr):
            return False
        if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str):
            return False
        return True
    return isinstance(node.op, (ast.Sub, ast.FloorDiv))


def _generate_py_mutants(src_path: Path, rel_file: str, line_filter: set[int] | None) -> list[CandidateMutant]:
    try:
        raw, _ = _decode_source_bytes(src_path.read_bytes())
        tree = ast.parse(raw, filename=str(src_path))
    except (SyntaxError, ValueError, RecursionError, OSError):
        return []

    lines = raw.splitlines()
    # 保留 AST 节点位置，避免同一行的字符串或其他表达式被误改。
    line_ops: dict[int, list[tuple[ast.AST, str]]] = {}
    skip_lines: set[int] = set()

    for node in ast.walk(tree):
        # Skip `if __name__ == "__main__":`
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            if isinstance(node.test.left, ast.Name) and node.test.left.id == "__name__":
                for sub in ast.walk(node):
                    if hasattr(sub, "lineno"):
                        skip_lines.add(sub.lineno)

    for node in ast.walk(tree):
        # For `ast.If`, check only `node.test` single-line span (entire `if` block spans multiple lines).
        if isinstance(node, ast.If):
            t_start = getattr(node.test, "lineno", None)
            t_end = getattr(node.test, "end_lineno", t_start)
            if t_start and t_start == t_end and t_start not in skip_lines:
                if line_filter is None or t_start in line_filter:
                    line_ops.setdefault(t_start, []).append((node, "GUARD_NEGATE"))
            continue

        lineno = getattr(node, "lineno", None)
        end_lineno = getattr(node, "end_lineno", lineno)
        if not lineno or lineno != end_lineno or lineno in skip_lines:
            continue
        if line_filter is not None and lineno not in line_filter:
            continue

        if isinstance(node, ast.Compare):
            line_ops.setdefault(lineno, []).append((node, "COND_FLIP"))
        elif isinstance(node, ast.BoolOp):
            line_ops.setdefault(lineno, []).append((node, "LOGIC_OP_FLIP"))
        elif isinstance(node, ast.BinOp) and _should_mutate_binop(node):
            line_ops.setdefault(lineno, []).append((node, "ARITH_OP_FLIP"))
        elif isinstance(node, ast.Return) and node.value is not None:
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, bool):
                line_ops.setdefault(lineno, []).append((node, "BOOL_CONST_FLIP"))
            elif not (isinstance(node.value, ast.Constant) and node.value.value is None):
                line_ops.setdefault(lineno, []).append((node, "RETURN_SABOTAGE"))

    mutants: list[CandidateMutant] = []
    seen: set[tuple[int, str]] = set()

    for lineno in sorted(line_ops.keys()):
        orig = lines[lineno - 1]
        stripped = orig.strip()
        if not stripped or stripped.startswith(("#", "@", "logger.", "logging.", "print(")):
            continue
        prioritized = sorted(line_ops[lineno], key=lambda item: _OP_PRIORITY.get(item[1], 99))
        for node, op in prioritized:
            mut_line = _apply_py_node_mutation(orig, node, op)
            if not mut_line or mut_line == orig or (lineno, mut_line) in seen:
                continue
            # Compile-check candidate before accepting
            trial_lines = list(lines)
            trial_lines[lineno - 1] = mut_line
            try:
                compile("\n".join(trial_lines), rel_file, "exec")
            except (SyntaxError, ValueError, RecursionError):
                continue
            seen.add((lineno, mut_line))
            mutants.append(
                CandidateMutant(
                    operator=op,
                    rel_file=rel_file,
                    line=lineno,
                    original_line=orig,
                    mutated_line=mut_line,
                )
            )
            break  # At most 1 high-signal mutant per source line to keep runtime ultra-fast

    return mutants


def _apply_py_node_mutation(line: str, node: ast.AST, op: str) -> str | None:
    """按 AST 的 UTF-8 字节列定位，只改写指定节点或其运算符。"""
    encoded = line.encode("utf-8")

    def column(offset: int) -> int:
        return len(encoded[:offset].decode("utf-8"))

    def replace_value(value: ast.AST, replacement: str) -> str | None:
        c_start = getattr(value, "col_offset", None)
        c_end = getattr(value, "end_col_offset", None)
        if c_start is None or c_end is None:
            return None
        start, end = column(c_start), column(c_end)
        return line[:start] + replacement + line[end:]

    if isinstance(node, ast.Return):
        if node.value is None:
            return None
        if op == "BOOL_CONST_FLIP" and isinstance(node.value, ast.Constant) and isinstance(node.value.value, bool):
            replacement = str(not node.value.value)
        else:
            replacement = "None"
        return replace_value(node.value, replacement)
    if isinstance(node, ast.If):
        c_start = getattr(node.test, "col_offset", None)
        c_end = getattr(node.test, "end_col_offset", None)
        if c_start is None or c_end is None:
            return None
        start, end = column(c_start), column(c_end)
        return replace_value(node.test, f"not ({line[start:end]})")

    if isinstance(node, ast.Compare):
        left, right, operator = node.left, node.comparators[0], node.ops[0]
        replacements: dict[type[ast.AST], tuple[str, str]] = {
            ast.Eq: ("==", "!="), ast.NotEq: ("!=", "=="),
            ast.GtE: (">=", "<"), ast.LtE: ("<=", ">"),
            ast.Gt: (">", "<="), ast.Lt: ("<", ">="),
            ast.Is: (r"\bis\b", "is not"), ast.IsNot: (r"\bis\s+not\b", "is"),
            ast.In: (r"\bin\b", "not in"), ast.NotIn: (r"\bnot\s+in\b", "in"),
        }
    elif isinstance(node, ast.BoolOp):
        left, right, operator = node.values[0], node.values[1], node.op
        replacements = {ast.And: (r"\band\b", "or"), ast.Or: (r"\bor\b", "and")}
    elif isinstance(node, ast.BinOp):
        left, right, operator = node.left, node.right, node.op
        replacements = {
            ast.Add: (r"\+", "-"),
            ast.Sub: ("-", "+"),
            ast.Mult: (r"\*", "+"),
            ast.Div: ("/", "*"),
            ast.FloorDiv: ("//", "*"),
            ast.Mod: ("%", "//"),
        }
    else:
        return None
    if type(operator) not in replacements:
        return None
    pattern, replacement = replacements[type(operator)]
    c_start = getattr(left, "end_col_offset", None)
    c_end = getattr(right, "col_offset", None)
    if c_start is None or c_end is None:
        return None
    start, end = column(c_start), column(c_end)
    match = re.search(pattern, line[start:end])
    if match:
        return line[:start + match.start()] + replacement + line[start + match.end():]
    return None


def _generate_ts_mutants(src_path: Path, rel_file: str, line_filter: set[int] | None) -> list[CandidateMutant]:
    try:
        raw, _ = _decode_source_bytes(src_path.read_bytes())
    except OSError:
        return []
    raw_lf = raw.replace("\r\n", "\n").replace("\r", "\n")
    clean = strip_ts_comments(raw_lf)
    str_spans = compute_ts_string_spans(clean)
    # Use `.split("\n")` rather than `.splitlines()` so U+2028/U+2029/FF in strings never desync line offsets
    orig_lines = raw_lf.split("\n")
    clean_lines = clean.split("\n")

    # Precompute line start offsets in `clean` to map line-local positions to file offsets
    line_offsets: list[int] = []
    offset = 0
    for ln in clean_lines:
        line_offsets.append(offset)
        offset += len(ln) + 1  # assumes '\n' after splitlines on normalized clean

    mutants: list[CandidateMutant] = []
    replacements = [
        ("COND_FLIP", " !== ", " === "),
        ("COND_FLIP", " === ", " !== "),
        ("COND_FLIP", " != ", " == "),
        ("COND_FLIP", " == ", " != "),
        ("COND_FLIP", " >= ", " < "),
        ("COND_FLIP", " <= ", " > "),
        ("COND_FLIP", " > ", " <= "),
        ("COND_FLIP", " < ", " >= "),
        ("LOGIC_OP_FLIP", " && ", " || "),
        ("LOGIC_OP_FLIP", " || ", " && "),
        ("BOOL_CONST_FLIP", "return true", "return false"),
        ("BOOL_CONST_FLIP", "return false", "return true"),
        ("ARITH_OP_FLIP", " + ", " - "),
        ("ARITH_OP_FLIP", " - ", " + "),
        ("ARITH_OP_FLIP", " * ", " / "),
    ]
    for idx, (orig, clean_ln) in enumerate(zip(orig_lines, clean_lines), start=1):
        if line_filter is not None and idx not in line_filter:
            continue
        s = clean_ln.strip()
        if not s or s.startswith(("import ", "export interface", "interface ", "type ", "console.")):
            continue
        base_off = line_offsets[idx - 1]
        for op, old, new in replacements:
            search_pos = 0
            found_pos = -1
            while True:
                pos = clean_ln.find(old, search_pos)
                if pos == -1:
                    break
                if in_ts_spans(base_off + pos + 1, str_spans):
                    search_pos = pos + len(old)
                    continue
                # Guard against TS generics `<T>` or arrow `=>`
                if old in (" < ", " > "):
                    if "=>" in clean_ln or re.search(r"[A-Za-z_$][\w$]*\s*<[^>]+>", clean_ln):
                        search_pos = pos + len(old)
                        continue
                # `return trueish` / `xreturn true` 不是布尔字面量，须词边界（M-8）
                if op == "BOOL_CONST_FLIP":
                    before = clean_ln[pos - 1] if pos > 0 else ""
                    after_idx = pos + len(old)
                    after = clean_ln[after_idx] if after_idx < len(clean_ln) else ""
                    if (before and (before.isalnum() or before in "_$")) or (
                        after and (after.isalnum() or after in "_$")
                    ):
                        search_pos = pos + len(old)
                        continue
                found_pos = pos
                break
            if found_pos != -1 and orig[found_pos : found_pos + len(old)] == old:
                mut = orig[:found_pos] + new + orig[found_pos + len(old) :]
                mutants.append(
                    CandidateMutant(
                        operator=op,
                        rel_file=rel_file,
                        line=idx,
                        original_line=orig,
                        mutated_line=mut,
                    )
                )
                break
    return mutants
