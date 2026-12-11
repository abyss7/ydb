"""Polling loop with monotonic scheduling and graceful shutdown."""

from __future__ import annotations

import signal
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, TextIO

from ydb.tools.metric_collector.lib.fetcher import (
    CountersFetcher,
    FetchError,
    TargetSnapshot,
    required_counter_groups,
)
from ydb.tools.metric_collector.lib.spec import CollectorConfig, ConfigError
from ydb.tools.metric_collector.lib.transform import MetricEvaluator
from ydb.tools.metric_collector.lib.writer import TableWriter


@dataclass
class CollectionStats:
    samples: int = 0
    rows_written: int = 0
    errors: int = 0
    elapsed_s: float = 0.0


def validate_config(cfg: CollectorConfig) -> None:
    if not cfg.targets:
        raise ConfigError("At least one target URL (--url) is required")
    if not cfg.metrics:
        raise ConfigError("At least one metric selector (-m/--metric or config metrics) is required")
    if cfg.interval <= 0:
        raise ConfigError(f"Interval must be positive, got {cfg.interval}")
    if cfg.duration is not None and cfg.duration < 0:
        raise ConfigError(f"Duration must be non-negative, got {cfg.duration}")
    if cfg.count is not None and cfg.count <= 0:
        raise ConfigError(f"Count must be positive, got {cfg.count}")
    if cfg.timeout <= 0:
        raise ConfigError(f"Timeout must be positive, got {cfg.timeout}")


def run_collection(
    cfg: CollectorConfig,
    *,
    fetcher: CountersFetcher | None = None,
    writer: TableWriter | None = None,
    stop_event: threading.Event | None = None,
    install_signals: bool = True,
    out_stream: TextIO | None = None,
    err_stream: TextIO | None = None,
    now_monotonic: Callable[[], float] = time.monotonic,
    now_unix: Callable[[], float] = time.time,
) -> CollectionStats:
    validate_config(cfg)
    err = err_stream if err_stream is not None else sys.stderr
    stop = stop_event if stop_event is not None else threading.Event()

    if fetcher is None:
        fetcher = CountersFetcher(
            timeout=cfg.timeout,
            headers=cfg.headers,
            insecure=cfg.insecure,
            ca_file=cfg.ca_file,
        )

    groups = required_counter_groups(cfg.metrics)
    evaluator = MetricEvaluator(cfg.metrics)
    stats = CollectionStats()

    prev_sigint = None
    prev_sigterm = None
    if install_signals and threading.current_thread() is threading.main_thread():
        def _handle_signal(signum, _frame):
            stop.set()

        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

    owns_writer = writer is None
    if writer is None:
        writer = TableWriter.open(
            cfg.output,
            fmt=cfg.fmt,
            layout=cfg.layout,
            out_stream=out_stream,
            err_stream=err,
        )

    start_mono = now_monotonic()
    deadline_mono = (start_mono + cfg.duration) if cfg.duration is not None else None
    next_tick = start_mono
    attempts = 0

    try:
        while not stop.is_set():
            tick_mono = now_monotonic()
            if deadline_mono is not None and attempts > 0 and tick_mono >= deadline_mono:
                break
            attempts += 1

            snapshots: list[TargetSnapshot] = []
            for target in cfg.targets:
                if stop.is_set():
                    break
                try:
                    snap = fetcher.fetch_target(target, groups=groups, private=cfg.private)
                    snapshots.append(snap)
                except FetchError as exc:
                    stats.errors += 1
                    err.write(f"warning: {exc}\n")
                    err.flush()
                    snapshots.append(
                        TargetSnapshot(
                            target=target,
                            timestamp_unix=now_unix(),
                            timestamp_monotonic=now_monotonic(),
                            sensors=[],
                            failed=True,
                        )
                    )

            if stop.is_set() and not snapshots:
                break

            all_failed = bool(snapshots) and all(s.failed for s in snapshots)
            if not (all_failed and stats.samples == 0 and cfg.layout == "wide"):
                sample_unix = snapshots[-1].timestamp_unix if snapshots else now_unix()
                sample_elapsed = max(0.0, now_monotonic() - start_mono)
                points = evaluator.evaluate(snapshots)
                writer.write_sample(
                    timestamp_unix=sample_unix,
                    elapsed_s=sample_elapsed,
                    points=points,
                )
                stats.samples += 1

            if cfg.count is not None and attempts >= cfg.count:
                break

            next_tick += cfg.interval
            now = now_monotonic()
            if next_tick < now:
                # Never pile up catch-up polls after a slow scrape.
                next_tick = now

            if deadline_mono is not None and next_tick >= deadline_mono:
                break

            wait_s = next_tick - now
            if wait_s > 0 and stop.wait(wait_s):
                break
    finally:
        stats.rows_written = writer.rows_written
        stats.elapsed_s = max(0.0, now_monotonic() - start_mono)
        if owns_writer:
            writer.close()
        if install_signals and threading.current_thread() is threading.main_thread():
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)

    return stats
