"""Streaming CSV/TSV writers in wide and long layouts."""

from __future__ import annotations

import csv
import math
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence, TextIO

from ydb.tools.metric_collector.lib.transform import MetricPoint


def format_timestamp_iso(ts_unix: float) -> str:
    dt = datetime.fromtimestamp(ts_unix, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def format_number(value: int | float | None) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if not math.isfinite(value):
        return ""
    if value == 0.0:
        return "0"
    abs_val = abs(value)
    if abs_val >= 1e12 or abs_val < 1e-4:
        return f"{value:.6g}"
    formatted = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if formatted == "-0" else formatted


def format_labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    return ",".join(f"{k}={labels[k]}" for k in sorted(labels))


def resolve_format(output: str, explicit_fmt: str | None) -> str:
    if explicit_fmt is not None:
        return explicit_fmt.lower()
    if output != "-" and output.lower().endswith(".tsv"):
        return "tsv"
    return "csv"


class TableWriter:
    """Streaming CSV/TSV writer with flush-per-sample durability."""

    def __init__(
        self,
        stream: TextIO,
        *,
        fmt: str = "csv",
        layout: str = "wide",
        owns_stream: bool = False,
        err_stream: TextIO | None = None,
    ) -> None:
        self._stream = stream
        self._owns_stream = owns_stream
        self._err = err_stream if err_stream is not None else sys.stderr
        self.fmt = fmt
        self.layout = layout
        delimiter = "\t" if fmt == "tsv" else ","
        self._csv = csv.writer(stream, delimiter=delimiter, lineterminator="\n")
        self._header_written = False
        self._wide_columns: list[str] = []
        self._warned_extra_columns: set[str] = set()
        self.rows_written = 0

    @classmethod
    def open(
        cls,
        output: str,
        *,
        fmt: str | None = None,
        layout: str = "wide",
        out_stream: TextIO | None = None,
        err_stream: TextIO | None = None,
    ) -> "TableWriter":
        resolved_fmt = resolve_format(output, fmt)
        if output == "-":
            return cls(
                out_stream if out_stream is not None else sys.stdout,
                fmt=resolved_fmt,
                layout=layout,
                owns_stream=False,
                err_stream=err_stream,
            )
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = path.open("w", encoding="utf-8", newline="")
        return cls(
            fh,
            fmt=resolved_fmt,
            layout=layout,
            owns_stream=True,
            err_stream=err_stream,
        )

    def write_sample(
        self,
        *,
        timestamp_unix: float,
        elapsed_s: float,
        points: Sequence[MetricPoint],
    ) -> None:
        ts_str = format_timestamp_iso(timestamp_unix)
        elapsed_str = f"{elapsed_s:.3f}"

        if self.layout == "long":
            if not self._header_written:
                self._csv.writerow(
                    ["timestamp", "elapsed_s", "target", "metric", "labels", "kind", "value"]
                )
                self._header_written = True
            for pt in points:
                self._csv.writerow(
                    [
                        ts_str,
                        elapsed_str,
                        pt.target,
                        pt.column,
                        format_labels(pt.labels),
                        pt.kind,
                        format_number(pt.value),
                    ]
                )
                self.rows_written += 1
            self._stream.flush()
            return

        # Wide layout
        if not self._header_written:
            seen: dict[str, int] = {}
            self._wide_columns = []
            for pt in points:
                col = pt.column
                if col in seen:
                    seen[col] += 1
                    col = f"{col}#{seen[col]}"
                else:
                    seen[col] = 1
                self._wide_columns.append(col)
            self._csv.writerow(["timestamp", "elapsed_s", *self._wide_columns])
            self._header_written = True

        values_by_col: dict[str, str] = {}
        seen_now: dict[str, int] = {}
        for pt in points:
            col = pt.column
            if col in seen_now:
                seen_now[col] += 1
                col = f"{col}#{seen_now[col]}"
            else:
                seen_now[col] = 1
            if col not in self._wide_columns:
                if col not in self._warned_extra_columns:
                    self._warned_extra_columns.add(col)
                    self._err.write(
                        f"warning: skipping dynamically appeared column {col!r} in wide layout "
                        "(use --layout long or aggregate to capture dynamic series)\n"
                    )
                    self._err.flush()
                continue
            values_by_col[col] = format_number(pt.value)

        row = [ts_str, elapsed_str] + [values_by_col.get(col, "") for col in self._wide_columns]
        self._csv.writerow(row)
        self.rows_written += 1
        self._stream.flush()

    def close(self) -> None:
        if self._owns_stream:
            self._stream.close()

    def __enter__(self) -> "TableWriter":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
