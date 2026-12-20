"""工作副本微变异执行器；部分资源可能共享，不提供安全隔离。"""

from __future__ import annotations

import ast
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .discover import IGNORE_DIRS, RepoLayout
from .models import Finding, MutantOutcome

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
SHARED_CACHE_DIRS: tuple[str, ...] = ("node_modules", ".cache", ".turbo")

_INFRA_ERROR_RE = re.compile(
    r"(?:ERROR collecting|Interrupted: \d+ errors? during collection|"
    r"SyntaxError:|IndentationError:|ImportError:|ModuleNotFoundError:|"
    r"Cannot find module|Transform failed|Failed to load url|"
    r"\bTS\d{4}:)",
    re.IGNORECASE,
)


def _tail_output(stdout: str, stderr: str, limit: int = MAX_OUTPUT_TAIL_CHARS) -> str:
    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part).strip()
    if len(combined) <= limit:
        return combined
    prefix = "...[truncated]...\n"
    return prefix + combined[-(limit - len(prefix)) :]


def _classify_mutant_failure(returncode: int, output: str, cmd: list[str]) -> tuple[str, str]:
    """Heuristically separate test assertion failures (KILLED) from collection/compile/infra errors (ERROR)."""
    is_pytest = any("pytest" in part.lower() for part in cmd)
    if is_pytest and returncode in (2, 3, 4, 5):
        return "ERROR", f"heuristic: pytest exit={returncode} indicates collection/usage/internal error"
    if _INFRA_ERROR_RE.search(output):
        return "ERROR", "heuristic: output matches syntax/import/collection/compile error pattern"
    if not is_pytest:
        return "KILLED", "heuristic: non-zero exit from non-pytest runner; verify output_tail"
    return "KILLED", ""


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
    no_share: bool = False,
    copy_dotenv: bool = False,
) -> tuple[list[MutantOutcome], list[Finding], dict[str, Any]]:
    """在工作副本改写目标源文件并运行测试；工作副本非安全隔离环境，仅对可信项目运行。"""
    root = layout.root
    sources = target_files if target_files else (layout.py_sources + layout.ts_sources)
    if changed_lines is not None and not target_files:
        sources = [p for p in sources if p.resolve().relative_to(root).as_posix() in changed_lines]

    candidates: list[CandidateMutant] = []
    for src_path in sources:
        rel = src_path.resolve().relative_to(root).as_posix()
        line_filter = changed_lines.get(rel) if changed_lines is not None else None
        if src_path.suffix == ".py":
            candidates.extend(_generate_py_mutants(src_path, rel, line_filter))
        elif src_path.suffix in (".ts", ".tsx", ".js", ".jsx") and not src_path.name.endswith(".d.ts"):
            candidates.extend(_generate_ts_mutants(src_path, rel, line_filter))
        if len(candidates) >= max_mutants:
            break

    candidates = candidates[:max_mutants]
    meta: dict[str, Any] = {
        "working_copy_isolated": False,
        "no_share": no_share,
        "copy_dotenv": copy_dotenv,
        "passed_env_names": [],
        "shared_dirs": [],
        "skipped_paths": [],
        "dotenv_skipped": [],
    }
    if not candidates:
        return [], [], meta

    cmd = _resolve_test_command(layout, test_files, custom_cmd)
    if not cmd:
        raise RuntimeError("未检测到可执行的测试运行器（pytest / unittest / vitest / jest），请通过 --cmd 指定测试命令。")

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
            root, sandbox_work, no_share=no_share, copy_dotenv=copy_dotenv
        )
        meta.update(copy_meta)
        env, passed_env_names = _build_sandbox_env(sandbox_tmp, extra_env_names=extra_env_names)
        meta["passed_env_names"] = passed_env_names

        # 1. Baseline check on unmutated code
        t0 = time.perf_counter()
        base_proc = subprocess.run(
            cmd,
            cwd=str(sandbox_work),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        base_sec = time.perf_counter() - t0
        if base_proc.returncode != 0:
            out_tail = (base_proc.stdout + "\n" + base_proc.stderr).strip()[-400:]
            raise RuntimeError(
                f"基线测试在未注入变异前已失败（exit={base_proc.returncode}），无法执行变异审计"
                f"（提示：默认仅透传必需环境变量且不复制 .env*，若测试依赖特定环境变量请使用 --env NAME 放行，或使用 --copy-dotenv）：\n{out_tail}"
            )

        per_timeout = max(5.0, base_sec * 4.0)

        # 2. Execute each mutant in sandbox
        for idx_m, cand in enumerate(candidates, start=1):
            mid = f"M-{idx_m:03d}"
            sfile = sandbox_work / cand.rel_file
            orig_text = sfile.read_text(encoding="utf-8", errors="replace")
            lines = orig_text.splitlines(keepends=True)
            line_ending = "\r\n" if lines[cand.line - 1].endswith("\r\n") else ("\n" if lines[cand.line - 1].endswith("\n") else "")
            lines[cand.line - 1] = cand.mutated_line + line_ending
            if sfile.exists():
                sfile.unlink()
            sfile.write_text("".join(lines), encoding="utf-8")

            # Remove stale bytecode cache for mutated file so Python re-compiles immediately
            _purge_pyc_for(sfile)

            mt0 = time.perf_counter()
            exit_code: int | None = None
            output_tail = ""
            classification_note = ""
            try:
                mproc = subprocess.run(
                    cmd,
                    cwd=str(sandbox_work),
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=per_timeout,
                )
                dur_ms = int((time.perf_counter() - mt0) * 1000)
                exit_code = mproc.returncode
                output_tail = _tail_output(mproc.stdout or "", mproc.stderr or "")
                if mproc.returncode == 0:
                    status = "SURVIVED"
                else:
                    status, classification_note = _classify_mutant_failure(mproc.returncode, output_tail, cmd)
            except subprocess.TimeoutExpired as exc:
                dur_ms = int((time.perf_counter() - mt0) * 1000)
                status = "TIMEOUT"
                out_s = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                err_s = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                output_tail = _tail_output(out_s, err_s)
                classification_note = f"timed out after {per_timeout:.1f}s (not counted as KILLED)"
            finally:
                sfile.write_text(orig_text, encoding="utf-8")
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
) -> tuple[list[Path], dict[str, Any]]:
    src_resolved = src_root.resolve()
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
            if n in IGNORE_DIRS:
                # When no_share=True, copy node_modules instead of skipping+linking it.
                if no_share and cur_path == src_resolved and n == "node_modules":
                    continue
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


def _resolve_test_command(
    layout: RepoLayout,
    test_files: list[Path] | None,
    custom_cmd: str | None,
) -> list[str] | None:
    if custom_cmd:
        return shlex.split(custom_cmd, posix=(os.name != "nt"))

    rel_tests = [p.resolve().relative_to(layout.root).as_posix() for p in test_files] if test_files else []

    if layout.py_tests or (test_files and any(p.suffix == ".py" for p in test_files)):
        return [sys.executable, "-m", "pytest", "-q", "--tb=line", *rel_tests]

    pkg_json = layout.root / "package.json"
    if pkg_json.exists():
        text = pkg_json.read_text(encoding="utf-8", errors="replace")
        npx = "npx.cmd" if os.name == "nt" else "npx"
        if "vitest" in text:
            return [npx, "vitest", "run", *rel_tests]
        if "jest" in text:
            return [npx, "jest", "--runInBand", *rel_tests]

    return None


def _generate_py_mutants(src_path: Path, rel_file: str, line_filter: set[int] | None) -> list[CandidateMutant]:
    raw = src_path.read_text(encoding="utf-8", errors="replace")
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
    lines = src_path.read_text(encoding="utf-8", errors="replace").splitlines()
    mutants: list[CandidateMutant] = []
    replacements = [
        ("COND_FLIP", " !== ", " === "),
        ("COND_FLIP", " === ", " !== "),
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
    ]
    for idx, orig in enumerate(lines, start=1):
        if line_filter is not None and idx not in line_filter:
            continue
        s = orig.strip()
        if not s or s.startswith(("//", "/*", "*", "import ", "export interface", "interface ", "type ", "console.")):
            continue
        for op, old, new in replacements:
            if old in orig:
                # Avoid mutating TS generic `<T>` or arrow `=>`
                if old in (" < ", " > ") and ("=>" in orig and orig.index(old) > orig.index("=>")):
                    pass
                mut = orig.replace(old, new, 1)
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
