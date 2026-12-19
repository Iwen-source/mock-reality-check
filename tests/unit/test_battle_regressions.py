"""Regression tests for real-world edge cases discovered during multi-repo battle testing."""

from __future__ import annotations

import os
from pathlib import Path

from mrc.discover import discover_repo
from mrc.mutator import _safe_cleanup_sandbox
from mrc.py_auditor import audit_python_tests
from mrc.py_indexer import index_python_sources
from mrc.ts_auditor import audit_ts_tests
from mrc.ts_indexer import index_ts_sources


def test_ts_playwright_destructured_params_braceless_arrows_and_regex_quotes(tmp_path: Path):
    (tmp_path / "tsconfig.json").write_text(
        '{\n  "compilerOptions": {\n    "paths": { "@/*": ["./*"] }\n  }\n}\n',
        encoding="utf-8",
    )
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    (lib_dir / "config.ts").write_text(
        "export const API_CONFIG = { key: '' };\n"
        "export function classify(code: number): string { return code === 200 ? 'ok' : 'err'; }\n",
        encoding="utf-8",
    )
    test_dir = tmp_path / "tests"
    test_dir.mkdir()
    (test_dir / "edge.spec.ts").write_text(
        "import { test, it, expect, vi } from 'vitest';\n"
        "import { classify } from '@/lib/config';\n\n"
        "vi.mock('@/lib/config', () => ({\n"
        "  get API_CONFIG() { return { key: 'fake' }; },\n"
        "  classify: (c: number) => (c === 200 ? 'ok' : 'err'),\n"
        "}));\n\n"
        "async function helperAudit(p: any) {\n"
        "  expect(p).toEqual({ ready: true });\n"
        "}\n\n"
        "test('playwright destructured param + local helper', async ({ page }) => {\n"
        "  await helperAudit({ ready: true });\n"
        "});\n\n"
        "it('braceless arrow + regex with single quote and paren', () =>\n"
        "  expect(/emit\\('pipelineError'/.test(\"emit('pipelineError'\")).toBe(true));\n\n"
        "it('determinism call equality is not tautology', () => {\n"
        "  expect(classify(200)).toBe(classify(200));\n"
        "});\n\n"
        "it('template literal containing fake it() is ignored', () => {\n"
        "  const snippet = `it('inner', () => { expect(true).toBe(true); })`;\n"
        "  expect(snippet.length).toBeGreaterThan(10);\n"
        "});\n\n"
        "it('dangling expect without matcher IS caught as MRC006', () => {\n"
        "  expect(1 + 1);\n"
        "});\n",
        encoding="utf-8",
    )

    layout = discover_repo(tmp_path)
    idx = index_ts_sources(tmp_path, layout.ts_sources)
    res = audit_ts_tests(tmp_path, layout.ts_tests, idx)

    # Exactly 1 finding: the dangling `expect(1 + 1);` test! Zero false positives on the other 4 tests or `@/lib/config` mock!
    assert len(res.findings) == 1
    assert res.findings[0].rule_id == "MRC006"
    assert "dangling" in res.findings[0].test_name


def test_py_validator_smoke_test_without_mocks_not_flagged_as_hollow(tmp_path: Path):
    pkg = tmp_path / "app"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "schema.py").write_text("def validate_manifest(d: dict) -> None:\n    assert 'id' in d\n", encoding="utf-8")
    tdir = tmp_path / "tests"
    tdir.mkdir()
    (tdir / "test_smoke.py").write_text(
        "import json\n"
        "from app.schema import validate_manifest\n\n"
        "def test_valid_json_parses():\n"
        "    json.loads('{\"id\": 1}')\n\n"
        "def test_manifest_validator_accepts_minimal():\n"
        "    validate_manifest({'id': 'ok'})\n",
        encoding="utf-8",
    )
    layout = discover_repo(tmp_path)
    idx = index_python_sources(tmp_path, layout.py_sources)
    res = audit_python_tests(tmp_path, layout.py_tests, idx)
    assert res.findings == []


def test_safe_cleanup_sandbox_never_deletes_junction_target_contents(tmp_path: Path):
    real_data = tmp_path / "real_data"
    real_data.mkdir()
    precious = real_data / "keep.txt"
    precious.write_text("DO_NOT_DELETE", encoding="utf-8")

    run_sb = tmp_path / "sandbox_run"
    (run_sb / "repo").mkdir(parents=True)
    jpath = run_sb / "repo" / "data"

    if os.name == "nt":
        import subprocess

        subprocess.run(["cmd", "/c", "mklink", "/J", str(jpath), str(real_data)], check=True, capture_output=True)
    else:
        os.symlink(real_data, jpath, target_is_directory=True)

    _safe_cleanup_sandbox(run_sb, [jpath])
    assert not run_sb.exists()
    assert precious.is_file()
    assert precious.read_text(encoding="utf-8") == "DO_NOT_DELETE"
