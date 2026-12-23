# Live Cluster Reproduction Guide (TPC-H SF=50 Memory Scheduler Showcase)

This runbook is written for an **AI agent running directly on the host with the local TPC-H SF=50 YDB cluster** (`32 CPUs`, `1 dynnode`, `14.4 GiB KQP query memory`, `20.0 GiB local file spilling cap`).

Your goal is to reproduce — on **real C++ KQP operators** — the deterministic showcase scenarios (`S1`, `S2`, `S3a`, `S3b`, `S4-day`, `S4-night`) and multi-seed stochastic Monte-Carlo workloads (`MC3`, `MC4`, `MC1`, `MC2`) comparing:
1. **`stable-26-4-1` ("limits-only")** — global FCFS or static per-pool `TOTAL_MEMORY_LIMIT_PERCENT_PER_NODE`, no per-query fair-share and no demand-driven cross-pool sharing.
2. **`memory-scheduler/5` ("Branch")** — hierarchical water-filling per-query & cross-pool memory fair-share + temporary proactive operator quota integration (`THybridHashJoin` + `DqHashCombine` + `TDqMemoryQuota`).

---

## 0. Discover the Existing Local Cluster Setup First (Read-Only)

Before building or restarting anything, inspect the running cluster so you preserve its exact paths, ports, and storage config:

```bash
# 1. Inspect running ydbd process(es), config YAML path, binary path, and ports
ps -ef | grep '[y]dbd'

# 2. Check monitoring port (usually 8765) and gRPC port (usually 2136)
curl -s http://localhost:8765/counters/counters=kqp/json | head -c 500

# 3. Locate the database name, SF50 table path, and existing resource pools
ydb -e grpc://localhost:2136 -d /Root/test scheme ls -l
ydb -e grpc://localhost:2136 -d /Root/test sql -s 'SELECT * FROM `.sys/resource_pools`;'
```

Verify in the dynnode YAML config (and do **not** change storage/PDisk/table paths):
- **KQP Query Memory Limit**: `table_service_config.resource_manager.query_memory_limit: 15461882265` (`14.4 GiB`) and `spilling_percent: 80` (`11.52 GiB` yellow-zone threshold).
- **Local File Spilling Cap**: `table_service_config.spilling_service_config.local_file_config.max_total_size: 21474836480` (`20 GiB`) and `enable: true`.
- **Task-Aware Availability**: `table_service_config.enable_task_aware_memory_availability: false` (**critical**: keep `false`, otherwise 40–60 light scan tasks multiply `callerReserved * TaskCount` and trigger false spilling).
- **Clean Spill Directory**: Check `local_file_config.root` on disk before starting runs to make sure orphaned files from old crashes are not consuming part of the `20 GiB` quota when the node is idle.

Record three values for all commands below:
- `ENDPOINT` (e.g. `grpc://localhost:2136`)
- `DB` (e.g. `/Root/test` or `/Root/tpch`)
- `TABLE_PATH` — path inside `$DB` to the SF50 tables (`lineitem`, `orders`, `customer`, …), e.g. `tpch/sf50/` (trailing `/` is normalized automatically by `live_runner.py`).

---

## 1. Checkout & Build `memory-scheduler/5`

Fetch the updated `memory-scheduler/5` branch (from remote `abyss7`, `git@github.com:abyss7/ydb.git`, or whichever remote tracks it on this host):

```bash
git fetch abyss7 memory-scheduler/5
git checkout -B memory-scheduler/5 abyss7/memory-scheduler/5
```

### What the top C++ patch on `memory-scheduler/5` does
1. **`ydb/library/yql/dq/actors/compute/dq_compute_memory_quota.h`**: When `GetMemoryAvailability() < 0` (the query/pool exceeds its live fair-share), `DoTryShrinkMemory()` lowers its free threshold from `MinMemFreeSize` (`32 MiB`) to `1 MiB` and sets `SetMaximumLimitValueReached(true)` so spilled pages are returned to the scheduler immediately instead of sitting cached inside MKQL allocators.
2. **`ydb/library/yql/dq/comp_nodes/dq_join_common.h` + `hash_join_utils/spilled_storage.h`**: Wires `GetDqOperatorMemoryQuota()` into `THybridHashJoin` — requests `optional=true` quota before growing in `FetchingBuild`, `BuildingInMemoryTable`, and `Probing`; spills buckets batch-by-batch with `TryShrinkMemory()` whenever `GetMemoryAvailability() < 0`; reports working-set demand via `UpdateMemInfo` (and scales it down to in-memory active buckets upon entering `Probing`).
3. **`ydb/library/yql/dq/comp_nodes/dq_hash_combine.cpp`**: Wires `GetDqOperatorMemoryQuota()` (`optional=true` auto-grow, `GetMemoryAvailability() < 0` proactive spill), releases `Map` + `Store->Clear()` + `TryShrinkMemory()` immediately upon spilling instead of retaining peak hash arena memory until stage completion, and reports working-set demand.
4. **`ydb/core/kqp/node_service/kqp_query_control_plane.cpp` + `kqp_compute_actor_factory.cpp`**: Forwards `OperatorsExtraMemory` (`UpdateMemInfo`) into `TSchedulerQueryQuotaManager::IncreaseOperatorDemand/DecreaseOperatorDemand` and defaults `enable_operator_memory_quota` to `true` unless explicitly set in `resource_manager` config.

### Build & Quick Unit-Test Sanity Check
Follow `AGENTS.md` build rules (no `-j`, no force rebuild, do not edit sources during compilation):

```bash
# 1. Verify the new operator quota unit tests pass (~1-2 min incremental)
./ya make --build relwithdebinfo -tA \
  ydb/library/yql/dq/actors/compute/ut \
  ydb/library/yql/dq/comp_nodes/ut \
  -F '*ShrinkUnderNegativeAvailabilityPressure*' \
  -F '*OperatorMemoryQuotaProactiveSpillAndShrink*' 2>&1 | tail -n 40

# 2. Build ydbd
./ya make --build relwithdebinfo ydb/apps/ydbd 2>&1 | tail -n 30
```

*(Optional)* If you also want to test `26-4-1 (static cap)` directly on the `stable-26-4-1` release backport binary (`abyss7/compute-scheduler-ram/backport/stable-26-4-1/1`, commit `0926978d2a6`) and do not already have that `ydbd` binary saved on disk, save a copy of the `memory-scheduler/5` `ydbd` binary (e.g. `cp ydb/apps/ydbd/ydbd /tmp/ydbd-ms5`) before building `stable-26-4-1` into `/tmp/ydbd-26-4-1`.

---

## 2. The 2x2 YAML Configuration Matrix (+ Static Pool Cap Baseline)

All 4 primary configurations can be tested on the **exact same `ydbd-ms5` binary** simply by toggling two booleans in the dynnode YAML and restarting the dynnode:

```yaml
feature_flags:
  enable_compute_scheduler_memory: <false | true>

table_service_config:
  enable_task_aware_memory_availability: false
  resource_manager:
    query_memory_limit: 15461882265          # 14.4 GiB
    spilling_percent: 80                     # 11.52 GiB threshold
    enable_operator_memory_quota: <false | true>
  spilling_service_config:
    local_file_config:
      enable: true
      max_total_size: 21474836480            # 20.0 GiB
```

| Config ID | Label for `--label` | `enable_compute_scheduler_memory` | `enable_operator_memory_quota` | Meaning |
|---|---|---|---|---|
| **Cfg-A** | `"REACTIVE \| 26-4-1"` | `false` *(or `ydbd-26-4-1` uncapped)* | `false` | Production `26-4-1` baseline (uncapped FCFS, unmodified operators) |
| **Cfg-B** | `"REACTIVE \| Branch"` | `true` | `false` | **New scheduler alone** with unmodified production operators |
| **Cfg-C** | `"CPP_PATCH \| 26-4-1"` | `false` *(or `ydbd-26-4-1` uncapped)* | `true` | Operator patch alone **without** per-query scheduler (control check) |
| **Cfg-D** | `"CPP_PATCH \| Branch"` | `true` | `true` | **Target state**: per-query & cross-pool scheduler + operator quota integration |
| **Cfg-S4-Cap** | `"26-4-1 (static cap)"` | `true` **on `ydbd-26-4-1` binary** | `false` | `26-4-1` static pool limits (`pool_prod=41.67%`, `pool_adhoc=58.33%`) for `S4` & `MC4` |

> **Important Pool DDL Note:**
> `TOTAL_MEMORY_LIMIT_PERCENT_PER_NODE` is rejected by `TPoolSettings::Validate()` when `enable_compute_scheduler_memory: false`.
> Always run `--setup-pools --pool-mode uncapped` while `enable_compute_scheduler_memory: true` (or before turning it `false`) so `pool_prod` / `pool_adhoc` have `TOTAL_MEMORY_LIMIT_PERCENT_PER_NODE = -1` (uncapped). Only use `--pool-mode static-s4` / `static-45` / `static-60` on **`Cfg-S4-Cap` (`ydbd-26-4-1`)**, and reset back to `--pool-mode uncapped` afterwards!

### Warmup After Every Dynnode Restart
After restarting `ydbd`, always run one light warmup query (`q6.sql` or `q14.sql`) before starting timed scenarios so ColumnShard metadata and OS page caches are warm:

```bash
PYTHONPATH=$PWD/ydb/core/kqp/runtime/scheduler/ut/simulator/bench \
  python3 -B -m tpch.live_runner --dry-run --table-path "$TABLE_PATH" --scenario core
```

---

## 3. Step-by-Step Execution Plan

Run everything via `tpch.live_runner` from the repo root (works with Python 3.9+, stdlib only):

```bash
export PYTHONPATH=$PWD/ydb/core/kqp/runtime/scheduler/ut/simulator/bench
```

### Phase 1: `S1` First — Pure Unpatched Operators (`Cfg-A` vs `Cfg-B`)
**Why start here:** `S1` (`Q4@0 + Q9@0 + Q5@0 + Mandatory Q18@24s` in `pool_prod`) requires **ZERO operator modifications** (`enable_operator_memory_quota: false`).
- Under **`Cfg-A` (`REACTIVE | 26-4-1`)**: `Q4 + Q9 + Q5` lock in ~`11.6 GiB` FCFS; when mandatory `Q18` (`~5.0–5.5 GiB`) arrives at `t=24s`, nobody shrinks and global `14.4 GiB` overflows -> **`Q18` dies with OOM** (`[FAIL]`).
- Under **`Cfg-B` (`REACTIVE | Branch`)**: the scheduler splits `pool_prod` across the 4 active queries (`~3.6 GiB` per query); `Q4` and `Q9` hit yellow-zone channel/operator spilling inside their `3.6 GiB` per-query caps, leaving mandatory headroom so **`Q18` finishes `ok`** (`[PASS]`, all `4/4` queries succeed, `disk_peak ~ 12–14 GiB < 20 GiB`)!

```bash
# On Cfg-A (enable_compute_scheduler_memory: false, enable_operator_memory_quota: false):
python3 -B -m tpch.live_runner \
  --endpoint "$ENDPOINT" --database "$DB" --table-path "$TABLE_PATH" \
  --mon-url http://localhost:8765 \
  --label "REACTIVE | 26-4-1" \
  --scenario S1

# On Cfg-B (enable_compute_scheduler_memory: true, enable_operator_memory_quota: false):
python3 -B -m tpch.live_runner \
  --endpoint "$ENDPOINT" --database "$DB" --table-path "$TABLE_PATH" \
  --mon-url http://localhost:8765 \
  --setup-pools --pool-mode uncapped \
  --label "REACTIVE | Branch" \
  --scenario S1
```

### Phase 2: Full Deterministic Core Suite (`S1, S2, S3a, S3b, S4-day, S4-night`)
Run `--scenario core` across **`Cfg-A`**, **`Cfg-B`**, **`Cfg-C`**, and **`Cfg-D`** (~12–18 min per config), plus `--scenario S4` on **`Cfg-S4-Cap`** (`ydbd-26-4-1` with `--setup-pools --pool-mode static-s4`):

```bash
# Example on Cfg-D (enable_compute_scheduler_memory: true, enable_operator_memory_quota: true):
python3 -B -m tpch.live_runner \
  --endpoint "$ENDPOINT" --database "$DB" --table-path "$TABLE_PATH" \
  --mon-url http://localhost:8765 \
  --setup-pools --pool-mode uncapped \
  --label "CPP_PATCH | Branch" \
  --scenario core
```

For `S4` on `Cfg-S4-Cap` (`ydbd-26-4-1` with `enable_compute_scheduler_memory: true`):
```bash
# Static 41.67% (6.0 GiB) cap on pool_prod, 58.33% (8.4 GiB) cap on pool_adhoc:
python3 -B -m tpch.live_runner \
  --endpoint "$ENDPOINT" --database "$DB" --table-path "$TABLE_PATH" \
  --mon-url http://localhost:8765 \
  --setup-pools --pool-mode static-s4 \
  --label "26-4-1 (static cap)" \
  --scenario S4

# Reset pools back to uncapped (-1) right after finishing static-cap tests!
python3 -B -m tpch.live_runner \
  --endpoint "$ENDPOINT" --database "$DB" --table-path "$TABLE_PATH" \
  --setup-pools --pool-mode uncapped --dry-run --table-path "$TABLE_PATH" --scenario S1
```
*(Run without `--dry-run` on `S1` or execute `ALTER RESOURCE POOL pool_prod SET (TOTAL_MEMORY_LIMIT_PERCENT_PER_NODE = -1); ALTER RESOURCE POOL pool_adhoc SET (TOTAL_MEMORY_LIMIT_PERCENT_PER_NODE = -1);` directly via `ydb sql -s ...` before switching `enable_compute_scheduler_memory: false`.)*

### Phase 3: Chaotic Multi-Seed Monte-Carlo Runs (`MC3` & `MC4`, then `MC1` / `MC2`)
To prove the improvements are **statistical and timing-insensitive** (not tuned to a magic arrival second), run 5–10 random seeds (`--seeds 5` takes ~12–15 min per config for `MC3` or `MC4`) on **`Cfg-A` (`REACTIVE | 26-4-1`)** vs **`Cfg-D` (`CPP_PATCH | Branch`)** (and **`Cfg-B` (`REACTIVE | Branch`)** on `MC1`/`MC2` if time permits):

```bash
# MC3: Same-pool random arrivals U[0..25s] of 2 spillable + 1 mandatory medium + 1 heavy runaway
python3 -B -m tpch.live_runner \
  --endpoint "$ENDPOINT" --database "$DB" --table-path "$TABLE_PATH" \
  --mon-url http://localhost:8765 \
  --label "<CONFIG_LABEL>" \
  --scenario MC3 --seeds 5 --seed-start 0

# MC4: Two-pool stochastic 'prod' + random 'adhoc' bursts & idle periods
python3 -B -m tpch.live_runner \
  --endpoint "$ENDPOINT" --database "$DB" --table-path "$TABLE_PATH" \
  --mon-url http://localhost:8765 \
  --label "<CONFIG_LABEL>" \
  --scenario MC4 --seeds 5 --seed-start 0

# Optional if time allows — MC1 / MC2 (100% spillable same-pool streams, even unpatched Cfg-B vs Cfg-A!):
python3 -B -m tpch.live_runner \
  --endpoint "$ENDPOINT" --database "$DB" --table-path "$TABLE_PATH" \
  --mon-url http://localhost:8765 \
  --label "<CONFIG_LABEL>" \
  --scenario MC2 --seeds 5 --seed-start 0
```

---

## 4. Reference Simulator Predictions & What Each Scenario Proves

Use this table to compare real cluster behavior against the calibrated simulator (`14.4 GiB` RAM, `20.0 GiB` spill cap):

| Scenario | Workload | `26-4-1` (`Cfg-A` / `Cfg-S4-Cap`) | `REACTIVE \| Branch` (`Cfg-B`) | `CPP_PATCH \| Branch` (`Cfg-D`) | Core Takeaway |
|---|---|---|---|---|---|
| **`S1`** | `Q4@0 + Q9@0 + Q5@0 + Mandatory Q18@24s` in `pool_prod` | **FAIL**: `Q18` OOMs (`Q4+Q9+Q5` hold ~11.6G FCFS) | **PASS (`4/4 ok`)**, `disk_pk ~ 13.7G` | **PASS (`4/4 ok`)**, `disk_pk ~ 8.6G` | Per-query share prevents FCFS memory lock-in **even without operator edits** |
| **`S2`** | `Q13@0 + Q10@0 + Runaway Q4@10s` in `pool_prod` | **FAIL**: Runaway `Q4` eats `10.1G`, `Q13+Q10` hit **`20G disk_full`**, all 3 die | **FAIL**: `Q13` hits `20G disk_full` (`Q13` over-spills reactively) | **PASS**: `Q4` isolated & OOMs at **`4.8G`**, `Q13+Q10` survive (`disk_pk ~ 10.6G`) | Per-query isolation saves innocent neighbors from `20 GiB` spill exhaustion |
| **`S3a`** | `Runaway Q4@0 + Mandatory Q18@5s + Q3@8s + Q16@10s` in `pool_prod` | **FAIL**: `Q4` grabs `11.8G`, `Q18` OOMs, `Q3` spills `4.8G` | **PASS**: `Q4` OOMs at `7.2G`, `Q18/Q3/Q16` survive (`tot_sp ~ 2.9G`) | **PASS**: `Q4` OOMs at `7.2G`, `Q18/Q3/Q16` run with **`0.00G` spill**! | Water-filling gives medium queries full in-memory allocation while capping heavy hog |
| **`S3b`** | `100% spillable`: `Q13@0 + Q3@8s + Q14@10s + Q16@14s` in `pool_prod` | `tot_sp ~ 18.4G`, medium `Q3` spills `3.4G` | `tot_sp ~ 16.5G`, `Q3` spills `1.6G` (-2.1x) | `tot_sp ~ 15.0G`, **`Q3/Q14/Q16` spill `0.00G`** | Pure spillable QoS inside one pool: medium queries avoid collateral spilling |
| **`S4-day` + `S4-night`** | Day: `prod(Q13+Q10)` vs `adhoc(Runaway Q22@10s)`<br>Night: `prod(Q13+Q10+Q3@25s)` alone | **Uncapped fails Day** (`20G disk_full`); **Static 6G cap fails Night** (`20G disk_full`) | Fails `20G` cap without reactive shrink | **PASSES BOTH Day (`disk_pk ~ 14.3G` at 1:1) & Night (`disk_pk ~ 16.1G`)** on **ONE** config! | Eliminates the static-pool-limit Catch-22: `prod` protected by day, gets 100% idle RAM by night |
| **`MC3` (N seeds)** | Random `2 spillable + 1 mand_med + 1 heavy runaway` (`U[0..25s]`) | ~`56%` healthy survival (`mand_med` OOMs + `disk_full`) | ~`88%` healthy survival | **`100% (50/50)`** healthy survival, `-39%` spill, runaway capped `12.5G -> 6.5G` | Statistical proof across chaotic arrival orders |
| **`MC4` (N seeds)** | Random 2-pool `prod` + `adhoc` bursts & quiet windows | Uncapped & static caps suffer `prod` `disk_full` (`46–47/50`) + `+23..38%` extra spill | High spill without operator shrink | **`100% (50/50)` clean `prod` seeds at default `1:1` pool weights, `0` `disk_full`**, `tot_sp 13.3G`, `disk_pk 9.25G` | Statistical proof of dynamic cross-pool sharing |

*(Note: `S5b` and `MC5` are model-only motivation scenarios where `Q9` has already frozen a `10+ GiB` in-memory `TNeumannJoinTable` in Phase-2 `Probing` before an urgent `10.9 GiB` mandatory VIP burst arrives — `CPP_PATCH` cannot evict an already-built `TNeumannJoinTable` mid-probe, so you only need to run `S5b` if you want to confirm that exact architectural boundary on live hardware.)*

---

## 5. Known Real-Engine Nuances & Troubleshooting

1. **Retroactive `leaf->MemoryFairShare` Mandatory OOM (~1% in `MC1/MC2`, especially `Q9`):**
   - In multi-stage queries like `Q9`, early stages can legally build ~`3.5–4 GiB` in-memory `TNeumannJoinTable` via `optional=true` when the cluster is light, and transition to `Probing` (where C++ `THybridHashJoin` can no longer evict built hash tables). If several new queries arrive afterwards, `Q9->MemoryFairShare` drops below `Q9->MemoryUsage`. Later stages of `Q9` requesting small **mandatory** (`optional=false`) buffers can then be rejected by `TSchedulableMemory::TryIncreaseUsage` (`leaf->MemoryUsage + bytes > leaf->MemoryFairShare`).
   - If you observe an occasional `Q9` OOM under `CPP_PATCH | Branch` in `MC1/MC2`, **record and report it explicitly** — it is a genuine, expected finding we already identified in simulation (`5/500` queries in `MC1`) that motivates separating an elastic cushion or mid-probe eviction in future operator iterations.
2. **Timing Scale in `S1` (`--time-scale`):**
   - In `S1`, `Q18` arrives at `t=24s` because on our calibrated SF50 node (`total_duration`: `Q4=54s`, `Q9=105s`, `Q18=30s`), `Q4 + Q9 + Q5` hold `> 10.5 GiB` between `t=18s` and `t=38s`. Check `live_results/.../S1/metrics.csv` (`rm_memory_bytes` / `pool_prod_MemoryUsage` at `t=24s`). If your host's SSD/cache speed makes `Q4` finish noticeably faster or slower, pass `--time-scale 0.8` or `--time-scale 1.2` identically to **both** `26-4-1` and `Branch` so `Q18` lands during the active `Q4+Q9+Q5` overlap.
3. **Verifying Clean Idle State Between Runs:**
   - `live_runner.py` automatically waits up to `--drain-timeout-sec 30` for `Spilling/Compute/TotalSpaceUsed + Spilling/Channel/TotalSpaceUsed == 0` and memory usage `< 64 MiB`. If a crashed query ever leaves leaked spill blobs or if `NoSpaceErrors` triggers unexpectedly early, inspect `http://localhost:8765/counters/counters=kqp/json` and `local_file_config.root`.

---

## 6. Deliverables to Return

Collect and return:
1. All generated `live_results/*/summary.json` files (and `metrics.csv` for `S1`, `S2`, `S3a`, `S4-day`, `S4-night`).
2. The console `[PASS]/[FAIL]` lines from `live_runner.py` (they match `tpch.showcase` format 1-to-1) and `[AGGREGATE MC*]` lines.
3. A concise Markdown comparison table across `Cfg-A` (`REACTIVE | 26-4-1`), `Cfg-B` (`REACTIVE | Branch`), `Cfg-C` (`CPP_PATCH | 26-4-1`), `Cfg-D` (`CPP_PATCH | Branch`), and `Cfg-S4-Cap` (`26-4-1 static cap`), noting any divergences between live hardware and the simulator table above.
