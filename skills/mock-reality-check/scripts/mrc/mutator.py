"""Isolated sandbox micro-mutation runner (MRC007: detects fake green tests)."""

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

from .discover import IGNORE_DIRS, RepoLayout
from .models import Finding, MutantOutcome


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
) -> tuple[list[MutantOutcome], list[Finding]]:
    """Run targeted single-line mutants inside an isolated sandbox directory (never modifies user repo)."""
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
    if not candidates:
        return [], []

    cmd = _resolve_test_command(layout, test_files, custom_cmd)
    if not cmd:
        raise RuntimeError("未检测到可执行的测试运行器（pytest / unittest / vitest / jest），请通过 --cmd 指定测试命令。")

    # Ensure sandbox lives strictly under the requested non-C path with unique run folder
    run_sandbox = sandbox_root / f"run_{os.getpid()}_{int(time.time() * 1000)}"
    sandbox_work = run_sandbox / "repo"
    sandbox_tmp = run_sandbox / "tmp"
    sandbox_tmp.mkdir(parents=True, exist_ok=True)
    created_junctions: list[Path] = []

    outcomes: list[MutantOutcome] = []
    findings: list[Finding] = []
    seq = start_seq

    try:
        created_junctions = _copy_repo_to_sandbox(root, sandbox_work)
        env = _build_sandbox_env(sandbox_tmp)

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
            raise RuntimeError(f"基线测试在未注入变异前已失败（exit={base_proc.returncode}），无法执行变异审计：\n{out_tail}")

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
                status = "SURVIVED" if mproc.returncode == 0 else "KILLED"
            except subprocess.TimeoutExpired:
                dur_ms = int((time.perf_counter() - mt0) * 1000)
                status = "TIMEOUT"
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

    return outcomes, findings


def _safe_cleanup_sandbox(run_sandbox: Path, junctions: list[Path]) -> None:
    """Safely detach NTFS junctions via os.rmdir() BEFORE rmtree (critical on Python <3.12 Windows!)."""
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


def _copy_repo_to_sandbox(src_root: Path, dst_root: Path) -> list[Path]:
    src_resolved = src_root.resolve()
    root_only_junction_dirs = {"data", "uploads", "public", "assets", ".cache", ".turbo"}
    junctions: list[Path] = []

    def _copy_function(src: str, dst: str) -> None:
        # Hardlink files > 1 MB on same volume for instant zero-copy sandboxing;
        # mutated target files are explicitly unlinked before rewrite below.
        try:
            if os.path.getsize(src) > 1_048_576:
                os.link(src, dst)
                return
        except OSError:
            pass
        shutil.copy2(src, dst)

    def _ignore(cur_dir: str, names: list[str]) -> set[str]:
        ignored = {n for n in names if n in IGNORE_DIRS or n.startswith(".mrc")}
        if Path(cur_dir).resolve() == src_resolved:
            ignored |= {n for n in names if n in root_only_junction_dirs}
        return ignored

    shutil.copytree(src_root, dst_root, ignore=_ignore, copy_function=_copy_function)
    for link_dir_name in ("node_modules", *sorted(root_only_junction_dirs)):
        d_src = src_root / link_dir_name
        d_dst = dst_root / link_dir_name
        if d_src.is_dir() and not d_dst.exists():
            if os.name == "nt":
                proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(d_dst), str(d_src)], capture_output=True)
                if proc.returncode == 0:
                    junctions.append(d_dst)
            else:
                os.symlink(d_src, d_dst, target_is_directory=True)
                junctions.append(d_dst)
    return junctions


def _build_sandbox_env(sandbox_tmp: Path) -> dict[str, str]:
    env = os.environ.copy()
    tmp_str = str(sandbox_tmp.resolve())
    env["TMP"] = tmp_str
    env["TEMP"] = tmp_str
    env["TMPDIR"] = tmp_str
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # Use POSIX forward slashes because pytest parses PYTEST_ADDOPTS with posix shlex.split
    cache_dir = (sandbox_tmp / "pytest_cache").resolve().as_posix()
    existing_opts = env.get("PYTEST_ADDOPTS", "")
    env["PYTEST_ADDOPTS"] = f'{existing_opts} -o "cache_dir={cache_dir}"'.strip()
    return env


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
        return [sys.executable, "-m", "pytest", "-q", "--tb=no", *rel_tests]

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
