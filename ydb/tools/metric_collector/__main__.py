"""Entrypoint for `python3 -m ydb.tools.metric_collector` and `ya` PY3_PROGRAM."""

import sys

from ydb.tools.metric_collector.lib.cli import main


if __name__ == "__main__":
    sys.exit(main())
