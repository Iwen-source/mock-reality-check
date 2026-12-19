#!/usr/bin/env python3
"""Entrypoint for mock-reality-check CLI."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mrc.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
