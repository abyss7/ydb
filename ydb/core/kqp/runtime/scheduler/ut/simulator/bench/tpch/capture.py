"""Reduce YDB --stats full diagnostics to portable, scenario-free DQ profiles."""

import argparse
import csv
import json
import math
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import median


def nodes(plan):
    yield plan
    for sub in plan.get("Plans", []):
        yield from nodes(sub)


def total(stats, key):
    return stats.get(key, {}).get("Sum", 0)


def interval(buffers, side):
    times = [c[side] for c in buffers if c.get(side, {}).get("LastMessageMs")]
    if not times:
        return (0, 0)
    return (min(t.get("FirstMessageMs", {}).get("Min", 0) for t in times),
            max(t["LastMessageMs"]["Max"] for t in times))


def history(stats):
    values = iter(stats.get("History", []))
    return list(zip(values, values))


def packing(stats, build):
    """Estimate resident packed tuples per input byte before index construction."""
    data = build["Pop"].get("Bytes", {})
    points = history(data)
    slopes = []
    for ms, mb in history(stats["MemoryUsageMB"]):
        before = [v for t, v in points if t <= ms]
        if before and .2 * data["Sum"] < before[-1] < .85 * data["Sum"]:
            slopes.append(mb * 2**20 / before[-1])
    return round(sorted(slopes)[len(slopes) // 2], 3) if slopes else None


def growth(stats, source):
    """Fit state ~ work**power only in the middle of unspilled ingestion."""
    data = source["Pop"].get("Bytes", {})
    points = history(data)
    slopes = []
    for ms, mb in history(stats["MemoryUsageMB"]):
        consumed = max((v for t, v in points if t <= ms), default=0) / max(1, data.get("Sum", 0))
        if .2 < consumed < .85 and mb:
            fraction = mb * 2**20 / stats["MaxMemoryUsage"]["Sum"]
            slopes.append(math.log(fraction) / math.log(consumed))
    return round(min(2.5, max(.3, median(slopes))), 3) if len(slopes) >= 4 else 1.


def extract_stage(node, phase, refs):
    s = node["Stats"]
    count = s["Tasks"]
    inputs = {int(c["Name"]): c for c in s.get("Input", [])}
    links = []
    for edge in node.get("Plans", []):
        source = (edge["Plans"][0]["PlanNodeId"] if edge.get("Plans")
                  else refs[edge["CTE Name"]])
        links.append((source, edge))
    if set(inputs) != {source for source, _ in links}:
        raise ValueError(f"unmatched inputs at {node['PlanNodeId']}")
    # KQP groups channel stats by source stage, including two distinct Q21 inputs.
    copies = Counter(source for source, _ in links)
    edges = []
    for source, edge in links:
        pop = inputs[source]["Pop"]
        record = dict(source=source, kind=edge["Node Type"])
        for field in ("Rows", "Bytes"):
            record[field.lower()] = total(pop, field) // copies[source]
        if "KeyColumns" in edge:
            record["keys"] = [key.split("/")[-1] for key in edge["KeyColumns"]]
        edges.append(record)

    operators = []
    table = None
    for op in reversed(node.get("Operators", [])):
        name = op["Name"].split(" [")[0]
        if name in ("TableFullScan", "TableRangeScan"):
            table = op["Table"].split("/")[-1]
            name = "TableFullScan"  # Q21's range is a sampling predicate.
        operators.append(name + (":" + op["Phase"] if op.get("Phase") else ""))
    if not operators:
        operators = ["Stage"]
    build = [inputs[k] for k, e in links if e["Node Type"] == "Broadcast"]
    probe = [inputs[k] for k, e in links if e["Node Type"] != "Broadcast"]
    dominant = max(build, key=lambda c: total(c["Pop"], "Bytes"), default=None)
    b0, b1 = interval([dominant] if dominant else [], "Pop")
    p0, p1 = interval(probe, "Pop")
    o0, o1 = interval(s.get("Output", []), "Push")
    cpu_ms = round(total(s, "CpuTimeUs") / 1000)
    # Estimate service, not wall-clock lifetime: a scan can spend most of its
    # lifetime waiting for the probe side to open. Never charge that wait twice.
    wait = total(s, "WaitOutputTimeUs") // (1000 * count)
    if table:
        start = max(b1, s["UpdateTimeMs"] - s["StageDurationUs"] // 1000)
        busy = max(0, s["StageDurationUs"] // 1000 - wait)
        p0, p1 = start, min(o1 or s["UpdateTimeMs"], start + busy)
    # Bound index work by CPU time when the probe producer is itself a long DAG.
    index = min(max(0, p0 - b1), cpu_ms // count) if build else 0
    drain = max(0, o1 - p1) if probe else 0
    service = [max(0, b1 - b0), index, max(0, p1 - p0 - (wait if probe else 0)), drain]
    peak = s["MaxMemoryUsage"]
    stage = dict(id=node["PlanNodeId"], physical=s["PhysicalStageId"], phase=phase,
                 tasks=count, operators=operators, inputs=edges, cpu_ms=cpu_ms,
                 service_ms=service, peak=peak["Sum"], max_task=peak["Max"])
    if table:
        stage.update(table=table, scan_rows=total(s, "IngressRows"), scan_bytes=total(s, "IngressBytes"))
    if "Operator" in s:
        stage["operator_rows"] = sorted((op["Type"], op["Id"], total(op, "Rows"))
                                        for op in s["Operator"])
    if build:
        stage["packing"] = packing(s, dominant)
        # A temporary index and the retained one can be very different (Q16).
        # Estimate the latter from the middle of probe, not the last release.
        if table and o1 > o0:
            retained = [v for t, v in history(s["MemoryUsageMB"])
                        if o0 + .2 * (o1 - o0) <= t <= o0 + .8 * (o1 - o0)]
            if retained:
                stage["resident"] = sorted(retained)[len(retained) // 2] * 2**20
    if any(op.startswith(("Aggregate", "Sort", "TopSort", "WideSort")) for op in operators):
        stage["blocking"] = bool(not o0 or o0 >= p1 - max(5, (p1 - p0) * .06))
        if not build and len(probe) == 1 and not total(s, "SpillingComputeBytes"):
            stage["growth"] = growth(s, probe[0])
    stage["output_rows"] = total(s, "OutputRows")
    for kind in ("Compute", "Channel"):
        size = total(s, "Spilling" + kind + "Bytes")
        if size:
            stage[kind.lower() + "_spill"] = size
    return stage


def metrics(path):
    with path.open() as stream:
        return [(datetime.fromisoformat(r["timestamp"].replace("Z", "+00:00")).timestamp() * 1000,
                 int(float(r["pool_prod_MemoryUsage"] or 0)))
                for r in csv.DictReader(stream)]


def extract(path, samples):
    raw = json.loads(path.read_text())
    plans = list(nodes(raw["plan"]["Plan"]))
    refs = {n["Subplan Name"].partition("CTE ")[2]: n["PlanNodeId"]
            for n in plans if n.get("Subplan Name")}
    active = [n for n in plans if n.get("Stats", {}).get("Tasks")]
    epochs = sorted({n["Stats"]["BaseTimeMs"] for n in active})
    stages = sorted((extract_stage(n, epochs.index(n["Stats"]["BaseTimeMs"]), refs)
                     for n in active), key=lambda s: (s["phase"], s["physical"]))
    end = max(n["Stats"]["BaseTimeMs"] + n["Stats"]["UpdateTimeMs"] for n in active)
    seconds = int(re.search(r"(?m)^total_duration_us: (\d+)", raw["stats"])[1]) / 1e6
    peak = max((v for t, v in samples if epochs[0] <= t <= end and v), default=None)
    compilation = re.search(r"compilation \{\s+duration_us: (\d+)", raw["stats"])
    return dict(seconds=seconds, peak=peak, compile_ms=round(int(compilation[1]) / 1000)
                if compilation else 0, stages=stages)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("solo", type=Path, help="directory with prod_qN.json and metrics.csv")
    parser.add_argument("--sample", type=Path, help="SF50 only: Q21 30M key-prefix diagnostics")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    samples = metrics(args.solo / "metrics.csv")
    records = []
    for q in range(1, 23):
        profile = (extract(args.sample, []) if q == 21 and args.sample else
                   extract(args.solo / f"prod_q{q}.json", samples))
        stages = profile.pop("stages")
        body = ",\n".join("    " + json.dumps(s, separators=(",", ":")) for s in stages)
        records.append(f'  "{q}": ' + json.dumps(profile)[:-1] + ', "stages": [\n' + body + "\n  ]}")
    args.output.write_text("{\n" + ",\n".join(records) + "\n}\n")


if __name__ == "__main__":
    main()
