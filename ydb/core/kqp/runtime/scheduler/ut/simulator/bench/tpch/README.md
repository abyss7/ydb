# TPC-H on the scheduler stand

`plan(q, sf)` is immutable input work. `Request` adds arrival, pool and behavior.
Each `simulate` call creates fresh tasks, channels, memory accounting and disk.
No database, original diagnostics or other benchmark scenarios are needed for replay.

## Run

From the repository root, with Python 3.9+:

```bash
export PYTHONPATH=$PWD/ydb/core/kqp/runtime/scheduler/ut/simulator/bench
python3.9 -B -m tpch --describe 13
python3.9 -B -m tpch --allocator rm --sf 2.5 --all
python3.9 -B -m unittest tpch.test_tpch

ninja -C out/gn ydb/core/kqp/runtime/scheduler/ut/simulator/api:api
# This GN configuration needs the system allocator loaded before the simulator DSO.
LD_PRELOAD=$PWD/out/gn/clang_tool/library_cpp_malloc_system_system.so \
  python3.9 -B -m tpch --ram-gib 24 --trace "$OUT/mix.jsonl" \
  3:prod 3:front 13:adhoc:6:50:patient
```

Positional syntax: `Q[:pool[:arrival_seconds[:sf[:behavior]]]]`. Queries on one
command line share the machine. `--all` runs each query alone. `--describe`
prints physical stages and internal channels. `--lib` overrides library discovery.
Use named pools. Behaviors: `reactive`, `noble`, `patient`, `reclaimable`.

Output is JSON lines. Times are virtual seconds from arrival (including compilation),
sizes are bytes. `peak` is charged memory, **not** RSS. `compute_write` and
`channel_write` are cumulative reservations; `disk_peak` is simultaneous occupancy.
Failed queries retain their partial metrics. Check `status` before comparing times.
`--trace` samples job and per-stage live state. For individual tasks use
`simulate(..., sample=callback)`; `callback(now, job)` can inspect `job.tasks`,
`task.stage`, `lane`, `phase`, `progress`, `op.quota`, `op.written`, and `finished`.
Copy values rather than retaining live objects.

## Make a new experiment

```python
from dataclasses import replace
from tpch import Machine, Request, REACTIVE, PATIENT, plan, simulate

def hypothesis(stage, lane):
    if stage.family == "join" and stage.table is None:
        return replace(PATIENT, patience=.75, reclaim=True, footprint=.85)
    return REACTIVE

work = [Request(plan(9, 50), "prod"), Request(plan(13, 50), "batch", at=4)]
for behavior in (REACTIVE, hypothesis):
    mix = [replace(r, behavior=behavior) for r in work]
    for allocator in ("rm", "scheduler"):
        print(simulate(mix, Machine(allocator=allocator, step=.1)))
```

The callback runs once per task. Select by plan node ID, family, operator name,
table, or lane. `Behavior` controls optional growth, patience, reclaim, release
rate, footprint, growth exponent, grant quantum, partition count, externalization
ratio, replay cost and spill eligibility. Override `fraction()` to change bucket
selection. `replace()` also works on plans/stages, e.g. to vary packing cost or
CPU work. Keep topology, arrival sequence, SF, tick, step, CPU, memory and disk
fixed when comparing allocators. Include unconstrained runs and failures.

## What executes

* Source: YDB `5ae7377bb02`, SQL in `ydb/library/benchmarks/queries/tpch/ydb`,
  one node, 32 CPUs, column tables, reactive operators (task-aware availability
  and operator quotas disabled). `sf*.json` are reduced physical plans with
  measured service estimates and task counters. See [measurements](measurements.md).
* `capture.py` resolves CTEs and precomputes. Use `id` (PlanNodeId) for edges:
  `physical` can restart in another phase (Q22). `operators` are in input-to-output
  order; `operator_rows` holds the available KQP `(type,id,rows)` counters, which
  can combine multiple operators. `peak` in the input is the sum of task maxima,
  not a simultaneous query peak. `service_ms` estimates pack, index, probe/scan
  and drain work from message intervals, CPU and output waits. Packing and group
  growth use samples against **consumed bytes**. The executor does not play back
  a RAM timeline or schedule a spill at a recorded timestamp.
* `profile.py` expands task counts and channels following `dq_connection_builder.h`:
  positional Map, all pairs for shuffle/broadcast, fan-in to Merge/UnionAll.
  Broadcast byte/row counters already include copies. Multiple ports from one
  source split the grouped counters. External result sinks are excluded.
  SF interpolation is linear between matching physical shapes. Different shapes
  use one whole plan, never fractional tasks. Outside the samples the graph stays
  fixed; fact scans, state and work scale with data, with exceptions for fixed
  dimensions, small groups, top results and per-task overheads. This is not a
  prediction of optimizer transitions or parallelism on a different cluster.
* `simulation.py` runs independent task lanes with bounded queues and backpressure.
  Multi-output producers can spool slow branches. Broadcast inputs drive build;
  streaming consumers overlap their producers. Blocking results wait for drain.
  CPU is fluid processor sharing. Scans compete by table; direct readers slow
  fused joins (`scan_slots`, `fused_scan_share` are empirical). The step defaults
  to 5 ms per unit of the smallest SF, clamped to 5–100 ms and the scheduler tick.
  Check smaller steps around a spill boundary.
* `resources.py` calls the actual C++ scheduler for memory, including optional
  grants, signed availability, growth, return and fair-share updates (500 ms).
  `rm` models a single global limit and yellow zone. Neither mode simulates
  actor wakeups, the full production startup protocol or CPU pool throttling.
  Disk reads/writes share throughput and a hard space limit; consumed data
  releases space. A failed job frees its resources, not those of its neighbors.
* `operators.py` models the dominant state of each fused program. Reactive growth
  checks pressure on allocation, not on a plateau. Joins pack, construct an index,
  hold it through probe, spill corresponding build/probe buckets irreversibly and
  replay. Aggregation and sort externalize state/input. Quota granularity defaults
  to 1 MiB; 64 buckets match DQ hybrid joins. Bucket selection, simultaneous
  scratch use, cardinality bounds, serialized bytes and replay throughput are
  estimates. Exact per-operator ownership, skew, allocator fragmentation,
  recursive repartitioning and storage-engine internals are not observable here.
  KQP `kqp_executer_stats.cpp` retains only the longest qualifying task even
  in profile mode. Individual lane assignments are deterministic approximations.
