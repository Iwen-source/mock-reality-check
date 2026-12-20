"""Regression tests for P0-06 (unknowns counting, unified checked_mocks, zero-finding caveats)."""

from __future__ import annotations

import json
from pathlib import Path

from mrc.cli import main


def test_p0_06_unknowns_counted_and_zero_finding_report_has_caveat(tmp_path: Path) -> None:
    repo = tmp_path / "unknowns_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "src").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")

    # 1. Valid source + syntax-error source
    (repo / "app" / "svc.py").write_text(
        "def get_user(uid: int) -> dict:\n    return {'id': uid}\n",
        encoding="utf-8",
    )
    (repo / "app" / "broken.py").write_text("def oops(:\n    pass\n", encoding="utf-8")

    # 2. Test with dynamic/unknown payload variable (not a literal dict)
    (repo / "tests" / "test_svc.py").write_text(
        "from unittest.mock import patch\n"
        "from app import svc\n\n"
        "def _make_payload():\n"
        "    return {'id': 1}\n\n"
        "def test_dynamic_payload():\n"
        "    dyn = _make_payload()\n"
        "    with patch('app.svc.get_user', autospec=True, return_value=dyn):\n"
        "        res = svc.get_user(1)\n"
        "        assert res['id'] == 1\n",
        encoding="utf-8",
    )

    # 3. TS test with unresolved mock target
    (repo / "src" / "client.test.ts").write_text(
        "import { describe, it, expect, vi } from 'vitest';\n"
        "const unknownFn = vi.fn();\n"
        "describe('client', () => {\n"
        "  it('runs', () => {\n"
        "    unknownFn.mockReturnValue({ ok: true });\n"
        "    expect(unknownFn().ok).toBe(true);\n"
        "  });\n"
        "});\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "out_unk"
    code = main(["scan", str(repo), "--out", str(out_dir)])
    assert code == 0

    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    metrics = data["metrics"]
    unk = metrics.get("unknown_counts", {})
    assert unk.get("parse_failed_files", 0) >= 1
    assert unk.get("unknown_payloads", 0) >= 1
    assert unk.get("ts_unresolved_mocks", 0) >= 1
    assert metrics.get("total_unknowns", 0) >= 3
    # Unified checked_mocks counts attempted mocks across both Py (1) and TS (1)
    assert metrics["checked_mocks"] >= 2
    assert "resolved_mocks" in metrics

    md = (out_dir / "report.md").read_text(encoding="utf-8")
    assert "不在本次结论覆盖范围内" in md
    assert "未解析" in md
