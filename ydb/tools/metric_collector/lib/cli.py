"""Command-line interface for ydb metric_collector."""

from __future__ import annotations

import argparse
import re
import sys
from typing import Sequence, TextIO

from ydb.tools.metric_collector.lib.collector import run_collection
from ydb.tools.metric_collector.lib.fetcher import CountersFetcher, FetchError, SensorSample
from ydb.tools.metric_collector.lib.spec import (
    VALID_FORMATS,
    VALID_LAYOUTS,
    VALID_MODES,
    CollectorConfig,
    ConfigError,
    load_json_config,
    parse_metric_spec,
    parse_quantiles,
    parse_target_spec,
)
from ydb.tools.metric_collector.lib.writer import format_labels


def _parse_headers(raw_headers: Sequence[str], token: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = token if " " in token else f"Bearer {token}"
    for item in raw_headers:
        if ":" not in item:
            raise ConfigError(f"Invalid --header {item!r}; expected 'Name: Value'")
        key, value = item.split(":", 1)
        key = key.strip()
        if not key:
            raise ConfigError(f"Empty header name in {item!r}")
        headers[key] = value.strip()
    return headers


def _add_http_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--url",
        action="append",
        default=[],
        metavar="[NAME=]URL",
        help="YDB monitoring base URL (e.g. http://localhost:8765 or static=http://localhost:8765). Repeatable.",
    )
    parser.add_argument(
        "--private",
        action="store_true",
        default=None,
        help="Include private monlib counters (?@private=1).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="HTTP request timeout in seconds (default: 5.0).",
    )
    parser.add_argument(
        "--header",
        action="append",
        default=[],
        metavar="NAME:VALUE",
        help="Extra HTTP request header. Repeatable.",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Authorization token (sent as 'Authorization: Bearer <token>' unless scheme is included).",
    )
    parser.add_argument(
        "--insecure",
        action="store_true",
        default=None,
        help="Disable TLS certificate verification for HTTPS monitoring endpoints.",
    )
    parser.add_argument(
        "--ca-file",
        default=None,
        help="Path to CA certificate bundle for HTTPS monitoring endpoints.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="metric_collector",
        description="Collect selected YDB monitoring counters into CSV/TSV for plotting.",
    )
    subparsers = parser.add_subparsers(dest="command")

    # `collect` subcommand
    collect_p = subparsers.add_parser(
        "collect",
        help="Periodically poll selected counters and write CSV/TSV.",
        description=(
            "Periodically poll selected YDB monlib counters and write flat CSV/TSV rows.\n"
            "Stops after --duration / --count or gracefully on Ctrl+C."
        ),
    )
    _add_http_options(collect_p)
    collect_p.add_argument(
        "-c",
        "--config",
        default=None,
        help="Path to JSON configuration file defining targets, metrics, and options.",
    )
    collect_p.add_argument(
        "-m",
        "--metric",
        action="append",
        default=[],
        metavar="[ALIAS:]LABEL=VAL,...[@OP]",
        help=(
            "Metric selector, e.g. 'user_cpu:counters=utils,execpool=User,sensor=ElapsedMicrosec@rate'. "
            "Supports =, !=, =~, !~ and trailing @raw/@rate/@delta/@sum/@avg/@min/@max/@p50/@p95/@p99/@count. "
            "Repeatable."
        ),
    )
    collect_p.add_argument(
        "-i",
        "--interval",
        type=float,
        default=None,
        help="Polling interval in seconds (default: 1.0).",
    )
    collect_p.add_argument(
        "-d",
        "--duration",
        type=float,
        default=None,
        help="Total collection duration in seconds (default: until Ctrl+C).",
    )
    collect_p.add_argument(
        "-n",
        "--count",
        type=int,
        default=None,
        help="Maximum number of samples to collect.",
    )
    collect_p.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output file path, or '-' for stdout (default: '-').",
    )
    collect_p.add_argument(
        "-f",
        "--format",
        dest="fmt",
        choices=VALID_FORMATS,
        default=None,
        help="Output format: csv or tsv (default: inferred from output extension, else csv).",
    )
    collect_p.add_argument(
        "--layout",
        choices=VALID_LAYOUTS,
        default=None,
        help="Table layout: 'wide' (one column per metric, default) or 'long' (tidy rows).",
    )
    collect_p.add_argument(
        "--mode",
        dest="rate_mode",
        choices=VALID_MODES,
        default=None,
        help="Default value mode for metrics: auto (RATE->per-sec, GAUGE->raw), raw, rate, or delta.",
    )
    collect_p.add_argument(
        "--quantiles",
        default=None,
        help="Default quantiles for histograms, comma-separated (default: 0.5,0.95,0.99).",
    )
    collect_p.add_argument(
        "--no-hist-count",
        action="store_true",
        default=False,
        help="Do not emit '.count' column for histogram metrics.",
    )
    collect_p.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        default=False,
        help="Suppress completion summary on stderr.",
    )

    # `list` subcommand
    list_p = subparsers.add_parser(
        "list",
        help="Discover available counter labels on a running ydbd node.",
        description="Fetch a single snapshot from ydbd and print matching counter selectors.",
    )
    _add_http_options(list_p)
    list_p.add_argument(
        "-g",
        "--group",
        action="append",
        default=[],
        help="Limit query to specific top-level 'counters' subgroup(s) (e.g. utils, kqp, tablets, ydb).",
    )
    list_p.add_argument(
        "--grep",
        default=None,
        help="Case-insensitive regex filter applied to formatted selector string.",
    )
    list_p.add_argument(
        "--kind",
        default=None,
        help="Filter by monlib sensor kind (e.g. GAUGE, RATE, HIST_RATE).",
    )
    list_p.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of matching sensors to display (0 = unlimited).",
    )

    return parser


def _build_collector_config(args: argparse.Namespace) -> CollectorConfig:
    cfg = load_json_config(args.config) if args.config else CollectorConfig()

    if args.rate_mode is not None:
        cfg.rate_mode = args.rate_mode
    if args.quantiles is not None:
        cfg.quantiles = parse_quantiles(args.quantiles)
    if args.no_hist_count:
        cfg.include_count = False
    if args.interval is not None:
        cfg.interval = args.interval
    if args.duration is not None:
        cfg.duration = args.duration
    if args.count is not None:
        cfg.count = args.count
    if args.timeout is not None:
        cfg.timeout = args.timeout
    if args.private is not None:
        cfg.private = args.private
    if args.output is not None:
        cfg.output = args.output
    if args.fmt is not None:
        cfg.fmt = args.fmt
    if args.layout is not None:
        cfg.layout = args.layout
    if args.insecure is not None:
        cfg.insecure = args.insecure
    if args.ca_file is not None:
        cfg.ca_file = args.ca_file

    cli_headers = _parse_headers(args.header, args.token)
    cfg.headers.update(cli_headers)

    if args.url:
        cfg.targets = [parse_target_spec(raw, idx) for idx, raw in enumerate(args.url)]

    for raw_metric in args.metric:
        cfg.metrics.append(
            parse_metric_spec(
                raw_metric,
                default_mode=cfg.rate_mode,
                default_quantiles=cfg.quantiles,
                default_include_count=cfg.include_count,
            )
        )

    return cfg


def _format_sensor_preview(sensor: SensorSample) -> str:
    if sensor.hist is not None:
        bounds = sensor.hist.get("bounds", [])
        buckets = sensor.hist.get("buckets", [])
        total = sum(buckets) + sensor.hist.get("inf", 0)
        return f"hist(buckets={len(bounds)},total={total})"
    if sensor.summary is not None:
        return f"summary(count={sensor.summary.get('count', 0)},last={sensor.summary.get('last', '')})"
    if sensor.log_hist is not None:
        return f"log_hist(buckets={len(sensor.log_hist.get('buckets', []))})"
    return f"value={sensor.value}"


def _run_list(args: argparse.Namespace, out: TextIO, err: TextIO) -> int:
    if not args.url:
        raise ConfigError("At least one --url is required for 'list'")
    headers = _parse_headers(args.header, args.token)
    fetcher = CountersFetcher(
        timeout=args.timeout if args.timeout is not None else 5.0,
        headers=headers,
        insecure=bool(args.insecure),
        ca_file=args.ca_file,
    )
    groups = args.group if args.group else None
    pattern = re.compile(args.grep, re.IGNORECASE) if args.grep else None
    kind_filter = args.kind.upper() if args.kind else None

    shown = 0
    for idx, raw_url in enumerate(args.url):
        target = parse_target_spec(raw_url, idx)
        snapshot = fetcher.fetch_target(target, groups=groups, private=bool(args.private))
        sensors = sorted(snapshot.sensors, key=lambda s: s.identity())
        for sensor in sensors:
            if kind_filter and sensor.kind != kind_filter:
                continue
            selector = format_labels(sensor.labels)
            if pattern and not pattern.search(selector):
                continue
            prefix = f"{target.name}\t" if len(args.url) > 1 else ""
            out.write(f"{prefix}{sensor.kind:<10} {selector}  {_format_sensor_preview(sensor)}\n")
            shown += 1
            if args.limit > 0 and shown >= args.limit:
                return 0
    if shown == 0:
        err.write("No matching sensors found.\n")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    out_stream: TextIO | None = None,
    err_stream: TextIO | None = None,
) -> int:
    out = out_stream if out_stream is not None else sys.stdout
    err = err_stream if err_stream is not None else sys.stderr
    parser = build_parser()
    args_list = list(sys.argv[1:] if argv is None else argv)

    # Allow omitting 'collect' when flags like --url / -m / -c are passed directly.
    if args_list and args_list[0] not in ("collect", "list", "-h", "--help"):
        args_list = ["collect", *args_list]
    elif not args_list:
        parser.print_help(err)
        return 2

    args = parser.parse_args(args_list)
    try:
        if args.command == "list":
            return _run_list(args, out, err)
        if args.command == "collect":
            cfg = _build_collector_config(args)
            stats = run_collection(cfg, out_stream=out, err_stream=err)
            if not args.quiet:
                dest = "stdout" if cfg.output == "-" else cfg.output
                err.write(
                    f"Collected {stats.samples} sample(s) ({stats.rows_written} row(s), "
                    f"{stats.errors} error(s)) in {stats.elapsed_s:.2f}s -> {dest}\n"
                )
            return 0
        parser.print_help(err)
        return 2
    except (ConfigError, FetchError) as exc:
        err.write(f"error: {exc}\n")
        return 1
