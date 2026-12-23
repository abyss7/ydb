"""TPC-H physical plans. All sizes are bytes; service and CPU are seconds."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterator

MIB = 1 << 20
GIB = 1 << 30
CATALOG = {int(path.stem[2:]): json.loads(path.read_text())
           for path in Path(__file__).parent.glob("sf[0-9]*.json")}


@dataclass(frozen=True)
class Input:
    source: int
    kind: str
    rows: int
    bytes: int
    keys: tuple[str, ...]


@dataclass(frozen=True)
class Stage:
    id: int
    physical: int
    phase: int
    tasks: int
    operators: tuple[str, ...]
    operator_rows: tuple[tuple[str, str, int], ...]
    inputs: tuple[Input, ...]
    table: str | None
    scan_rows: int
    scan_bytes: int
    output_rows: int
    family: str
    service: tuple[float, ...]  # pack right inputs, build index, probe/scan, emit
    cpu: float
    blocking: bool
    state: int                 # estimated peak *without* spilling, across tasks
    packed: int
    resident: int              # retained state after transient index construction
    spill_build: int           # serialized volume for a fully external operator
    spill_probe: int
    skew: float
    growth: float


@dataclass(frozen=True)
class Channel:
    source: tuple[int, int]
    target: tuple[int, int]
    port: int
    kind: str
    bytes: int
    rows: int
    spillable: bool


@dataclass(frozen=True)
class Plan:
    query: int
    sf: float
    stages: tuple[Stage, ...]
    compile_s: float = 0.

    def channels(self) -> Iterator[Channel]:
        """DQ map pairs tasks positionally. Broadcast counters already include fan-out."""
        stages = {s.id: s for s in self.stages}
        fanout = {s.id: sum(i.source == s.id for dst in self.stages for i in dst.inputs)
                  for s in self.stages}
        for dst in self.stages:
            for port, edge in enumerate(dst.inputs):
                src = stages[edge.source]
                if edge.kind == "Map":
                    if src.tasks != dst.tasks:
                        raise ValueError(f"unpaired map {src.id} -> {dst.id}")
                    width = 1
                elif edge.kind in ("HashShuffle", "Broadcast", "Merge", "UnionAll"):
                    width = dst.tasks
                else:
                    raise ValueError(edge.kind)
                count = src.tasks * width
                for i in range(src.tasks):
                    for j in range(width):
                        k = i * width + j
                        yield Channel((src.id, i), (dst.id, i if edge.kind == "Map" else j),
                                      port, edge.kind, edge.bytes // count + (k < edge.bytes % count),
                                      edge.rows // count + (k < edge.rows % count),
                                      fanout[src.id] > 1 and edge.kind != "Merge")


def _family(ops):
    if any("Join" in o for o in ops):
        return "join"
    if any(o.startswith("Aggregate") for o in ops):
        return "aggregate"
    if any("Sort" in o for o in ops):
        return "sort"
    return "stream"


def _stage(q, raw, factors, sf, reference):
    sid, n = raw["id"], raw["tasks"]
    ops = tuple(raw["operators"])
    family = _family(ops)
    table = raw.get("table")
    # Q21 was measured with a 10% order-key range on the two fact tables.
    # Supplier was scanned in full and nation/region never grow with SF.
    prefix = q == 21 and reference == 50
    scan = 1 if table in ("nation", "region") else sf / (
        5 if prefix and table in ("lineitem", "orders") else reference)
    ratios = [factors[i["source"]] for i in raw["inputs"]] + ([scan] if table else [])
    # Joining a scalable fact stream with 25 nations must not pin the output
    # at its reference cardinality when scaling down.
    factor = max((r for r in ratios if r != 1), default=1)
    # Low-cardinality groups and bounded final results do not grow like their inputs.
    fixed = (raw["output_rows"] <= 100 * n and any(
        o.startswith(("Aggregate", "Limit", "TopSort")) for o in ops))
    factors[sid] = 1 if fixed and not (q == 18 and raw["output_rows"] > 100) else factor
    inputs = tuple(Input(i["source"], i["kind"],
                         round(i["rows"] * factors[i["source"]]),
                         round(i["bytes"] * factors[i["source"]]), tuple(i.get("keys", ())))
                   for i in raw["inputs"])
    builds = [i for i in raw["inputs"] if i["kind"] == "Broadcast"]
    build = sum(i["bytes"] for i in builds)
    probe = sum(i["bytes"] for i in raw["inputs"] if i not in builds) + raw.get("scan_bytes", 0)
    build_ratio = sum(i.bytes for i in inputs if i.kind == "Broadcast") / build if build else factor
    probe_ratio = ((sum(i.bytes for i in inputs if i.kind != "Broadcast")
                    + raw.get("scan_bytes", 0) * scan) / probe if probe else factor)

    # Invert the censored peaks using the no-pressure/pressure pairs. In Q13
    # peak + bytes spilled stays near 30 GiB until all build buckets spill.
    spill = raw.get("compute_spill", 0)
    amplification = {4: 1.8, 13: 1.0, 21: 1.5}.get(q, 1.0)
    peak = raw["peak"] + amplification * spill
    base = n * MIB
    if family == "join":
        ratio = build_ratio
    elif family == "stream" or (fixed and raw["peak"] < n * 32 * MIB):
        ratio = 1
    else:
        ratio = factor
    state = base + max(0, peak - base) * ratio
    packed = min(state * .92, build * build_ratio * (raw.get("packing") or 1.4))
    resident = state
    if "resident" in raw and not spill and not raw.get("blocking"):
        resident = min(state, max(base, raw["resident"] * ratio))
        # Per-task maxima include scratch space that isn't simultaneously live.
        state = max(packed, resident + (state - resident) / n)
    # DQ writes packed build buckets plus the matching fraction of the probe
    # stream. Aggregation externalizes partial state / input, not a hash index.
    if family == "join":
        external = build * build_ratio * 1.32
        probe_write = probe * probe_ratio
        if prefix and table == "supplier":
            # The unfiltered plan also reads l_linenumber. The concurrent
            # build and delayed CTE branch spill wider rows than the prefix.
            external = packed
    elif family in ("aggregate", "sort"):
        external, probe_write = probe * probe_ratio, 0
    else:
        external = probe_write = 0

    pack, index, main, emit = (v / 1000 for v in raw["service_ms"])
    if build:
        # Fused scans have no input timestamp separating index and probe.
        estimated = max(0, peak - packed / max(build_ratio, 1e-12)) / (n * 180 * MIB)
        if table and not index:
            index = min(main * .4, estimated)
            main -= index
        elif index > 0:
            index = min(index, max(estimated * 1.6, .05))
    # Large blocking sorts may be pushing their output for most of drain.
    # Keep the serialization work concurrent with the next stage's build.
    if raw.get("blocking") and emit > 1:
        emit = max(.01, emit - raw["output_rows"] * 16 / (100 * MIB))
    if spill:
        # Remove approximate solo write/read stalls before charging the shared disk.
        emit = max(0, emit - spill / (850 * MIB))
    cpu = raw["cpu_ms"] / 1000
    if prefix and table == "supplier":
        # Range scan has a large fixed cost; use the observed pre-spill
        # growth of the full scan (~70 MiB/s on the 32-core host).
        pack = (raw["packing"] * build) / (70 * MIB)
        cpu = min(cpu, n * (pack + main))
    scale = ((pack + index) * build_ratio + (main + emit) * probe_ratio) / max(
        .001, pack + index + main + emit)
    cpu *= scale if scale else factor
    service = [pack * build_ratio, index * build_ratio, main * probe_ratio, emit * probe_ratio]
    if not build:
        service[0] = service[1] = 0
    if sum(service) < cpu / n:
        service[2] += cpu / n - sum(service)
    counts = tuple((name, key, round(rows * (factor if rows > 100 * n else 1)))
                   for name, key, rows in raw.get("operator_rows", ()))
    return Stage(sid, raw["physical"], raw["phase"], n, ops, counts, inputs, table,
                 round(raw.get("scan_rows", 0) * scan), round(raw.get("scan_bytes", 0) * scan),
                 round(raw["output_rows"] * factors[sid]), family, tuple(service), cpu,
                 raw.get("blocking", False), round(state), round(packed), round(resident),
                 round(external), round(probe_write),
                 min(.45, max(0, raw["max_task"] * n / raw["peak"] - 1)), raw.get("growth", 1.))


def _scaled(query, sf, reference):
    factors = {}
    return tuple(_stage(query, s, factors, sf, reference)
                 for s in CATALOG[reference][str(query)]["stages"])


def _shape(stages):
    return [(s.id, s.physical, s.phase, s.tasks, s.operators, s.table,
             [(i.source, i.kind) for i in s.inputs]) for s in stages]


def _interpolate(left, right, weight):
    def blend(a, b):
        return a + weight * (b - a)

    def sizes(a, b, names):
        return {key: round(blend(getattr(a, key), getattr(b, key))) for key in names}

    edges = tuple(replace(a, **sizes(a, b, ("rows", "bytes")))
                  for a, b in zip(left.inputs, right.inputs))
    nearest = left if weight < .5 else right
    counts = nearest.operator_rows
    if [v[:2] for v in left.operator_rows] == [v[:2] for v in right.operator_rows]:
        counts = tuple((a[0], a[1], round(blend(a[2], b[2])))
                       for a, b in zip(left.operator_rows, right.operator_rows))
    return replace(nearest, inputs=edges, operator_rows=counts,
                   cpu=blend(left.cpu, right.cpu),
                   growth=blend(left.growth, right.growth),
                   service=tuple(map(blend, left.service, right.service)),
                   **sizes(left, right, ("state", "packed", "resident", "spill_build",
                                         "spill_probe", "scan_bytes", "scan_rows", "output_rows")))


def plan(query: int, sf: float = 50) -> Plan:
    if str(query) not in CATALOG[50] or sf <= 0 or not math.isfinite(sf):
        raise ValueError("expected Q1..22 and a positive finite scale factor")
    refs = sorted(ref for ref in CATALOG if str(query) in CATALOG[ref])
    lo = max((v for v in refs if v <= sf), default=refs[0])
    hi = min((v for v in refs if v >= sf), default=refs[-1])
    compile_s = CATALOG[min(refs, key=lambda x: abs(sf - x))][str(query)]["compile_ms"] / 1000
    if lo != hi:
        left, right = _scaled(query, lo, lo), _scaled(query, hi, hi)
        if _shape(left) == _shape(right):
            weight = (sf - lo) / (hi - lo)
            return Plan(query, sf, tuple(_interpolate(a, b, weight) for a, b in zip(left, right)), compile_s)
    # The YDB generator changes column-table partition count above SF10.
    # Never interpolate task counts or splice incompatible stage graphs.
    ref = (lo if sf <= 10 else hi) if hi == 50 else min(refs, key=lambda x: abs(sf - x))
    return Plan(query, sf, _scaled(query, sf, ref), compile_s)
