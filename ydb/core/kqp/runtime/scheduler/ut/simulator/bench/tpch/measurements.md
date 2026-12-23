# Measurement record (2026-12-23)

Single-node YDB `5ae7377bb02`, 32 CPUs, 72 GiB cgroup, scheduler enabled,
`EnableTaskAwareMemoryAvailability=false`, `EnableOperatorMemoryQuota=false`.
The named pool has no static memory limit. The spill limit is 20 GiB. SF1
and SF5 used 14.4 GiB of query memory, SF50 used 24 GiB. The column tables
had 64 partitions at SF1/5 and 256 at SF50, except nation and region (one).
Lineitem row counts: 6,001,215; 29,999,795; 300,005,811.

All three captures have the same topology (including operator order, task
counts, execution phases and source ports). Counts below are for one run of
each query; channels exclude client results and storage reads.

| Query | Stages | Tasks | Channels |
|---|---:|---:|---:|
| 1 | 3 | 18 | 77 |
| 2 | 11 | 36 | 122 |
| 3 | 5 | 38 | 277 |
| 4 | 6 | 48 | 197 |
| 5 | 13 | 21 | 28 |
| 6 | 2 | 11 | 10 |
| 7 | 12 | 41 | 96 |
| 8 | 17 | 23 | 26 |
| 9 | 13 | 21 | 27 |
| 10 | 9 | 22 | 39 |
| 11 | 11 | 49 | 120 |
| 12 | 5 | 33 | 137 |
| 13 | 6 | 43 | 147 |
| 14 | 4 | 26 | 70 |
| 15 | 7 | 37 | 110 |
| 16 | 7 | 61 | 350 |
| 17 | 7 | 34 | 108 |
| 18 | 8 | 43 | 102 |
| 19 | 4 | 26 | 70 |
| 20 | 11 | 29 | 70 |
| 21 | 9 | 84 | 751 |
| 22 | 8 | 34 | 82 |
| Total | 178 | 778 | 3016 |

**Q21 exception.** The full SF50 query exhausted spill space after ~417 s
(client wall clock). Failed runs have no final diagnostic plan. `sf50.json`
entry 21 is measured on the SF50 tables with a prefix `l_orderkey <= 30000000`
on both lineitem reads and `o_orderkey <= 30000000` on orders. Its raw seconds
and counters describe that sample, not the failed query. The full EXPLAIN,
successful unfiltered SF1/5 runs and the sample agree on the graph after
normalizing range scans. The full run had 81 long-running actors after three
short nation tasks. The model scales the sample's fact rows and uses the
observed pre-spill growth (~70 MiB/s). It reaches `disk_full` at 444 s.
Its compute/channel split at failure (~14/6 GiB) is less reliable than
the total (last measured occupancy ~11/9 GiB).

## Accuracy

Numbers below use the C++ scheduler, reactive operators, 500 ms tick and
default time step. Relative errors are medians of absolute per-query errors.
Reference durations are server `total_duration_us`, memory is the maximum
sampled `pool_prod_MemoryUsage` during execution. Samples are ~250 ms apart:
short spikes can be missed, especially at SF1. A missing peak is `null`.

| Calibration runs | Matched successful runs | Time error | Peak error |
|---|---:|---:|---:|
| SF1 | 22/22 | 3.3% | 27.1% (13 nonzero samples) |
| SF5 | 22/22 | 5.4% | 10.8% |
| SF50 | 21/21, plus matching Q21 failure | 2.5% | 3.3% |

These are **fits**. Leaving out the SF5 capture and interpolating between SF1
and SF50 gave **29.9% time and 17.9% peak error** at SF5. Some individual
misses are much larger (Q6 time >4x relative error). Even with measured
anchors, SF5 Q4 peak is 2445 vs 983 MiB sampled, Q18 849 vs 409; SF5 Q21
writes 2730 vs 4487 MiB compute spill and 260 vs 428 MiB channel spill.
At SF50, Q2 channel spill is 727 vs 445 MiB. Treat spill amounts, off-anchor
scales, fine-grained timing and threshold cases as estimates.

### Separate budget check

Real SF50 repeats at 14.4 GiB, compared to the same SF50 profiles used at
24 GiB. Each row is **observed / simulated**. No channel spill in this subset.

| Query | Seconds | Peak MiB | Compute spill MiB |
|---|---:|---:|---:|
| 3 | 49.52 / 51.0 | 2763 / 2648 | 0 / 0 |
| 4 | 54.24 / 50.3 | 12009 / 11832 | 7154 / 7073 |
| 9 | 104.72 / 118.0 | 10595 / 10950 | 0 / 0 |
| 10 | 141.91 / 145.1 | 11687 / 11855 | 3804 / 3827 |
| 13 | 70.65 / 78.7 | 11808 / 11909 | 14954 / 15001 |
| 16 | 14.51 / 14.0 | 3526 / 3451 | 0 / 0 |
| 18 | 30.38 / 30.4 | 4907 / 5582 | 0 / 0 |
| 22 | 44.15 / 46.7 | 11816 / 11889 | 2675 / 3124 |

Median errors: time 4.65%, peak 1.80%. All four spill and four non-spill
outcomes match. These eight repeats are distinct from the captured work;
the model was also checked against them during calibration.

### Concurrency

Q3 holds ~2.6 GiB during probe; Q9 retains several joins while waiting for
other inputs; Q13 keeps packing until index construction triggers pressure;
Q18 grows and then releases a large aggregation. In the 24 GiB pair with
Q13 arriving 6 s after Q3 in another pool, one real scheduler run took
84.3 / 71.6 s (Q3 / Q13); simulation took 82.7 / 78.5 s. The real Q3
spilled 2305 MiB but the model kept it in memory. In the simultaneous
Q9 + Q13 case the model underestimates Q13 time. The scan interference
parameter is inferred from shared orders scans; it is not an engine rule.
These limitations matter when interpreting small differences between policies.

## Re-capture

Use the SQL files in `ydb/library/benchmarks/queries/tpch/ydb/q<N>.sql` with
`{path}` replaced by the appropriate table directory including its final `/`.
Run each separately with `ydb sql --resource-pool pool_prod -f ... --stats full
--format json-unicode --diagnostics-file <dir>/prod_q<N>.json`. Collect
`metrics.csv` in the same directory with ISO UTC `timestamp` and byte-valued
`pool_prod_MemoryUsage`. The two smaller datasets used the repository's
TPC-H 2.17.2 `dbgen` flat files, Double/Date/Utf8 columns and pipe-delimited
bulk import in `dss.ddl` column order. For the SF50 Q21 sample replace both
lineitem references with a shared filtered subquery and add the order-key
condition to the existing order-status predicate.

```bash
# From bench/tpch/. Write a separate file for comparison.
python3.9 -B capture.py "$SF1" "$OUT/sf1.json"
python3.9 -B capture.py "$SF5" "$OUT/sf5.json"
python3.9 -B capture.py "$SF50" --sample "$Q21_PREFIX" "$OUT/sf50.json"
```

Only reduced counters, keys, operator names and graph metadata are needed
for replay. Re-running the database queries will naturally change timings
and sample-based estimates.
