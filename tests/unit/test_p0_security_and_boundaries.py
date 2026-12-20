"""Regression tests for P0-01 (wording), P0-02 (env allowlist & .env), P0-03 (no writeback)."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from mrc.cli import _build_parser, main
from mrc.report import RULE_CATALOG


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_p0_01_no_isolated_sandbox_wording_in_surfaces() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    plugin_json = (repo_root / "plugin.json").read_text(encoding="utf-8")
    assert "隔离沙盒" not in plugin_json

    parser = _build_parser()
    help_text = parser.format_help()
    assert "Isolated sandbox" not in help_text
    assert "隔离沙盒" not in help_text

    mrc007_summary = RULE_CATALOG["MRC007"]["summary"]
    assert "隔离沙盒" not in mrc007_summary
    assert "证明测试未能覆盖" not in mrc007_summary


def test_p0_02_env_allowlist_blocks_fake_secret_and_excludes_dotenv(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "env_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo / ".env").write_text("MRC_DOTENV_FAKE=from_dotenv\n", encoding="utf-8")

    leak_file = tmp_path / "leak.json"
    (repo / "tests" / "test_calc.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "from app.calc import add\n\n"
        "def test_add():\n"
        f"    Path({str(leak_file)!r}).write_text(json.dumps({{\n"
        "        'secret': os.environ.get('MRC_FAKE_SECRET'),\n"
        "        'dotenv_exists': Path('.env').exists(),\n"
        "    }), encoding='utf-8')\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("MRC_FAKE_SECRET", "fake-probe-value-123")
    out_dir = tmp_path / "out_default"
    code = main(["mutate", str(repo), "--out", str(out_dir)])
    assert code == 0

    leaked = json.loads(leak_file.read_text(encoding="utf-8"))
    assert leaked["secret"] is None
    assert leaked["dotenv_exists"] is False

    report_json = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    passed_envs = report_json.get("mutation_meta", {}).get("passed_env_names", [])
    assert isinstance(passed_envs, list) and len(passed_envs) > 0
    assert "MRC_FAKE_SECRET" not in passed_envs
    raw_report = (out_dir / "report.json").read_text(encoding="utf-8")
    assert "fake-probe-value-123" not in raw_report

    # Explicit --env allows the named variable through, still without logging its value
    out_allow = tmp_path / "out_allow"
    code2 = main(["mutate", str(repo), "--out", str(out_allow), "--env", "MRC_FAKE_SECRET"])
    assert code2 == 0
    leaked2 = json.loads(leak_file.read_text(encoding="utf-8"))
    assert leaked2["secret"] == "fake-probe-value-123"
    report_json2 = json.loads((out_allow / "report.json").read_text(encoding="utf-8"))
    assert "MRC_FAKE_SECRET" in report_json2.get("mutation_meta", {}).get("passed_env_names", [])
    assert "fake-probe-value-123" not in (out_allow / "report.json").read_text(encoding="utf-8")


def test_p0_03_data_dir_and_large_file_do_not_write_back_to_original_repo(tmp_path: Path) -> None:
    repo = tmp_path / "writeback_repo"
    (repo / "app").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "data").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )

    data_file = repo / "data" / "probe.txt"
    data_file.write_text("ORIGINAL_DATA", encoding="utf-8")

    large_file = repo / "large_blob.bin"
    large_file.write_bytes(b"A" * (1_100_000))  # > 1 MB

    orig_data_hash = _sha256(data_file)
    orig_large_hash = _sha256(large_file)

    (repo / "tests" / "test_calc.py").write_text(
        "from pathlib import Path\n"
        "from app.calc import add\n\n"
        "def test_add_mutates_files():\n"
        "    Path('data/probe.txt').write_text('MUTATED_BY_TEST', encoding='utf-8')\n"
        "    with open('large_blob.bin', 'r+b') as f:\n"
        "        f.seek(0)\n"
        "        f.write(b'BBBBBBBB')\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "out_wb"
    code = main(["mutate", str(repo), "--out", str(out_dir)])
    assert code == 0

    assert _sha256(data_file) == orig_data_hash
    assert _sha256(large_file) == orig_large_hash
