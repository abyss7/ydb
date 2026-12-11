#!/usr/bin/env python3
"""Standalone entrypoint: python3 ydb/tools/metric_collector/metric_collector.py ..."""

import sys
from pathlib import Path

if __package__ in (None, ""):
    # Allow running directly from a repo checkout without setting PYTHONPATH.
    repo_root = str(Path(__file__).resolve().parents[3])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)

from ydb.tools.metric_collector.lib.cli import main


if __name__ == "__main__":
    sys.exit(main())
