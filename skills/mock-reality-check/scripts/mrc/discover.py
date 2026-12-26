"""Repository file discovery and git diff line slicing."""

from __future__ import annotations

import configparser
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

IGNORE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".pytest_cache",
    ".pytest_tmp",
    ".tmp",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "dist",
    "build",
    "coverage",
    ".next",
    ".mrc",
}


@dataclass
class RepoLayout:
    root: Path
    py_sources: list[Path] = field(default_factory=list)
    py_tests: list[Path] = field(default_factory=list)
    py_conftests: list[Path] = field(default_factory=list)
    ts_sources: list[Path] = field(default_factory=list)
    ts_tests: list[Path] = field(default_factory=list)
    skipped_external_symlinks: list[str] = field(default_factory=list)


def safe_rel_posix(root: Path, path: Path) -> str:
    """Return repo-relative POSIX path using logical path first so symlinks never fail with ValueError."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        pass
    root_res = root.resolve()
    try:
        return path.relative_to(root_res).as_posix()
    except ValueError:
        return path.resolve().relative_to(root_res).as_posix()


def _is_safe_in_repo_symlink(path: Path, root_resolved: Path) -> bool:
    """Return True iff symlink target exists and resolves inside root_resolved."""
    try:
        target = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return target.is_relative_to(root_resolved)


def is_py_test(rel_parts: tuple[str, ...], name: str) -> bool:
    return name.startswith("test_") or name.endswith("_test.py")


def is_ts_test(rel_parts: tuple[str, ...], name: str) -> bool:
    if any(
        name.endswith(s)
        for s in (
            ".test.ts", ".spec.ts", ".test.tsx", ".spec.tsx",
            ".test.js", ".spec.js", ".test.jsx", ".spec.jsx",
            ".test.mjs", ".spec.mjs", ".test.cjs", ".spec.cjs",
        )
    ):
        return True
    return len(rel_parts) >= 2 and rel_parts[-2] == "__tests__"


def _read_pytest_norecursedirs(root: Path) -> set[str]:
    ini_path = root / "pytest.ini"
    if not ini_path.is_file():
        return set()
    cfg = configparser.ConfigParser()
    try:
        cfg.read(ini_path, encoding="utf-8")
        if cfg.has_option("pytest", "norecursedirs"):
            return {tok.strip() for tok in cfg.get("pytest", "norecursedirs").split() if tok.strip()}
    except Exception:
        return set()
    return set()


def discover_repo(root: Path) -> RepoLayout:
    root = root.resolve()
    layout = RepoLayout(root=root)
    ignored = IGNORE_DIRS | _read_pytest_norecursedirs(root)

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        cur_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in ignored or dname.startswith(".mrc"):
                continue
            dpath = cur_dir / dname
            if dpath.is_symlink():
                if not _is_safe_in_repo_symlink(dpath, root):
                    layout.skipped_external_symlinks.append(safe_rel_posix(root, dpath))
                # Do not descend into symlinked directories (prevents cycles & duplicate indexing)
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            path = cur_dir / name
            if path.is_symlink() and not _is_safe_in_repo_symlink(path, root):
                layout.skipped_external_symlinks.append(safe_rel_posix(root, path))
                continue
            if not path.is_file():
                continue
            rel = path.relative_to(root)
            if name == "conftest.py":
                layout.py_conftests.append(path)
                continue
            if name.endswith(".py"):
                if is_py_test(rel.parts, name):
                    layout.py_tests.append(path)
                elif not any(p in ("tests", "test") for p in rel.parts[:-1]):
                    layout.py_sources.append(path)
            elif any(name.endswith(ext) for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")) and not name.endswith(".d.ts"):
                if is_ts_test(rel.parts, name):
                    layout.ts_tests.append(path)
                elif not any(p in ("tests", "test", "__tests__") for p in rel.parts[:-1]):
                    layout.ts_sources.append(path)
            elif name.endswith(".d.ts"):
                layout.ts_sources.append(path)
    return layout


def py_module_names(root: Path, file_path: Path) -> list[str]:
    """Return candidate dotted module paths for a Python file (handles src/ layout too)."""
    rel_str = safe_rel_posix(root, file_path)
    parts = rel_str.split("/")
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]
    if not parts:
        return []
    candidates = [".".join(parts)]
    if parts[0] in ("src", "lib") and len(parts) > 1:
        candidates.append(".".join(parts[1:]))
    return candidates


def _git_repo_prefix(root: Path) -> str:
    """Return root's relative prefix inside its enclosing Git repo (e.g. 'packages/api/' or '')."""
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(root), "rev-parse", "--show-prefix"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        return ""
    prefix = proc.stdout.strip().replace("\\", "/")
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return prefix


def _strip_repo_prefix(raw_path: str, prefix: str) -> str | None:
    norm = raw_path.strip().replace("\\", "/")
    if not norm:
        return None
    if prefix:
        if not norm.startswith(prefix):
            return None
        stripped = norm[len(prefix) :]
        return stripped or None
    return norm


def git_changed_lines(root: Path, base_ref: str) -> dict[str, set[int]]:
    """Parse `git -c core.quotepath=false diff -U0 <base_ref> --` plus untracked files into {rel_posix_path: {line_numbers}}."""
    if not base_ref or base_ref.startswith("-"):
        raise RuntimeError(f"非法的 Git ref（不能以 '-' 开头）：{base_ref!r}")
    root_resolved = root.resolve()
    repo_prefix = _git_repo_prefix(root_resolved)

    cmd = ["git", "-c", "core.quotepath=false", "-C", str(root_resolved), "diff", "-U0", base_ref, "--"]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"git diff failed for ref '{base_ref}': {proc.stderr.strip()}")
    changed: dict[str, set[int]] = {}
    current_file: str | None = None
    for raw_line in proc.stdout.splitlines():
        if raw_line.startswith("+++ b/"):
            current_file = _strip_repo_prefix(raw_line[6:], repo_prefix)
        elif raw_line.startswith("+++ /dev/null"):
            current_file = None
        elif raw_line.startswith("@@ ") and current_file:
            # Format: @@ -old_start[,old_count] +new_start[,new_count] @@
            header = raw_line.split("@@")[1].strip()
            plus_part = next((tok for tok in header.split() if tok.startswith("+")), None)
            if not plus_part:
                continue
            nums = plus_part[1:].split(",")
            start = int(nums[0])
            count = int(nums[1]) if len(nums) > 1 else 1
            if count > 0:
                changed.setdefault(current_file, set()).update(range(start, start + count))
            else:
                # Pure deletion hunk (e.g. +3,0): keep file & anchor line so schema/assertion deletions are never dropped
                changed.setdefault(current_file, set()).add(max(1, start))

    # Also include untracked non-ignored files (with core.quotepath=false for Unicode/Chinese paths).
    # Note: `git -C <root> ls-files` outputs paths relative to `<root>` directly.
    ls_proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(root_resolved), "ls-files", "--others", "--exclude-standard"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if ls_proc.returncode == 0:
        for rel_raw in ls_proc.stdout.splitlines():
            rel_posix = rel_raw.strip().replace("\\", "/")
            if not rel_posix:
                continue
            fpath = root_resolved / rel_posix
            if fpath.is_symlink() and not _is_safe_in_repo_symlink(fpath, root_resolved):
                continue
            if fpath.is_file():
                try:
                    line_cnt = len(fpath.read_bytes().splitlines())
                except OSError:
                    line_cnt = 1
                changed.setdefault(rel_posix, set()).update(range(1, max(1, line_cnt) + 1))
    return changed
