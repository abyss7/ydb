"""Live YDB cluster runner for TPC-H SF50 memory-scheduler showcase & Monte-Carlo suites.

Executes the exact deterministic scenarios (S1..S5b) and stochastic Monte-Carlo episodes
(MC1..MC5) from `tpch.showcase` against a real YDB cluster via the `ydb` CLI, while
sampling live KQP memory and spilling counters (`/counters/counters=kqp/json`) at 250 ms
intervals to capture true concurrent `disk_peak` and per-pool `MemoryUsage` peaks.

Python 3.9+ stdlib-only (does NOT require `libsimulator_api.so`).

Example (dry-run):
  PYTHONPATH=$PWD/ydb/core/kqp/runtime/scheduler/ut/simulator/bench \\
    python3 -B -m tpch.live_runner --dry-run --table-path tpch/sf50/ --scenario core

Example (live cluster):
  PYTHONPATH=$PWD/ydb/core/kqp/runtime/scheduler/ut/simulator/bench \\
    python3 -B -m tpch.live_runner \\
      --endpoint grpc://localhost:2136 \\
      --database /Root/test \\
      --table-path tpch/sf50/ \\
      --mon-url http://localhost:8765 \\
      --label "CPP_PATCH | Branch" \\
      --setup-pools --pool-mode uncapped \\
      --scenario core
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path
import random
import re
import shlex
import statistics
import subprocess
import sys
import threading
import time
from typing import Any, Optional
import urllib.error
import urllib.request

GIB = 1024 ** 3
MIB = 1024 ** 2

ALL_21_QUERIES = [q for q in range(1, 23) if q != 21]
MEDIUM_QUERIES = [3, 5, 14, 16, 18, 19]
SMALL_MANDATORY_QUERIES = [2, 3, 8, 12, 14]
HEAVY_QUERIES = [4, 7, 9, 10, 13, 20, 22]

DEFAULT_NON_SPILLABLE_PRAGMA = 'PRAGMA ydb.EnableSpillingNodes = "None";'


@dataclass(frozen=True)
class LiveQuerySpec:
    qid: int
    query: int
    pool: str
    at: float
    spillable: bool = True
    role: str = ""


@dataclass(frozen=True)
class ScenarioSpec:
    name: str
    title: str
    queries: list[LiveQuerySpec]
    expected_fail_ids: set[int] = field(default_factory=set)
    seed: Optional[int] = None


def default_queries_dir() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "ydb/library/benchmarks/queries/tpch/ydb"
        if candidate.is_dir():
            return candidate
    return Path("ydb/library/benchmarks/queries/tpch/ydb")


def build_deterministic_scenarios() -> dict[str, ScenarioSpec]:
    return {
        "S1": ScenarioSpec(
            name="S1",
            title="Same-Pool FCFS Lock-In vs Per-Query Quota (Q4@0 + Q9@0 + Q5@0 + Mandatory Q18@24s in 'prod')",
            queries=[
                LiveQuerySpec(1, 4, "prod", 0.0, True, "spill"),
                LiveQuerySpec(2, 9, "prod", 0.0, True, "spill"),
                LiveQuerySpec(3, 5, "prod", 0.0, True, "spill"),
                LiveQuerySpec(4, 18, "prod", 24.0, False, "mand_med"),
            ],
        ),
        "S2": ScenarioSpec(
            name="S2",
            title="Same-Pool 20 GiB Spill Survival vs Runaway Query (Innocent Q13@0 + Q10@0 + Runaway Q4@10s in 'prod')",
            queries=[
                LiveQuerySpec(1, 13, "prod", 0.0, True, "spill"),
                LiveQuerySpec(2, 10, "prod", 0.0, True, "spill"),
                LiveQuerySpec(3, 4, "prod", 10.0, False, "runaway"),
            ],
            expected_fail_ids={3},
        ),
        "S3a": ScenarioSpec(
            name="S3a",
            title="Per-Query Water-Filling in One Pool (Runaway Q4@0 + Mandatory Q18@5s + Medium Q3@8s & Q16@10s in 'prod')",
            queries=[
                LiveQuerySpec(1, 4, "prod", 0.0, False, "runaway"),
                LiveQuerySpec(2, 18, "prod", 5.0, False, "mand_med"),
                LiveQuerySpec(3, 3, "prod", 8.0, True, "medium"),
                LiveQuerySpec(4, 16, "prod", 10.0, True, "medium"),
            ],
            expected_fail_ids={1},
        ),
        "S3b": ScenarioSpec(
            name="S3b",
            title="Pure Spillable Same-Pool Stream (Heavy Q13@0 + Medium Q3@8s + Q14@10s + Q16@14s in 'prod')",
            queries=[
                LiveQuerySpec(1, 13, "prod", 0.0, True, "heavy"),
                LiveQuerySpec(2, 3, "prod", 8.0, True, "medium"),
                LiveQuerySpec(3, 14, "prod", 10.0, True, "medium"),
                LiveQuerySpec(4, 16, "prod", 14.0, True, "medium"),
            ],
        ),
        "S4-day": ScenarioSpec(
            name="S4-day",
            title="Cross-Pool Catch-22 Day ('prod': Q13@0 + Q10@0 vs 'adhoc': Runaway Q22@10s)",
            queries=[
                LiveQuerySpec(1, 13, "prod", 0.0, True, "prod"),
                LiveQuerySpec(2, 10, "prod", 0.0, True, "prod"),
                LiveQuerySpec(3, 22, "adhoc", 10.0, False, "adhoc_runaway"),
            ],
            expected_fail_ids={3},
        ),
        "S4-night": ScenarioSpec(
            name="S4-night",
            title="Cross-Pool Catch-22 Night ('prod' alone while 'adhoc' is idle: Q13@0 + Q10@0 + Q3@25s)",
            queries=[
                LiveQuerySpec(1, 13, "prod", 0.0, True, "prod"),
                LiveQuerySpec(2, 10, "prod", 0.0, True, "prod"),
                LiveQuerySpec(3, 3, "prod", 25.0, True, "prod"),
            ],
        ),
        "S5a": ScenarioSpec(
            name="S5a",
            title="Wave Burst Across Pools (Long Q9@0 + Q10@0 in 'batch' hit by 2xQ16@35s in 'front')",
            queries=[
                LiveQuerySpec(1, 9, "batch", 0.0, True, "batch"),
                LiveQuerySpec(2, 10, "batch", 0.0, True, "batch"),
                LiveQuerySpec(3, 16, "front", 35.0, True, "front"),
                LiveQuerySpec(4, 16, "front", 35.0, True, "front"),
            ],
        ),
        "S5b": ScenarioSpec(
            name="S5b",
            title="Model-Only Mid-Probe Eviction Motivation (Q9@0 in 'batch' -> 2x Mandatory Q18@95s in 'vip')",
            queries=[
                LiveQuerySpec(1, 9, "batch", 0.0, True, "batch"),
                LiveQuerySpec(2, 18, "vip", 95.0, False, "vip"),
                LiveQuerySpec(3, 18, "vip", 95.0, False, "vip"),
            ],
        ),
    }


def build_mc_episode(suite: str, seed: int) -> ScenarioSpec:
    """Generates the exact same query arrival schedule as `tpch.showcase` for a given seed."""
    if suite == "MC1":
        rng = random.Random(101000 + seed)
        qs = rng.sample(ALL_21_QUERIES, 10)
        t = 0.0
        specs = []
        for idx, q in enumerate(qs, 1):
            if idx > 1:
                t += rng.expovariate(1.0 / 13.0)
            role = "medium" if q in MEDIUM_QUERIES else "other"
            specs.append(LiveQuerySpec(idx, q, "prod", round(t, 2), True, role))
        return ScenarioSpec(
            name=f"MC1_seed{seed:02d}",
            title=f"MC1 seed={seed} (All-21 Poisson stream in 'prod', 100% spillable)",
            queries=specs,
            seed=seed,
        )

    if suite == "MC2":
        rng = random.Random(202000 + seed)
        heavies = rng.sample(HEAVY_QUERIES, 2)
        meds = rng.sample(MEDIUM_QUERIES, 4)
        events = [
            (heavies[0], round(rng.uniform(0.0, 3.0), 2), "heavy"),
            (heavies[1], round(rng.uniform(2.0, 18.0), 2), "heavy"),
        ]
        t = rng.uniform(5.0, 15.0)
        for mq in meds:
            events.append((mq, round(t, 2), "medium"))
            t += rng.expovariate(1.0 / 14.0)
        events.sort(key=lambda x: x[1])
        specs = [
            LiveQuerySpec(idx, q, "prod", at, True, cls)
            for idx, (q, at, cls) in enumerate(events, 1)
        ]
        return ScenarioSpec(
            name=f"MC2_seed{seed:02d}",
            title=f"MC2 seed={seed} (2 Heavy + 4 Medium 100% spillable in 'prod')",
            queries=specs,
            seed=seed,
        )

    if suite == "MC3":
        rng = random.Random(303000 + seed)
        sp1 = rng.choice(HEAVY_QUERIES)
        sp2 = rng.choice([q for q in MEDIUM_QUERIES + HEAVY_QUERIES if q != sp1])
        mand_m = rng.choice(SMALL_MANDATORY_QUERIES)
        runaway_h = rng.choice(HEAVY_QUERIES)
        events = [
            (sp1, round(rng.uniform(0.0, 12.0), 2), True, "spill"),
            (sp2, round(rng.uniform(0.0, 20.0), 2), True, "spill"),
            (mand_m, round(rng.uniform(3.0, 25.0), 2), False, "mand_med"),
            (runaway_h, round(rng.uniform(2.0, 22.0), 2), False, "runaway"),
        ]
        events.sort(key=lambda x: x[1])
        specs = []
        fail_ids: set[int] = set()
        for idx, (q, at, sp, role) in enumerate(events, 1):
            specs.append(LiveQuerySpec(idx, q, "prod", at, sp, role))
            if role == "runaway":
                fail_ids.add(idx)
        return ScenarioSpec(
            name=f"MC3_seed{seed:02d}",
            title=f"MC3 seed={seed} (2 spillable + 1 mandatory medium + 1 heavy runaway in 'prod')",
            queries=specs,
            expected_fail_ids=fail_ids,
            seed=seed,
        )

    if suite == "MC4":
        rng = random.Random(404000 + seed)
        p_heavies = rng.sample(HEAVY_QUERIES, 2)
        p_third = rng.choice([q for q in MEDIUM_QUERIES + HEAVY_QUERIES if q not in p_heavies])
        p_qs = p_heavies + [p_third]
        rng.shuffle(p_qs)
        events = []
        t = 0.0
        for i, q in enumerate(p_qs):
            if i > 0:
                t += rng.expovariate(1.0 / 8.0)
            events.append((q, "prod", round(t, 2), True, "prod"))
        if rng.random() < 0.60:
            aq1 = rng.choice(HEAVY_QUERIES)
            events.append((aq1, "adhoc", round(rng.uniform(3.0, 20.0), 2), False, "adhoc"))
            if rng.random() < 0.4:
                aq2 = rng.choice(MEDIUM_QUERIES)
                events.append((aq2, "adhoc", round(rng.uniform(5.0, 25.0), 2), True, "adhoc"))
        events.sort(key=lambda x: x[2])
        specs = []
        fail_ids = set()
        for idx, (q, pool, at, sp, role) in enumerate(events, 1):
            specs.append(LiveQuerySpec(idx, q, pool, at, sp, role))
            if not sp:
                fail_ids.add(idx)
        return ScenarioSpec(
            name=f"MC4_seed{seed:02d}",
            title=f"MC4 seed={seed} (Two-pool stochastic 'prod' + 'adhoc' burst/quiet)",
            queries=specs,
            expected_fail_ids=fail_ids,
            seed=seed,
        )

    if suite == "MC5":
        rng = random.Random(505000 + seed)
        b1 = rng.choice([7, 9, 10, 13, 20])
        b2 = rng.choice([3, 4, 5, 14, 19, 22])
        vip_at = round(rng.uniform(10.0, 95.0), 2)
        vip_qs = rng.choices([3, 5, 16, 18], k=2)
        events = [
            (b1, "batch", 0.0, True, "batch"),
            (b2, "batch", round(rng.uniform(0.0, 12.0), 2), True, "batch"),
            (vip_qs[0], "vip", vip_at, False, "vip"),
            (vip_qs[1], "vip", round(vip_at + rng.uniform(0.0, 3.0), 2), False, "vip"),
        ]
        events.sort(key=lambda x: x[2])
        specs = [
            LiveQuerySpec(idx, q, pool, at, sp, role)
            for idx, (q, pool, at, sp, role) in enumerate(events, 1)
        ]
        return ScenarioSpec(
            name=f"MC5_seed{seed:02d}",
            title=f"MC5 seed={seed} ('batch' background + urgent mandatory 'vip' burst)",
            queries=specs,
            seed=seed,
        )

    raise ValueError(f"Unknown Monte-Carlo suite: {suite}")


def resolve_scenarios(selection: str, seed_start: int, seeds: int) -> list[ScenarioSpec]:
    det = build_deterministic_scenarios()
    if selection == "core":
        return [det[k] for k in ("S1", "S2", "S3a", "S3b", "S4-day", "S4-night")]
    if selection == "showcase":
        return [det[k] for k in ("S1", "S2", "S3a", "S3b", "S4-day", "S4-night", "S5a", "S5b")]
    if selection == "S4":
        return [det["S4-day"], det["S4-night"]]
    if selection in det:
        return [det[selection]]
    if selection in ("MC1", "MC2", "MC3", "MC4", "MC5"):
        return [build_mc_episode(selection, s) for s in range(seed_start, seed_start + seeds)]
    raise ValueError(f"Unknown scenario '{selection}'")


def pool_name_for(logical: str, prefix: str) -> str:
    if not prefix or logical.startswith(prefix):
        return logical
    return f"{prefix}{logical}"


def normalize_table_path(table_path: str) -> str:
    cleaned = table_path.strip()
    if cleaned and not cleaned.endswith("/"):
        cleaned += "/"
    return cleaned


def render_query_sql(
    queries_dir: Path,
    query_num: int,
    table_path: str,
    spillable: bool,
    non_spillable_pragma: str,
    extra_pragmas: list[str],
) -> str:
    template_path = queries_dir / f"q{query_num}.sql"
    if not template_path.is_file():
        raise FileNotFoundError(f"Missing TPC-H SQL template: {template_path}")
    raw = template_path.read_text(encoding="utf-8")
    rendered = raw.replace("{path}", normalize_table_path(table_path))
    headers = list(extra_pragmas)
    if not spillable and non_spillable_pragma:
        headers.append(non_spillable_pragma)
    if headers:
        return "\n".join(headers) + "\n\n" + rendered
    return rendered


def fetch_kqp_counters(mon_url: str, timeout_s: float = 1.5) -> dict[str, int]:
    """Scrapes `/counters/counters=kqp/json` from `ydbd` monitoring HTTP port."""
    url = mon_url.rstrip("/") + "/counters/counters=kqp/json"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    snap: dict[str, int] = {
        "rm_memory_bytes": 0,
        "spill_compute_used_bytes": 0,
        "spill_channel_used_bytes": 0,
        "spill_total_used_bytes": 0,
        "spill_compute_nospace_errors": 0,
        "spill_channel_nospace_errors": 0,
    }
    for entry in payload.get("sensors", []):
        labels = entry.get("labels") or {}
        sensor = labels.get("sensor") or labels.get("name") or ""
        val = entry.get("value")
        if val is None:
            continue
        ival = int(val)
        if sensor == "RM/Memory":
            snap["rm_memory_bytes"] = ival
        elif sensor == "Spilling/Compute/TotalSpaceUsed":
            snap["spill_compute_used_bytes"] = ival
        elif sensor == "Spilling/Channel/TotalSpaceUsed":
            snap["spill_channel_used_bytes"] = ival
        elif sensor == "Spilling/Compute/NoSpaceErrors":
            snap["spill_compute_nospace_errors"] = ival
        elif sensor == "Spilling/Channel/NoSpaceErrors":
            snap["spill_channel_nospace_errors"] = ival
        elif sensor in ("MemoryUsage", "MemoryFairShare", "MemoryDemand", "MemoryLimit") and "pool" in labels:
            pool_id = str(labels["pool"])
            snap[f"{pool_id}_{sensor}"] = ival
    snap["spill_total_used_bytes"] = snap["spill_compute_used_bytes"] + snap["spill_channel_used_bytes"]
    return snap


class MetricsPoller:
    """Samples `/counters/counters=kqp/json` at 250 ms intervals during a scenario."""

    def __init__(self, mon_url: Optional[str], csv_path: Path, interval_s: float = 0.25):
        self.mon_url = mon_url
        self.csv_path = csv_path
        self.interval_s = interval_s
        self.samples: list[tuple[float, str, dict[str, int]]] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.errors = 0

    def start(self) -> None:
        if not self.mon_url:
            return
        self._thread = threading.Thread(target=self._loop, name="kqp-metrics-poller", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        assert self.mon_url is not None
        while not self._stop.is_set():
            t0 = time.monotonic()
            ts_unix = time.time()
            iso = datetime.fromtimestamp(ts_unix, tz=timezone.utc).isoformat().replace("+00:00", "Z")
            try:
                snap = fetch_kqp_counters(self.mon_url)
                self.samples.append((ts_unix, iso, snap))
            except Exception:
                self.errors += 1
            elapsed = time.monotonic() - t0
            self._stop.wait(max(0.02, self.interval_s - elapsed))

    def stop_and_write(self) -> dict[str, int]:
        if self._thread is not None:
            self._stop.set()
            self._thread.join(timeout=3.0)

        summary = {
            "disk_peak_bytes": 0,
            "compute_disk_peak_bytes": 0,
            "channel_disk_peak_bytes": 0,
            "rm_memory_peak_bytes": 0,
            "scheduler_memory_peak_bytes": 0,
            "samples_count": len(self.samples),
        }
        if not self.samples:
            return summary

        all_keys = sorted({k for _, _, snap in self.samples for k in snap})
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        with self.csv_path.open("w", newline="", encoding="utf-8") as fp:
            writer = csv.writer(fp)
            writer.writerow(["timestamp", "unix_ts", *all_keys])
            for ts_unix, iso, snap in self.samples:
                writer.writerow([iso, f"{ts_unix:.3f}", *[snap.get(k, 0) for k in all_keys]])
                summary["disk_peak_bytes"] = max(summary["disk_peak_bytes"], snap.get("spill_total_used_bytes", 0))
                summary["compute_disk_peak_bytes"] = max(
                    summary["compute_disk_peak_bytes"], snap.get("spill_compute_used_bytes", 0)
                )
                summary["channel_disk_peak_bytes"] = max(
                    summary["channel_disk_peak_bytes"], snap.get("spill_channel_used_bytes", 0)
                )
                summary["rm_memory_peak_bytes"] = max(
                    summary["rm_memory_peak_bytes"], snap.get("rm_memory_bytes", 0)
                )
                sched_sum = sum(v for k, v in snap.items() if k.endswith("_MemoryUsage"))
                summary["scheduler_memory_peak_bytes"] = max(summary["scheduler_memory_peak_bytes"], sched_sum)
        return summary

    def window_peak(self, key: str, t_start_unix: float, t_end_unix: float) -> int:
        return max(
            (snap.get(key, 0) for ts, _, snap in self.samples if t_start_unix - 0.3 <= ts <= t_end_unix + 0.3),
            default=0,
        )


def _iter_plan_nodes(node: dict[str, Any]):
    yield node
    for sub in node.get("Plans", []):
        yield from _iter_plan_nodes(sub)


def parse_diagnostics_file(diag_path: Path) -> dict[str, Any]:
    """Extracts server duration, stage memory peaks, and compute/channel spill bytes from `--stats full` JSON."""
    if not diag_path.is_file() or diag_path.stat().st_size == 0:
        return {}
    raw = json.loads(diag_path.read_text(encoding="utf-8"))
    out: dict[str, Any] = {
        "server_seconds": None,
        "compile_ms": 0,
        "compute_write": 0,
        "channel_write": 0,
        "plan_stage_peak_sum": 0,
        "plan_global_mem_peak": 0,
    }
    stats_text = raw.get("stats") or ""
    m_dur = re.search(r"(?m)^total_duration_us:\s*(\d+)", stats_text)
    if m_dur:
        out["server_seconds"] = int(m_dur.group(1)) / 1e6
    m_comp = re.search(r"compilation\s*\{\s*duration_us:\s*(\d+)", stats_text)
    if m_comp:
        out["compile_ms"] = round(int(m_comp.group(1)) / 1000)

    root = (raw.get("plan") or {}).get("Plan")
    if not root:
        return out

    seen_stage_ids: set[Any] = set()
    epoch_peaks: dict[int, int] = {}
    for node in _iter_plan_nodes(root):
        st = node.get("Stats")
        if not st or not st.get("Tasks"):
            continue
        phys_id = st.get("PhysicalStageId", node.get("PlanNodeId"))
        if phys_id in seen_stage_ids:
            continue
        seen_stage_ids.add(phys_id)
        out["compute_write"] += int((st.get("SpillingComputeBytes") or {}).get("Sum", 0))
        out["channel_write"] += int((st.get("SpillingChannelBytes") or {}).get("Sum", 0))
        stage_pk = int((st.get("MaxMemoryUsage") or {}).get("Sum", 0))
        epoch = int(st.get("BaseTimeMs", 0))
        epoch_peaks[epoch] = epoch_peaks.get(epoch, 0) + stage_pk
        for node_item in st.get("Nodes", []):
            for g in node_item.get("GlobalMemoryUsageMB", []):
                mb = int(g.get("MemQueryAllocated", 0))
                out["plan_global_mem_peak"] = max(out["plan_global_mem_peak"], mb * MIB)
    out["plan_stage_peak_sum"] = max(epoch_peaks.values(), default=0)
    return out


def classify_failure(returncode: int, stderr_text: str, stdout_text: str, timed_out: bool) -> str:
    if timed_out:
        return "timeout"
    if returncode == 0:
        return "ok"
    combined = f"{stderr_text}\n{stdout_text}".lower()
    disk_patterns = (
        "total size limit",
        "no space",
        "nospace",
        "spilling service",
        "exceeded max total size",
        "file spilling",
        "enospc",
        "too big file",
    )
    if any(p in combined for p in disk_patterns):
        return "disk_full"
    oom_patterns = (
        "memory limit exceeded",
        "not enough memory",
        "not_enough_memory",
        "cannot allocate memory",
        "allocation limit",
        "memory quota",
        "out of memory",
    )
    if any(p in combined for p in oom_patterns):
        return "oom"
    return f"err({returncode})"


def pool_limits_for_mode(pool_mode: str) -> dict[str, float]:
    if pool_mode == "uncapped":
        return {}
    if pool_mode == "static-s4":
        # 6.0 GiB / 14.4 GiB = 41.67%, 8.4 GiB / 14.4 GiB = 58.33%
        return {"prod": 41.67, "adhoc": 58.33}
    if pool_mode == "static-45":
        # 6.5 GiB / 14.4 GiB = 45.14%, 7.9 GiB / 14.4 GiB = 54.86%
        return {"prod": 45.14, "adhoc": 54.86}
    if pool_mode == "static-60":
        # 8.6 GiB / 14.4 GiB = 59.72%, 5.8 GiB / 14.4 GiB = 40.28%
        return {"prod": 59.72, "adhoc": 40.28}
    raise ValueError(f"Unknown --pool-mode: {pool_mode}")


def setup_resource_pools(
    *,
    ydb_bin: str,
    endpoint: str,
    database: str,
    logical_pools: set[str],
    pool_prefix: str,
    pool_mode: str,
    dry_run: bool,
) -> None:
    pct_map = pool_limits_for_mode(pool_mode)
    for logical in sorted(logical_pools):
        real_pool = pool_name_for(logical, pool_prefix)
        pct = pct_map.get(logical, -1.0)
        if pct >= 0:
            create_sql = (
                f"CREATE RESOURCE POOL `{real_pool}` WITH ("
                f"TOTAL_MEMORY_LIMIT_PERCENT_PER_NODE = {pct:.2f});"
            )
            alter_sql = (
                f"ALTER RESOURCE POOL `{real_pool}` SET ("
                f"TOTAL_MEMORY_LIMIT_PERCENT_PER_NODE = {pct:.2f});"
            )
        else:
            create_sql = f"CREATE RESOURCE POOL `{real_pool}`;"
            alter_sql = (
                f"ALTER RESOURCE POOL `{real_pool}` SET ("
                f"TOTAL_MEMORY_LIMIT_PERCENT_PER_NODE = -1);"
            )

        if dry_run:
            print(f"  [DRY-RUN DDL] {create_sql}  (fallback: {alter_sql})")
            continue

        cmd_create = [ydb_bin, "-e", endpoint, "-d", database, "sql", "-s", create_sql]
        proc = subprocess.run(cmd_create, capture_output=True, text=True)
        if proc.returncode == 0:
            continue

        # Pool already exists -> update or recreate if switching off static caps under RM mode.
        cmd_alter = [ydb_bin, "-e", endpoint, "-d", database, "sql", "-s", alter_sql]
        proc_alt = subprocess.run(cmd_alter, capture_output=True, text=True)
        if proc_alt.returncode != 0 and pct < 0:
            # When enable_compute_scheduler_memory=false, ensure no leftover static limit remains.
            if "already exists" in (proc.stderr + proc.stdout).lower():
                continue
            raise RuntimeError(
                f"Failed to configure resource pool {real_pool}:\n"
                f"CREATE stderr: {proc.stderr.strip()}\nALTER stderr: {proc_alt.stderr.strip()}"
            )
        elif proc_alt.returncode != 0:
            raise RuntimeError(
                f"Failed to set TOTAL_MEMORY_LIMIT_PERCENT_PER_NODE={pct:.2f} on {real_pool} "
                f"(note: static pool memory limits require enable_compute_scheduler_memory=true):\n"
                f"{proc_alt.stderr.strip()}"
            )


def wait_for_cluster_drain(mon_url: Optional[str], drain_timeout_s: float = 30.0) -> None:
    if not mon_url:
        return
    deadline = time.monotonic() + drain_timeout_s
    while time.monotonic() < deadline:
        try:
            snap = fetch_kqp_counters(mon_url)
            spill_used = snap.get("spill_total_used_bytes", 0)
            rm_used = snap.get("rm_memory_bytes", 0)
            sched_used = sum(v for k, v in snap.items() if k.endswith("_MemoryUsage"))
            if spill_used == 0 and rm_used < 64 * MIB and sched_used < 64 * MIB:
                return
        except Exception:
            return
        time.sleep(0.5)


def format_live_run(label: str, res: dict[str, Any], expected_fail_ids: set[int]) -> str:
    healthy_ok = all(
        (j["status"] == "ok") if j["id"] not in expected_fail_ids else (j["status"] != "ok")
        for j in res["queries"]
    )
    badge = "PASS" if healthy_ok else "FAIL"
    tot_sp = sum(j["compute_write"] + j["channel_write"] for j in res["queries"]) / GIB
    disk_pk = res.get("disk_peak", 0) / GIB
    qs = " | ".join(
        f"Q{j['query']}({j['pool']}):{j['status']}"
        f"[{j['seconds']:.1f}s,pk={j['peak']/GIB:.1f}G,sp={(j['compute_write']+j['channel_write'])/GIB:.1f}G]"
        for j in res["queries"]
    )
    return f"  [{badge}] {label:<28} | disk_pk={disk_pk:5.2f}G tot_sp={tot_sp:5.2f}G | {qs}"


def run_single_scenario(
    scenario: ScenarioSpec,
    *,
    args: argparse.Namespace,
    queries_dir: Path,
    scenario_dir: Path,
) -> dict[str, Any]:
    scenario_dir.mkdir(parents=True, exist_ok=True)
    rendered_jobs = []
    for spec in scenario.queries:
        real_pool = pool_name_for(spec.pool, args.pool_prefix)
        scaled_at = round(spec.at * args.time_scale, 3)
        tag = f"q{spec.qid:02d}_tpch{spec.query:02d}_{spec.pool}"
        sql_path = scenario_dir / f"{tag}.sql"
        diag_path = scenario_dir / f"{tag}.diag.json"
        stdout_path = scenario_dir / f"{tag}.stdout"
        stderr_path = scenario_dir / f"{tag}.stderr"
        sql_text = render_query_sql(
            queries_dir=queries_dir,
            query_num=spec.query,
            table_path=args.table_path,
            spillable=spec.spillable,
            non_spillable_pragma=args.non_spillable_pragma,
            extra_pragmas=args.extra_pragma,
        )
        sql_path.write_text(sql_text, encoding="utf-8")
        cmd = [
            args.ydb_bin,
            "-e",
            args.endpoint,
            "-d",
            args.database,
            "sql",
            "--resource-pool",
            real_pool,
            "-f",
            str(sql_path),
            "--stats",
            "full",
            "--format",
            "json-unicode",
            "--diagnostics-file",
            str(diag_path),
        ]
        rendered_jobs.append((spec, scaled_at, real_pool, cmd, diag_path, stdout_path, stderr_path))

    if args.dry_run:
        print(f"\n=== [DRY-RUN] {scenario.name}: {scenario.title} ===")
        for spec, scaled_at, real_pool, cmd, _, _, _ in rendered_jobs:
            mode = "spillable" if spec.spillable else "MANDATORY(no-spill)"
            print(f"  t={scaled_at:6.2f}s | id={spec.qid} Q{spec.query:<2d} pool={real_pool:<10} {mode:<19} | {shlex.join(cmd)}")
        return {
            "scenario": scenario.name,
            "dry_run": True,
            "queries": [asdict(s) for s in scenario.queries],
        }

    wait_for_cluster_drain(None if args.no_mon else args.mon_url, args.drain_timeout_sec)

    poller = MetricsPoller(None if args.no_mon else args.mon_url, scenario_dir / "metrics.csv")
    poller.start()

    t0_mono = time.monotonic()
    t0_unix = time.time()
    results_by_id: dict[int, dict[str, Any]] = {}
    lock = threading.Lock()

    def _worker(item) -> None:
        spec, scaled_at, real_pool, cmd, diag_path, stdout_path, stderr_path = item
        wait_s = (t0_mono + scaled_at) - time.monotonic()
        if wait_s > 0:
            time.sleep(wait_s)
        q_start_unix = time.time()
        q_start_mono = time.monotonic()
        timed_out = False
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=args.query_timeout_sec,
            )
            rc = proc.returncode
            out_txt = proc.stdout or ""
            err_txt = proc.stderr or ""
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            rc = -9
            out_txt = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            err_txt = (exc.stderr or "") if isinstance(exc.stderr, str) else "Query timed out"

        q_end_mono = time.monotonic()
        q_end_unix = time.time()
        wall_s = q_end_mono - q_start_mono
        stdout_path.write_text(out_txt, encoding="utf-8")
        stderr_path.write_text(err_txt, encoding="utf-8")

        status = classify_failure(rc, err_txt, out_txt, timed_out)
        diag = parse_diagnostics_file(diag_path) if status == "ok" else {}
        seconds = diag.get("server_seconds") or wall_s
        sampled_pool_pk = poller.window_peak(f"{real_pool}_MemoryUsage", q_start_unix, q_end_unix)
        sampled_rm_pk = poller.window_peak("rm_memory_bytes", q_start_unix, q_end_unix)
        peak_bytes = (
            diag.get("plan_stage_peak_sum")
            or sampled_pool_pk
            or diag.get("plan_global_mem_peak")
            or sampled_rm_pk
        )
        rec = {
            "id": spec.qid,
            "query": spec.query,
            "pool": spec.pool,
            "real_pool": real_pool,
            "at": scaled_at,
            "spillable": spec.spillable,
            "role": spec.role,
            "status": status,
            "returncode": rc,
            "seconds": round(float(seconds), 3),
            "wall_seconds": round(wall_s, 3),
            "compile_ms": diag.get("compile_ms", 0),
            "peak": int(peak_bytes),
            "sampled_pool_peak": int(sampled_pool_pk),
            "sampled_rm_peak": int(sampled_rm_pk),
            "compute_write": int(diag.get("compute_write", 0)),
            "channel_write": int(diag.get("channel_write", 0)),
            "stderr_head": "\n".join(err_txt.strip().splitlines()[:5]),
        }
        with lock:
            results_by_id[spec.qid] = rec

    threads = [
        threading.Thread(target=_worker, args=(item,), name=f"q-{item[0].qid}")
        for item in rendered_jobs
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    mon_summary = poller.stop_and_write()
    ordered_queries = [results_by_id[s.qid] for s in scenario.queries]

    # Fallback lower bound if monitoring HTTP endpoint was disabled/unreachable:
    fallback_disk = max((q["compute_write"] + q["channel_write"] for q in ordered_queries), default=0)
    disk_peak = mon_summary["disk_peak_bytes"] if mon_summary["samples_count"] > 0 else fallback_disk
    mem_peak = max(
        mon_summary["scheduler_memory_peak_bytes"],
        mon_summary["rm_memory_peak_bytes"],
        max((q["peak"] for q in ordered_queries), default=0),
    )

    episode = {
        "scenario": scenario.name,
        "title": scenario.title,
        "label": args.label,
        "seed": scenario.seed,
        "expected_fail_ids": sorted(scenario.expected_fail_ids),
        "started_at_utc": datetime.fromtimestamp(t0_unix, tz=timezone.utc).isoformat(),
        "wall_duration_s": round(time.monotonic() - t0_mono, 3),
        "peak": int(mem_peak),
        "disk_peak": int(disk_peak),
        "monitoring": mon_summary,
        "queries": ordered_queries,
    }
    (scenario_dir / "result.json").write_text(json.dumps(episode, indent=2), encoding="utf-8")
    return episode


def print_mc_aggregate(suite: str, label: str, episodes: list[dict[str, Any]]) -> None:
    n = len(episodes)
    if not n:
        return
    tot_sp = [
        sum(j["compute_write"] + j["channel_write"] for j in ep["queries"]) / GIB
        for ep in episodes
    ]
    dpk = [ep["disk_peak"] / GIB for ep in episodes]

    if suite in ("MC1", "MC2"):
        seeds_ok = sum(1 for ep in episodes if all(j["status"] == "ok" for j in ep["queries"]))
        df = sum(1 for ep in episodes for j in ep["queries"] if j["status"] == "disk_full")
        oom = sum(1 for ep in episodes for j in ep["queries"] if j["status"] not in ("ok", "disk_full"))
        med_sp = [
            (j["compute_write"] + j["channel_write"]) / GIB
            for ep in episodes
            for j in ep["queries"]
            if j["status"] == "ok" and (j["role"] == "medium" or j["query"] in MEDIUM_QUERIES)
        ]
        zero_med = sum(1 for x in med_sp if x < 0.05)
        med_txt = (
            f" | med_spill={statistics.mean(med_sp):.2f}G (zero={zero_med}/{len(med_sp)})"
            if med_sp
            else ""
        )
        print(
            f"\n[AGGREGATE {suite}] {label:<24} | pass_seeds={seeds_ok}/{n} "
            f"(disk_full={df}, oom={oom}){med_txt} "
            f"| tot_sp={statistics.mean(tot_sp):.2f}G | disk_pk={statistics.mean(dpk):.2f}G"
        )
    elif suite == "MC3":
        healthy_seeds = 0
        mand_ok = sp_ok = df = 0
        sp_vals = []
        r_pks = []
        for ep in episodes:
            healthy = [j for j in ep["queries"] if j["role"] != "runaway"]
            if all(j["status"] == "ok" for j in healthy):
                healthy_seeds += 1
            for j in ep["queries"]:
                if j["role"] == "mand_med" and j["status"] == "ok":
                    mand_ok += 1
                elif j["role"] == "spill":
                    if j["status"] == "ok":
                        sp_ok += 1
                        sp_vals.append((j["compute_write"] + j["channel_write"]) / GIB)
                    elif j["status"] == "disk_full":
                        df += 1
                elif j["role"] == "runaway":
                    r_pks.append(j["peak"] / GIB)
        print(
            f"\n[AGGREGATE MC3] {label:<24} | healthy_seeds={healthy_seeds}/{n} "
            f"| mand_med_ok={mand_ok}/{n} | spill_ok={sp_ok}/{2*n} (df={df}) "
            f"| runaway_pk={statistics.mean(r_pks or [0.0]):.2f}G "
            f"| sp_q_spill={statistics.mean(sp_vals or [0.0]):.2f}G "
            f"| disk_pk={statistics.mean(dpk):.2f}G"
        )
    elif suite == "MC4":
        prod_ok = prod_df = 0
        for ep in episodes:
            p_qs = [j for j in ep["queries"] if j["pool"] == "prod"]
            if all(j["status"] == "ok" for j in p_qs):
                prod_ok += 1
            prod_df += sum(1 for j in p_qs if j["status"] == "disk_full")
        print(
            f"\n[AGGREGATE MC4] {label:<24} | prod_clean_seeds={prod_ok}/{n} "
            f"(prod_disk_full={prod_df}) | tot_sp={statistics.mean(tot_sp):.2f}G "
            f"| disk_pk={statistics.mean(dpk):.2f}G"
        )
    elif suite == "MC5":
        both_ok = vip_ok = 0
        for ep in episodes:
            vips = [j for j in ep["queries"] if j["pool"] == "vip"]
            if all(j["status"] == "ok" for j in ep["queries"]):
                both_ok += 1
            vip_ok += sum(1 for j in vips if j["status"] == "ok")
        print(
            f"\n[AGGREGATE MC5] {label:<24} | all_ok_seeds={both_ok}/{n} "
            f"| vip_queries_ok={vip_ok}/{2*n} | tot_sp={statistics.mean(tot_sp):.2f}G "
            f"| disk_pk={statistics.mean(dpk):.2f}G"
        )


def slugify(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", text).strip("_") or "run"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--endpoint", default="grpc://localhost:2136", help="YDB gRPC endpoint")
    parser.add_argument("--database", default="/Root/test", help="YDB database path")
    parser.add_argument(
        "--table-path",
        required=True,
        help="Path prefix substituted for {path} in TPC-H SQL templates (e.g. tpch/sf50/)",
    )
    parser.add_argument("--ydb-bin", default="ydb", help="Path to `ydb` CLI binary")
    parser.add_argument("--queries-dir", type=Path, default=default_queries_dir(), help="Directory with q1.sql..q22.sql")
    parser.add_argument("--mon-url", default="http://localhost:8765", help="ydbd monitoring HTTP base URL")
    parser.add_argument("--no-mon", action="store_true", help="Disable HTTP counter polling")
    parser.add_argument("--pool-prefix", default="pool_", help="Prefix added to logical pool names (default: pool_)")
    parser.add_argument("--setup-pools", action="store_true", help="Create/alter resource pools before running")
    parser.add_argument(
        "--pool-mode",
        choices=("uncapped", "static-s4", "static-45", "static-60"),
        default="uncapped",
        help="Resource pool memory cap mode used with --setup-pools",
    )
    parser.add_argument(
        "--scenario",
        default="core",
        choices=("core", "showcase", "S1", "S2", "S3a", "S3b", "S4", "S4-day", "S4-night", "S5a", "S5b",
                 "MC1", "MC2", "MC3", "MC4", "MC5"),
        help="Scenario or suite to execute",
    )
    parser.add_argument("--seeds", type=int, default=5, help="Number of seeds for MC1..MC5 (default: 5)")
    parser.add_argument("--seed-start", type=int, default=0, help="Starting seed index for MC1..MC5 (default: 0)")
    parser.add_argument("--time-scale", type=float, default=1.0, help="Scale arrival timestamps (`at * time_scale`)")
    parser.add_argument("--label", default="LIVE", help="Configuration label for summary output")
    parser.add_argument("--query-timeout-sec", type=float, default=900.0, help="Per-query timeout in seconds")
    parser.add_argument("--cooldown-sec", type=float, default=3.0, help="Pause between scenarios/episodes")
    parser.add_argument("--drain-timeout-sec", type=float, default=30.0, help="Max wait for KQP memory/spill drain")
    parser.add_argument(
        "--non-spillable-pragma",
        default=DEFAULT_NON_SPILLABLE_PRAGMA,
        help='YQL pragma prepended when spillable=False (default: \'PRAGMA ydb.EnableSpillingNodes = "None";\')',
    )
    parser.add_argument("--extra-pragma", action="append", default=[], help="Extra YQL pragma prepended to every query")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output directory for SQL, diagnostics, CSV & JSON")
    parser.add_argument("--dry-run", action="store_true", help="Render SQL and print exact CLI schedule without running")
    args = parser.parse_args()

    scenarios = resolve_scenarios(args.scenario, args.seed_start, args.seeds)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = args.out_dir or (Path("live_results") / f"{stamp}_{slugify(args.label)}_{slugify(args.scenario)}")
    out_dir.mkdir(parents=True, exist_ok=True)

    logical_pools = {q.pool for sc in scenarios for q in sc.queries}
    if args.setup_pools:
        setup_resource_pools(
            ydb_bin=args.ydb_bin,
            endpoint=args.endpoint,
            database=args.database,
            logical_pools=logical_pools,
            pool_prefix=args.pool_prefix,
            pool_mode=args.pool_mode,
            dry_run=args.dry_run,
        )

    all_episodes: list[dict[str, Any]] = []
    for idx, sc in enumerate(scenarios):
        if idx > 0 and not args.dry_run and args.cooldown_sec > 0:
            time.sleep(args.cooldown_sec)
        if not args.dry_run:
            print(f"\n=== {sc.name}: {sc.title} ===", flush=True)
        ep = run_single_scenario(
            sc,
            args=args,
            queries_dir=args.queries_dir,
            scenario_dir=out_dir / slugify(sc.name),
        )
        all_episodes.append(ep)
        if not args.dry_run:
            print(format_live_run(f"{args.label} ({sc.name})", ep, sc.expected_fail_ids), flush=True)

    if not args.dry_run and args.scenario in ("MC1", "MC2", "MC3", "MC4", "MC5"):
        print_mc_aggregate(args.scenario, args.label, all_episodes)

    bundle = {
        "label": args.label,
        "scenario_selection": args.scenario,
        "endpoint": args.endpoint,
        "database": args.database,
        "table_path": normalize_table_path(args.table_path),
        "pool_prefix": args.pool_prefix,
        "pool_mode": args.pool_mode,
        "time_scale": args.time_scale,
        "episodes": all_episodes,
    }
    summary_path = out_dir / "summary.json"
    summary_path.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
    print(f"\nSaved artifacts & summary to: {summary_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
