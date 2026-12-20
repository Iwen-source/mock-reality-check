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
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .discover import IGNORE_DIRS, RepoLayout
from .models import Finding, MutantOutcome
from .ts_indexer import compute_ts_string_spans, in_ts_spans, strip_ts_comments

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
MAX_OUTPUT_TAIL_CHARS = 2048
DEFAULT_MAX_MUTANT_TIMEOUT = 120.0
SHARED_CACHE_DIRS: tuple[str, ...] = ("node_modules", ".cache", ".turbo")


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

_SECRET_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"\b(sk-[A-Za-z0-9]{12,}|ghp_[A-Za-z0-9]{16,}|gho_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})\b"), "[REDACTED]"),
    (
        re.compile(r"((?:api[_-]?key|secret|token|password|passwd|auth)\s*[=:]\s*['\"]?)([^\s'\",;]{6,})", re.IGNORECASE),
        r"\1[REDACTED]",
    ),
)


def _sanitize_output_tail(text: str) -> str:
    """Redact common credential/token patterns before persisting test output into reports."""
    cleaned = text
    for pat, repl in _SECRET_REDACT_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned


def _tail_output(stdout: str, stderr: str, limit: int = MAX_OUTPUT_TAIL_CHARS) -> str:
    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part).strip()
    combined = _sanitize_output_tail(combined)
    if len(combined) <= limit:
        return combined
    prefix = "...[truncated]...\n"
    return prefix + combined[-(limit - len(prefix)) :]


def _classify_mutant_failure(returncode: int, output: str, cmd: list[str]) -> tuple[str, str]:
    """Heuristically separate test assertion failures (KILLED) from collection/compile/OOM/infra errors (ERROR)."""
    is_pytest = any("pytest" in part.lower() for part in cmd)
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


def _run_with_group_timeout(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
) -> tuple[int, str, str]:
    """Run subprocess in its own process group and kill the entire group/tree on timeout."""
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return proc.returncode, stdout or "", stderr or ""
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
            out_after, err_after = proc.communicate(timeout=5)
        except Exception:
            out_after, err_after = "", ""
        out_s = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or out_after or "")
        err_s = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or err_after or "")
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout, output=out_s, stderr=err_s) from exc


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
        sources = [p for p in sources if p.resolve().relative_to(root).as_posix() in changed_lines]

    # When target_files is omitted on a mixed Py+TS repo, align auto-discovered sources with the detected runner
    # instead of raising an explicit-mixed-target error.
    skipped_other_lang: list[str] = []
    if target_files is None and not custom_cmd:
        has_py_src = any(p.suffix == ".py" for p in sources)
        has_ts_src = any(p.suffix in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs") for p in sources)
        if has_py_src and has_ts_src:
            auto_cmd = _resolve_test_command(layout, test_files, None, target_files=None)
            if auto_cmd and any("pytest" in part.lower() for part in auto_cmd):
                skipped_other_lang = [p.resolve().relative_to(root).as_posix() for p in sources if p.suffix != ".py"]
                sources = [p for p in sources if p.suffix == ".py"]
            elif auto_cmd:
                skipped_other_lang = [p.resolve().relative_to(root).as_posix() for p in sources if p.suffix == ".py"]
                sources = [p for p in sources if p.suffix != ".py"]

    sorted_sources = sorted(sources, key=lambda p: p.resolve().relative_to(root).as_posix())
    per_file_cands: list[list[CandidateMutant]] = []
    total_candidates = 0
    for src_path in sorted_sources:
        rel = src_path.resolve().relative_to(root).as_posix()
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
            orig_bytes = sfile.read_bytes()
            orig_text, orig_enc = _decode_source_bytes(orig_bytes)
            lines = orig_text.splitlines(keepends=True)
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
                mrc, mout, merr = _run_with_group_timeout(cmd, sandbox_work, env, timeout=eff_timeout)
                dur_ms = int((time.perf_counter() - mt0) * 1000)
                exit_code = mrc
                output_tail = _tail_output(mout, merr)
                if mrc == 0:
                    status = "SURVIVED"
                else:
                    status, classification_note = _classify_mutant_failure(mrc, output_tail, cmd)
            except subprocess.TimeoutExpired as exc:
                dur_ms = int((time.perf_counter() - mt0) * 1000)
                status = "TIMEOUT"
                out_s = exc.output.decode("utf-8", errors="replace") if isinstance(exc.output, bytes) else (exc.output or "")
                err_s = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                output_tail = _tail_output(out_s, err_s)
                classification_note = f"timed out after {eff_timeout:.1f}s (not counted as KILLED)"
            finally:
                # Byte-exact restore so non-UTF-8 files are never corrupted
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
            if jpath.exists() or jpath.is_symlink():
                os.rmdir(jpath)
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

    def _copy_function(src: str, dst: str) -> None:
        # Never hardlink files: always copy so in-place writes in tests cannot mutate original repo.
        try:
            if os.path.getsize(src) > MAX_SINGLE_COPY_BYTES:
                rel = Path(src).resolve().relative_to(src_resolved).as_posix()
                skipped_paths.append(f"{rel} (>50MB)")
                return
        except OSError:
            pass
        shutil.copy2(src, dst)

    def _ignore(cur_dir: str, names: list[str]) -> set[str]:
        cur_path = Path(cur_dir).resolve()
        ignored: set[str] = set()
        for n in names:
            if n.startswith(".mrc"):
                ignored.add(n)
                continue
            if n == ".sandbox":
                target_p = (cur_path / n).resolve()
                if sandbox_resolved is None or target_p != sandbox_resolved:
                    rel = target_p.relative_to(src_resolved).as_posix()
                    skipped_paths.append(f"{rel} (.sandbox dir skipped)")
                ignored.add(n)
                continue
            if sandbox_resolved is not None and (cur_path / n).resolve() == sandbox_resolved:
                ignored.add(n)
                continue
            if n in IGNORE_DIRS:
                # When no_share=True (default), copy root node_modules instead of linking it.
                if no_share and cur_path == src_resolved and n == "node_modules":
                    continue
                if n == "node_modules" and cur_path != src_resolved:
                    rel = (cur_path / n).relative_to(src_resolved).as_posix()
                    skipped_paths.append(f"{rel} (nested node_modules skipped)")
                ignored.add(n)
                continue
            if not copy_dotenv and _is_dotenv_file(n) and (cur_path / n).is_file():
                rel = (cur_path / n).relative_to(src_resolved).as_posix()
                dotenv_skipped.append(rel)
                ignored.add(n)
                continue
            if not no_share and cur_path == src_resolved and n in SHARED_CACHE_DIRS:
                ignored.add(n)
        return ignored

    shutil.copytree(src_root, dst_root, ignore=_ignore, copy_function=_copy_function)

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
    }
    return junctions, copy_meta


def _build_sandbox_env(
    sandbox_tmp: Path,
    extra_env_names: list[str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    allow_upper = set(DEFAULT_ENV_ALLOWLIST)
    for name in extra_env_names or []:
        cleaned = name.strip()
        if cleaned:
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


def _detect_js_runner(root: Path) -> str | None:
    """Detect vitest or jest from package.json dependencies or scripts (structured JSON parse)."""
    pkg_json = root / "package.json"
    if not pkg_json.is_file():
        return None
    try:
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
        return shlex.split(custom_cmd, posix=(os.name != "nt"))

    rel_tests = [p.resolve().relative_to(layout.root).as_posix() for p in test_files] if test_files else []
    ts_exts = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}

    # Detect mixed-language explicit targets/tests without --cmd
    explicit_files = (test_files or []) + (target_files or [])
    has_explicit_ts = any(p.suffix in ts_exts for p in explicit_files)
    has_explicit_py = any(p.suffix == ".py" for p in explicit_files)
    if target_files and has_explicit_ts and has_explicit_py:
        raise RuntimeError("混合语言 --target（同时含 Python 与 TS/JS）无法自动探测单一测试命令，请拆分执行或通过 --cmd 指定。")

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


def _generate_py_mutants(src_path: Path, rel_file: str, line_filter: set[int] | None) -> list[CandidateMutant]:
    raw, _ = _decode_source_bytes(src_path.read_bytes())
    try:
        tree = ast.parse(raw, filename=str(src_path))
    except SyntaxError:
        return []

    lines = raw.splitlines()
    # Collect AST-guided candidate line numbers and eligible mutation kinds
    line_ops: dict[int, list[str]] = {}
    skip_lines: set[int] = set()

    for node in ast.walk(tree):
        # Skip `if __name__ == "__main__":`
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            if isinstance(node.test.left, ast.Name) and node.test.left.id == "__name__":
                for sub in ast.walk(node):
                    if hasattr(sub, "lineno"):
                        skip_lines.add(sub.lineno)

    for node in ast.walk(tree):
        lineno = getattr(node, "lineno", None)
        end_lineno = getattr(node, "end_lineno", lineno)
        if not lineno or lineno != end_lineno or lineno in skip_lines:
            continue
        if line_filter is not None and lineno not in line_filter:
            continue

        if isinstance(node, ast.Compare):
            line_ops.setdefault(lineno, []).append("COND_FLIP")
        elif isinstance(node, ast.BoolOp):
            line_ops.setdefault(lineno, []).append("LOGIC_OP_FLIP")
        elif isinstance(node, ast.If):
            line_ops.setdefault(lineno, []).append("GUARD_NEGATE")
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
            # Skip string literal concatenation
            if not (isinstance(node.left, ast.Constant) and isinstance(node.left.value, str)):
                line_ops.setdefault(lineno, []).append("ARITH_OP_FLIP")
        elif isinstance(node, ast.Return) and node.value is not None:
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, bool):
                line_ops.setdefault(lineno, []).append("BOOL_CONST_FLIP")
            elif not (isinstance(node.value, ast.Constant) and node.value.value is None):
                line_ops.setdefault(lineno, []).append("RETURN_SABOTAGE")

    mutants: list[CandidateMutant] = []
    seen: set[tuple[int, str]] = set()

    for lineno in sorted(line_ops.keys()):
        orig = lines[lineno - 1]
        stripped = orig.strip()
        if not stripped or stripped.startswith(("#", "@", "logger.", "logging.", "print(")):
            continue
        for op in dict.fromkeys(line_ops[lineno]):
            mut_line = _apply_py_line_mutation(orig, op)
            if not mut_line or mut_line == orig or (lineno, mut_line) in seen:
                continue
            # Compile-check candidate before accepting
            trial_lines = list(lines)
            trial_lines[lineno - 1] = mut_line
            try:
                compile("\n".join(trial_lines), rel_file, "exec")
            except SyntaxError:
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


def _apply_py_line_mutation(line: str, op: str) -> str | None:
    code, comment = _split_inline_comment(line)
    if op == "COND_FLIP":
        replacements = [
            (" is not None", " is None"),
            (" is None", " is not None"),
            (" not in ", " in "),
            (" == ", " != "),
            (" != ", " == "),
            (" >= ", " < "),
            (" <= ", " > "),
            (" > ", " <= "),
            (" < ", " >= "),
        ]
        for old, new in replacements:
            if old in code:
                return code.replace(old, new, 1) + comment
    elif op == "LOGIC_OP_FLIP":
        if " and " in code:
            return code.replace(" and ", " or ", 1) + comment
        if " or " in code:
            return code.replace(" or ", " and ", 1) + comment
    elif op == "BOOL_CONST_FLIP":
        if "return True" in code:
            return code.replace("return True", "return False", 1) + comment
        if "return False" in code:
            return code.replace("return False", "return True", 1) + comment
    elif op == "ARITH_OP_FLIP":
        if " + " in code:
            return code.replace(" + ", " - ", 1) + comment
        if " - " in code and "->" not in code:
            return code.replace(" - ", " + ", 1) + comment
        if " * " in code:
            return code.replace(" * ", " // ", 1) + comment
    elif op == "GUARD_NEGATE":
        m = re.match(r"^(\s*if\s+)(.+)(:\s*)$", code)
        if m:
            return f"{m.group(1)}not ({m.group(2).strip()}){m.group(3)}{comment}"
    elif op == "RETURN_SABOTAGE":
        m = re.match(r"^(\s*return\s+)(.+)$", code)
        if m:
            return f"{m.group(1)}None{comment}"
    return None


def _split_inline_comment(line: str) -> tuple[str, str]:
    in_str: str | None = None
    for idx, ch in enumerate(line):
        if in_str:
            if ch == in_str and (idx == 0 or line[idx - 1] != "\\"):
                in_str = None
        elif ch in ("'", '"'):
            in_str = ch
        elif ch == "#":
            return line[:idx], line[idx:]
    return line, ""


def _generate_ts_mutants(src_path: Path, rel_file: str, line_filter: set[int] | None) -> list[CandidateMutant]:
    raw, _ = _decode_source_bytes(src_path.read_bytes())
    raw_lf = raw.replace("\r\n", "\n").replace("\r", "\n")
    clean = strip_ts_comments(raw_lf)
    str_spans = compute_ts_string_spans(clean)
    orig_lines = raw_lf.splitlines()
    clean_lines = clean.splitlines()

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
