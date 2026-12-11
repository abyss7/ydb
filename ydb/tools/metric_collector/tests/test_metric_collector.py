"""Unit and local HTTP integration tests for ydb.tools.metric_collector."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from ydb.tools.metric_collector.lib.cli import main
from ydb.tools.metric_collector.lib.collector import run_collection
from ydb.tools.metric_collector.lib.fetcher import (
    CountersFetcher,
    SensorSample,
    TargetSnapshot,
    build_counters_url,
    parse_monlib_json,
    required_counter_groups,
)
from ydb.tools.metric_collector.lib.spec import (
    CollectorConfig,
    ConfigError,
    TargetSpec,
    load_json_config,
    parse_metric_spec,
    parse_target_spec,
)
from ydb.tools.metric_collector.lib.transform import MetricEvaluator, histogram_quantile
from ydb.tools.metric_collector.lib.writer import TableWriter, format_number


class SpecParsingTests(unittest.TestCase):
    def test_parse_selector_with_alias_and_ops(self):
        spec = parse_metric_spec("user_cpu:counters=utils,execpool=User,sensor=ElapsedMicrosec@rate")
        self.assertEqual(spec.name, "user_cpu")
        self.assertTrue(spec.explicit_name)
        self.assertEqual(spec.mode, "rate")
        self.assertEqual(spec.exact_counters_group(), "utils")
        self.assertTrue(
            spec.matches({"counters": "utils", "execpool": "User", "sensor": "ElapsedMicrosec"})
        )
        self.assertFalse(
            spec.matches({"counters": "utils", "execpool": "System", "sensor": "ElapsedMicrosec"})
        )

    def test_parse_selector_regex_and_negation(self):
        spec = parse_metric_spec(
            "pool_cpu:counters=utils,execpool=~User|System,sensor!=Ignored@sum@rate"
        )
        self.assertEqual(spec.aggregate, "sum")
        self.assertEqual(spec.mode, "rate")
        self.assertTrue(spec.matches({"counters": "utils", "execpool": "User", "sensor": "A"}))
        self.assertFalse(spec.matches({"counters": "utils", "execpool": "IO", "sensor": "A"}))
        self.assertFalse(spec.matches({"counters": "utils", "execpool": "User", "sensor": "Ignored"}))

    def test_parse_selector_preserves_colons_in_values(self):
        spec = parse_metric_spec("counters=utils,host=127.0.0.1:8765,sensor=Foo")
        self.assertFalse(spec.explicit_name)
        self.assertTrue(spec.matches({"counters": "utils", "host": "127.0.0.1:8765", "sensor": "Foo"}))

    def test_parse_selector_inline_quantiles(self):
        spec = parse_metric_spec("lat:counters=ydb,name=latency@p50@p99")
        self.assertEqual(spec.quantiles, (0.5, 0.99))
        self.assertFalse(spec.include_count)

        spec_with_count = parse_metric_spec("lat:counters=ydb,name=latency@p95@count")
        self.assertEqual(spec_with_count.quantiles, (0.95,))
        self.assertTrue(spec_with_count.include_count)

    def test_parse_target_spec(self):
        t1 = parse_target_spec("http://localhost:8765")
        self.assertEqual(t1.url, "http://localhost:8765")
        self.assertEqual(t1.name, "localhost_8765")

        t2 = parse_target_spec("static=http://127.0.0.1:8765/")
        self.assertEqual(t2.name, "static")
        self.assertEqual(t2.url, "http://127.0.0.1:8765")

        t3 = parse_target_spec("localhost:8765")
        self.assertEqual(t3.url, "http://localhost:8765")

    def test_load_json_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "cfg.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "targets": [{"name": "n1", "url": "http://localhost:8765"}],
                        "interval": 0.5,
                        "duration": 10,
                        "format": "tsv",
                        "layout": "wide",
                        "metrics": [
                            {
                                "name": "cpu",
                                "labels": {"counters": "utils", "execpool": {"=~": "User|System"}, "sensor": "ElapsedMicrosec"},
                                "mode": "rate",
                                "scale": 1e-6,
                                "aggregate": "sum",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_json_config(cfg_path)
            self.assertEqual(len(cfg.targets), 1)
            self.assertEqual(cfg.targets[0].name, "n1")
            self.assertEqual(cfg.interval, 0.5)
            self.assertEqual(cfg.duration, 10.0)
            self.assertEqual(cfg.fmt, "tsv")
            self.assertEqual(len(cfg.metrics), 1)
            self.assertEqual(cfg.metrics[0].scale, 1e-6)
            self.assertEqual(cfg.metrics[0].aggregate, "sum")

    def test_invalid_selector_raises(self):
        with self.assertRaises(ConfigError):
            parse_metric_spec("not_a_matcher")

    def test_example_config_is_valid(self):
        example = Path(__file__).resolve().parents[1] / "examples" / "execpool_and_memory.json"
        cfg = load_json_config(example)
        self.assertEqual(len(cfg.targets), 1)
        self.assertGreaterEqual(len(cfg.metrics), 4)


class FetcherTests(unittest.TestCase):
    def test_required_counter_groups_optimization(self):
        m1 = parse_metric_spec("counters=utils,sensor=A")
        m2 = parse_metric_spec("counters=kqp,sensor=B")
        m3 = parse_metric_spec("counters=utils,sensor=C")
        self.assertEqual(required_counter_groups([m1, m2, m3]), ["utils", "kqp"])

        m_any = parse_metric_spec("sensor=A")
        self.assertIsNone(required_counter_groups([m1, m_any]))

    def test_build_counters_url(self):
        self.assertEqual(build_counters_url("http://localhost:8765/"), "http://localhost:8765/counters/json")
        self.assertEqual(
            build_counters_url("http://localhost:8765", "utils", private=True),
            "http://localhost:8765/counters/counters=utils/json?@private=1",
        )
        self.assertEqual(
            build_counters_url("http://localhost:8765", "pqproxy|writeInfo"),
            "http://localhost:8765/counters/counters=pqproxy%7CwriteInfo/json",
        )

    def test_parse_monlib_json_injects_subgroup_label(self):
        payload = json.dumps(
            {
                "sensors": [
                    {
                        "kind": "RATE",
                        "labels": {"execpool": "User", "sensor": "ElapsedMicrosec"},
                        "value": 500,
                    }
                ]
            }
        )
        sensors = parse_monlib_json(payload, injected_group="utils")
        self.assertEqual(len(sensors), 1)
        self.assertEqual(sensors[0].labels["counters"], "utils")
        self.assertEqual(sensors[0].kind, "RATE")
        self.assertEqual(sensors[0].value, 500)


class TransformTests(unittest.TestCase):
    def test_rate_delta_and_counter_reset(self):
        spec_rate = parse_metric_spec("cpu_rate:counters=utils,sensor=Elapsed@auto")
        spec_raw = parse_metric_spec("cpu_raw:counters=utils,sensor=Elapsed@raw")
        spec_delta = parse_metric_spec("cpu_delta:counters=utils,sensor=Elapsed@delta")
        evaluator = MetricEvaluator([spec_rate, spec_raw, spec_delta])
        target = TargetSpec(name="n1", url="http://localhost:8765")

        def snap(t_mono: float, val: int) -> TargetSnapshot:
            return TargetSnapshot(
                target=target,
                timestamp_unix=1700000000.0 + t_mono,
                timestamp_monotonic=t_mono,
                sensors=[
                    SensorSample(
                        kind="RATE",
                        labels={"counters": "utils", "sensor": "Elapsed"},
                        value=val,
                    )
                ],
            )

        p1 = evaluator.evaluate([snap(10.0, 1000)])
        self.assertIsNone(p1[0].value)  # first rate sample is empty
        self.assertEqual(p1[1].value, 1000)
        self.assertIsNone(p1[2].value)

        p2 = evaluator.evaluate([snap(12.0, 1500)])
        self.assertAlmostEqual(p2[0].value, 250.0)
        self.assertEqual(p2[1].value, 1500)
        self.assertEqual(p2[2].value, 500)

        # Simulate counter reset (value drops below previous)
        p3 = evaluator.evaluate([snap(14.0, 200)])
        self.assertIsNone(p3[0].value)
        self.assertEqual(p3[1].value, 200)
        self.assertIsNone(p3[2].value)

        p4 = evaluator.evaluate([snap(16.0, 400)])
        self.assertAlmostEqual(p4[0].value, 100.0)
        self.assertEqual(p4[2].value, 200)

    def test_histogram_quantile_and_hist_rate(self):
        q50 = histogram_quantile([10.0, 20.0, 50.0], [5, 5, 0], 0, 0.5)
        self.assertAlmostEqual(q50, 10.0)

        q75 = histogram_quantile([10.0, 20.0, 50.0], [5, 5, 0], 0, 0.75)
        self.assertAlmostEqual(q75, 15.0)

        q99_inf = histogram_quantile([10.0, 20.0], [1, 1], 8, 0.99)
        self.assertAlmostEqual(q99_inf, 20.0)

        spec = parse_metric_spec("lat:counters=ydb,name=query_lat@p50@p95@count")
        evaluator = MetricEvaluator([spec])
        target = TargetSpec(name="n1", url="http://localhost:8765")

        def hsnap(t_mono: float, buckets: list[int], inf: int = 0) -> TargetSnapshot:
            return TargetSnapshot(
                target=target,
                timestamp_unix=1700000000.0 + t_mono,
                timestamp_monotonic=t_mono,
                sensors=[
                    SensorSample(
                        kind="HIST_RATE",
                        labels={"counters": "ydb", "name": "query_lat"},
                        hist={"bounds": [10.0, 20.0, 100.0], "buckets": buckets, "inf": inf},
                    )
                ],
            )

        first = evaluator.evaluate([hsnap(1.0, [10, 10, 0])])
        self.assertTrue(all(pt.value is None for pt in first))

        second = evaluator.evaluate([hsnap(2.0, [15, 15, 0])])
        by_col = {pt.column: pt.value for pt in second}
        self.assertEqual(by_col["lat.count"], 10)
        self.assertAlmostEqual(by_col["lat.p50"], 10.0)
        self.assertAlmostEqual(by_col["lat.p95"], 19.0)

    def test_wildcard_expansion_and_aggregation(self):
        spec_expand = parse_metric_spec("pool:counters=utils,execpool=~User|System,sensor=Threads")
        spec_sum = parse_metric_spec("total:counters=utils,execpool=~User|System,sensor=Threads@sum")
        evaluator = MetricEvaluator([spec_expand, spec_sum])
        target = TargetSpec(name="n1", url="http://localhost:8765")
        snap = TargetSnapshot(
            target=target,
            timestamp_unix=1700000000.0,
            timestamp_monotonic=1.0,
            sensors=[
                SensorSample(kind="GAUGE", labels={"counters": "utils", "execpool": "User", "sensor": "Threads"}, value=4),
                SensorSample(kind="GAUGE", labels={"counters": "utils", "execpool": "System", "sensor": "Threads"}, value=2),
            ],
        )
        points = evaluator.evaluate([snap])
        by_col = {pt.column: pt.value for pt in points}
        self.assertEqual(by_col["pool[execpool=System]"], 2)
        self.assertEqual(by_col["pool[execpool=User]"], 4)
        self.assertEqual(by_col["total"], 6)

    def test_merged_histogram_sum_and_summary(self):
        spec_hist = parse_metric_spec("lat:counters=ydb,name=latency@sum@p50@count")
        spec_sum = parse_metric_spec("s:counters=utils,sensor=MemSummary")
        evaluator = MetricEvaluator([spec_hist, spec_sum])
        target = TargetSpec(name="n1", url="http://localhost:8765")
        snap = TargetSnapshot(
            target=target,
            timestamp_unix=1700000000.0,
            timestamp_monotonic=1.0,
            sensors=[
                SensorSample(
                    kind="HIST",
                    labels={"counters": "ydb", "pool": "a", "name": "latency"},
                    hist={"bounds": [10.0, 20.0], "buckets": [4, 0], "inf": 0},
                ),
                SensorSample(
                    kind="HIST",
                    labels={"counters": "ydb", "pool": "b", "name": "latency"},
                    hist={"bounds": [10.0, 20.0], "buckets": [0, 4], "inf": 0},
                ),
                SensorSample(
                    kind="DSUMMARY",
                    labels={"counters": "utils", "sensor": "MemSummary"},
                    summary={"count": 3, "min": 1.0, "max": 5.0, "last": 4.0, "sum": 10.0},
                ),
            ],
        )
        points = evaluator.evaluate([snap])
        by_col = {pt.column: pt.value for pt in points}
        self.assertEqual(by_col["lat.count"], 8)
        self.assertAlmostEqual(by_col["lat.p50"], 10.0)
        self.assertEqual(by_col["s.count"], 3)
        self.assertEqual(by_col["s.max"], 5.0)

    def test_multi_target_prefixes_columns(self):
        spec = parse_metric_spec("rss:counters=utils,sensor=Rss")
        evaluator = MetricEvaluator([spec])
        snaps = [
            TargetSnapshot(
                target=TargetSpec("static", "http://localhost:8765"),
                timestamp_unix=1.0,
                timestamp_monotonic=1.0,
                sensors=[SensorSample(kind="GAUGE", labels={"counters": "utils", "sensor": "Rss"}, value=100)],
            ),
            TargetSnapshot(
                target=TargetSpec("dynamic", "http://localhost:8766"),
                timestamp_unix=1.0,
                timestamp_monotonic=1.0,
                sensors=[SensorSample(kind="GAUGE", labels={"counters": "utils", "sensor": "Rss"}, value=200)],
            ),
        ]
        by_col = {pt.column: pt.value for pt in evaluator.evaluate(snaps)}
        self.assertEqual(by_col, {"static.rss": 100, "dynamic.rss": 200})


class WriterTests(unittest.TestCase):
    def test_format_number(self):
        self.assertEqual(format_number(None), "")
        self.assertEqual(format_number(42), "42")
        self.assertEqual(format_number(0.0), "0")
        self.assertEqual(format_number(1.250000), "1.25")
        self.assertEqual(format_number(float("nan")), "")

    def test_wide_and_long_tsv(self):
        from ydb.tools.metric_collector.lib.transform import MetricPoint

        buf = io.StringIO()
        writer = TableWriter(buf, fmt="tsv", layout="wide")
        writer.write_sample(
            timestamp_unix=1700000000.5,
            elapsed_s=0.0,
            points=[
                MetricPoint("n1", "cpu", {}, "RATE", 1.5),
                MetricPoint("n1", "rss", {}, "GAUGE", 1024),
            ],
        )
        lines = buf.getvalue().splitlines()
        self.assertEqual(lines[0], "timestamp\telapsed_s\tcpu\trss")
        self.assertTrue(lines[1].endswith("\t0.000\t1.5\t1024"))


class MockYdbdServerTests(unittest.TestCase):
    """End-to-end tests against a local HTTP server mimicking ydbd monlib endpoints."""

    def setUp(self) -> None:
        self.state: dict[str, Any] = {"tick": 0, "requests": []}
        state = self.state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                state["requests"].append(self.path)
                if self.path.startswith("/counters/counters=empty/json"):
                    self.send_response(204)
                    self.end_headers()
                    return

                tick = state["tick"]
                if self.path.startswith("/counters/counters=utils/json"):
                    # Mimic real monlib behavior: subgroup endpoint omits "counters": "utils".
                    body = {
                        "sensors": [
                            {
                                "kind": "RATE",
                                "labels": {"execpool": "User", "sensor": "ElapsedMicrosec"},
                                "value": 1_000_000 + tick * 500_000,
                            },
                            {
                                "kind": "GAUGE",
                                "labels": {"sensor": "Process/AnonRssSize"},
                                "value": 100_000_000 + tick * 1_000_000,
                            },
                        ]
                    }
                    state["tick"] += 1
                elif self.path.startswith("/counters/json"):
                    body = {
                        "sensors": [
                            {
                                "kind": "RATE",
                                "labels": {"counters": "utils", "execpool": "User", "sensor": "ElapsedMicrosec"},
                                "value": 1_000_000 + tick * 500_000,
                            },
                            {
                                "kind": "GAUGE",
                                "labels": {"counters": "utils", "sensor": "Process/AnonRssSize"},
                                "value": 100_000_000 + tick * 1_000_000,
                            },
                            {
                                "kind": "HIST_RATE",
                                "labels": {"counters": "ydb", "name": "query.latency_ms"},
                                "hist": {
                                    "bounds": [1.0, 10.0, 100.0],
                                    "buckets": [10 * (tick + 1), 10 * (tick + 1), 0],
                                    "inf": 0,
                                },
                            },
                        ]
                    }
                    state["tick"] += 1
                else:
                    self.send_response(404)
                    self.end_headers()
                    return

                encoded = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def test_cli_list_subcommand(self):
        out = io.StringIO()
        err = io.StringIO()
        rc = main(
            ["list", "--url", f"http://127.0.0.1:{self.port}", "--group", "utils", "--grep", "elapsed"],
            out_stream=out,
            err_stream=err,
        )
        self.assertEqual(rc, 0, err.getvalue())
        output = out.getvalue()
        self.assertIn("RATE", output)
        self.assertIn("counters=utils,execpool=User,sensor=ElapsedMicrosec", output)
        self.assertEqual(self.state["requests"], ["/counters/counters=utils/json"])

    def test_cli_collect_wide_csv_uses_subgroup_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_csv = Path(tmp) / "metrics.csv"
            err = io.StringIO()
            rc = main(
                [
                    "collect",
                    "--url",
                    f"http://127.0.0.1:{self.port}",
                    "--interval",
                    "0.05",
                    "--count",
                    "3",
                    "-m",
                    "user_cpu:counters=utils,execpool=User,sensor=ElapsedMicrosec@rate",
                    "-m",
                    "rss:counters=utils,sensor=Process/AnonRssSize",
                    "-o",
                    str(out_csv),
                ],
                err_stream=err,
            )
            self.assertEqual(rc, 0, err.getvalue())
            # Verify subgroup optimization was used instead of full /counters/json
            self.assertEqual(
                self.state["requests"],
                [
                    "/counters/counters=utils/json",
                    "/counters/counters=utils/json",
                    "/counters/counters=utils/json",
                ],
            )
            with out_csv.open(encoding="utf-8") as fh:
                rows = list(csv.reader(fh))
            self.assertEqual(rows[0], ["timestamp", "elapsed_s", "user_cpu", "rss"])
            self.assertEqual(len(rows), 4)  # header + 3 samples
            self.assertEqual(rows[1][2], "")  # first rate is empty
            self.assertEqual(rows[1][3], "100000000")
            self.assertGreater(float(rows[2][2]), 0.0)
            self.assertEqual(rows[2][3], "101000000")
            self.assertEqual(rows[3][3], "102000000")

    def test_cli_collect_long_tsv_with_histogram(self):
        out = io.StringIO()
        err = io.StringIO()
        rc = main(
            [
                "--url",
                f"http://127.0.0.1:{self.port}",
                "--interval",
                "0.05",
                "--count",
                "2",
                "--format",
                "tsv",
                "--layout",
                "long",
                "-m",
                "lat:name=query.latency_ms@p50@count",
                "-o",
                "-",
                "-q",
            ],
            out_stream=out,
            err_stream=err,
        )
        self.assertEqual(rc, 0, err.getvalue())
        rows = list(csv.reader(io.StringIO(out.getvalue()), delimiter="\t"))
        self.assertEqual(rows[0], ["timestamp", "elapsed_s", "target", "metric", "labels", "kind", "value"])
        # 2 samples * 2 sub-metrics (.count and .p50) = 4 data rows
        self.assertEqual(len(rows), 5)
        second_sample = {r[3]: r[6] for r in rows[3:]}
        self.assertEqual(second_sample["lat.count"], "20")
        self.assertEqual(second_sample["lat.p50"], "1")

    def test_empty_204_group_returns_no_sensors(self):
        fetcher = CountersFetcher(timeout=2.0)
        snap = fetcher.fetch_target(TargetSpec("n1", f"http://127.0.0.1:{self.port}"), groups=["empty"])
        self.assertEqual(snap.sensors, [])

    def test_stop_event_terminates_cleanly(self):
        stop = threading.Event()
        stop.set()
        buf = io.StringIO()
        cfg = CollectorConfig(
            targets=[TargetSpec("n1", f"http://127.0.0.1:{self.port}")],
            metrics=[parse_metric_spec("rss:counters=utils,sensor=Process/AnonRssSize")],
            interval=1.0,
            output="-",
        )
        stats = run_collection(
            cfg,
            stop_event=stop,
            install_signals=False,
            out_stream=buf,
            err_stream=io.StringIO(),
        )
        self.assertEqual(stats.samples, 0)
        self.assertEqual(stats.errors, 0)

    def test_initial_fetch_error_does_not_lock_bad_header_or_hang(self):
        buf = io.StringIO()
        err = io.StringIO()
        cfg = CollectorConfig(
            targets=[TargetSpec("n1", f"http://127.0.0.1:{self.port}")],
            metrics=[parse_metric_spec("missing:counters=nonexistent,sensor=Foo")],
            interval=0.01,
            count=2,
            output="-",
        )
        stats = run_collection(
            cfg,
            install_signals=False,
            out_stream=buf,
            err_stream=err,
        )
        self.assertEqual(stats.samples, 0)
        self.assertEqual(stats.errors, 2)
        self.assertEqual(buf.getvalue(), "")
        self.assertIn("HTTP 404", err.getvalue())


if __name__ == "__main__":
    unittest.main()
