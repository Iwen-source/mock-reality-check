"""Manifest synchronization and DSH plugin adapter tests."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import mrc

ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / "skills" / "mock-reality-check"


def _load_json(rel: str) -> dict:
    return json.loads((ROOT / rel).read_text(encoding="utf-8"))


def test_package_declares_dsh_bundle_and_matching_patch_id():
    pkg = _load_json("package.json")
    patch_rel = ((pkg.get("dsh") or {}).get("bundle") or {}).get("patch")
    assert patch_rel == "./cordis.patch.yml"
    assert (ROOT / patch_rel).is_file()
    assert (ROOT / pkg["main"]).is_file()

    patch_text = (ROOT / "cordis.patch.yml").read_text(encoding="utf-8")
    ids = re.findall(r"^\s*-?\s*id:\s*(\S+)\s*$", patch_text, re.M)
    assert ids == [pkg["name"]]
    assert "dsh-plugin" in pkg.get("keywords", [])

    files = pkg.get("files", [])
    for pattern in ("!**/__pycache__", "!**/*.pyc", "!**/*.egg-info", "!**/*.egg-info/**"):
        assert pattern in files


def test_all_six_manifest_versions_and_schemas_stay_in_sync():
    pkg = _load_json("package.json")
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m_ver = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)
    assert m_ver is not None
    assert re.search(r'(?m)^license\s*=\s*"MIT"\s*$', pyproject) is not None

    root_plugin = _load_json("plugin.json")
    claude_plugin = _load_json(".claude-plugin/plugin.json")
    marketplace = _load_json(".claude-plugin/marketplace.json")

    expected = pkg["version"]
    assert mrc.__version__ == expected
    assert m_ver.group(1) == expected
    assert root_plugin["version"] == expected
    assert "skills" not in root_plugin  # Antigravity discovers skills/ by directory convention
    assert claude_plugin["version"] == expected
    assert marketplace["metadata"]["version"] == expected
    assert marketplace["plugins"][0]["version"] == expected
    assert (SKILL_DIR / "SKILL.md").is_file()


def test_skill_md_locator_forbids_dot_fallback():
    text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert not re.search(r'(?m)^\s*"\."(?:;\s*do|,)?\s*$', text)
    assert "只允许执行来自下方受信任技能安装根的扫描器" in text
    # P2-02 ordering guard: all $HOME/... installed roots must appear before any ./... relative fallback
    home_positions = [m.start() for m in re.finditer(r'"\$HOME/[^"]+"', text)]
    rel_positions = [m.start() for m in re.finditer(r'"\./[^"]+"', text)]
    assert home_positions and rel_positions
    assert max(home_positions) < min(rel_positions)


def test_dsh_node_adapter_registers_skill_cleanly():
    node = shutil.which("node")
    if not node:
        pytest.skip("node executable not found on PATH")
    script = (
        "import { apply } from './dsh/index.js'\n"
        "const got = []\n"
        "const registry = { register: (s) => { got.push(s); return () => {} } }\n"
        "apply({ skills: registry })\n"
        "apply({ skills: registry })\n"
        "const errs = []\n"
        "apply({ logger: { error: (m) => errs.push(m) } })\n"
        "process.stdout.write(JSON.stringify({ got, errs }))\n"
    )
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert len(out["got"]) == 1  # WeakMap idempotency guard prevents duplicate registration
    skill = out["got"][0]
    assert skill["name"] == "mock-reality-check"
    assert "${CLAUDE_SKILL_DIR}" not in skill["content"]
    assert len(out["errs"]) == 1
