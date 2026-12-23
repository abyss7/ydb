"""Run independent TPC-H profiles or a mix on a shared machine."""

import argparse
import json
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path

from . import GIB, MIB, Machine, NOBLE, PATIENT, REACTIVE, RECLAIMABLE, Request, plan, simulate


BEHAVIOR = dict(reactive=REACTIVE, noble=NOBLE, patient=PATIENT, reclaimable=RECLAIMABLE)


def request(text, args):
    q, pool, at, sf, policy = (text.split(":") + [""] * 4)[:5]
    if text.count(":") > 4:
        raise ValueError(f"too many fields: {text}")
    return Request(plan(int(q.lower().lstrip("q")), float(sf or args.sf)),
                   pool or "prod", float(at or 0), BEHAVIOR[policy or args.behavior])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("queries", nargs="*", metavar="Q[:pool[:at_s[:sf[:behavior]]]]")
    parser.add_argument("--all", action="store_true", help="run 22 independent simulations")
    parser.add_argument("--describe", action="store_true", help="dump physical plans and channels")
    parser.add_argument("--trace", type=Path, help="write job and stage samples as JSON lines")
    parser.add_argument("--behavior", choices=BEHAVIOR, default="reactive")
    parser.add_argument("--sf", type=float, default=50)
    parser.add_argument("--allocator", choices=("rm", "scheduler"), default="scheduler")
    parser.add_argument("--lib", type=Path)
    parser.add_argument("--cores", type=int, default=32)
    parser.add_argument("--ram-gib", type=float, default=24)
    parser.add_argument("--disk-gib", type=float, default=20)
    parser.add_argument("--bandwidth-mib", type=float, default=Machine.bandwidth / MIB)
    parser.add_argument("--tick-ms", type=int, default=500)
    parser.add_argument("--step-ms", type=int, help="default: 5..100 depending on smallest SF")
    parser.add_argument("--timeout", type=float, help="virtual seconds")
    args = parser.parse_args()
    if bool(args.queries) == args.all:
        parser.error("specify queries or --all")
    try:
        requests = [request(q, args) for q in (args.queries or map(str, range(1, 23)))]
        cfg = Machine(ram=round(args.ram_gib * GIB), cores=args.cores,
                      disk=round(args.disk_gib * GIB), bandwidth=args.bandwidth_mib * MIB,
                      tick=args.tick_ms / 1000, step=None if args.step_ms is None else args.step_ms / 1000,
                      allocator=args.allocator, lib=args.lib)
    except (ValueError, KeyError) as error:
        parser.error(str(error))
    if args.describe:
        for r in requests:
            print(json.dumps(dict(**asdict(r.plan), channels=[asdict(c) for c in r.plan.channels()])))
        return

    def trace(now, job):
        stages = {}
        for task in job.tasks:
            stage = stages.setdefault(task.stage.id, {"usage": 0, "write": 0, "active": 0})
            stage["usage"] += task.op.quota
            stage["write"] += round(task.op.written)
            stage["active"] += task.finished is None
        print(json.dumps(dict(time=round(now, 6), id=job.id, query=job.request.plan.query,
                              usage=job.used, buffers=job.buffers, disk=round(job.disk.used),
                              status=job.status, stages=stages)), file=stream)

    with args.trace.open("w") if args.trace else nullcontext() as stream:
        for group in ([[r] for r in requests] if args.all else [requests]):
            print(json.dumps(simulate(group, cfg, sample=trace if stream else None,
                                      timeout=args.timeout)), flush=True)


if __name__ == "__main__":
    main()
