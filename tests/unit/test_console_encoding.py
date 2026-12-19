"""回归 Windows ASCII/CP1252 管道输出失败。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("encoding", ["ascii", "cp1252"])
def test_explain_uses_utf8_for_redirected_output(encoding):
    root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, str(root / "skills/mock-reality-check/scripts/mrc.py"),
         "explain", "--rule", "MRC002"],
        cwd=root,
        env={**os.environ, "PYTHONIOENCODING": encoding, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert "返回契约" in proc.stdout.decode("utf-8")
