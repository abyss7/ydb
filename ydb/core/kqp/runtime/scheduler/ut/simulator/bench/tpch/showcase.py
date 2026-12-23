"""Showcase scenarios on TPC-H SF50 (32 CPU, 14.4 GiB RAM, 20 GiB spill disk).

Compares stable-26-4-1 (RM / static pool limits) against the current scheduler branch
across three operator capability tiers:
  1. REACTIVE   : current production operators without code changes.
  2. CPP_PATCH  : ~45-line C++ adaptation in TDqMemoryQuota / THybridHashJoin / DqHashCombine
                  (optional=True growth, live negative-availability check + TryShrinkMemory during
                  build/aggregation, task-aware proportional bucket eviction, working-set demand).
  3. FULL_MODEL : rich simulator-only operator capabilities (mid-probe hash-table eviction,
                  reversible bucket re-expansion after pressure clears, patience hysteresis,
                  and write-amplification cost-aware eviction).

Run from repo root:
  PYTHONPATH=$PWD/ydb/core/kqp/runtime/scheduler/ut/simulator/bench \\
  LD_PRELOAD=$PWD/out/gn/clang_tool/library_cpp_malloc_system_system.so \\
    python3 -B -m tpch.showcase
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
import json
import math
from math import ceil
import multiprocessing
import os
from pathlib import Path
import random
import statistics

from engine import SimClient, find_default_library


def resolve_simulator_library(lib: Path | None = None) -> Path:
    if lib is not None:
        return lib
    here = Path(__file__).resolve()
    for parent in here.parents:
        ya_so = parent / "ydb/core/kqp/runtime/scheduler/ut/simulator/api/libsimulator_api.so"
        if ya_so.exists():
            return ya_so
    return find_default_library()

from . import Behavior, GIB, MIB, Machine, NOBLE, REACTIVE, Request, Stage, plan
from .operators import Operator
from .resources import Disk, Exhausted
from .simulation import Job, Pipe, Task


@dataclass(frozen=True)
class TieredBehavior(Behavior):
    tier: str = "reactive"
    reversible: bool = False
    cost_aware: bool = False
    min_task_mem: int = MIB

    def fraction(self, stage: Stage, target: int, available: int, held: int) -> float:
        if self.tier == "reactive":
            return super().fraction(stage, target, available, held)
        per_task_avail = available / max(1, stage.tasks)
        if per_task_avail < 0:
            deficit = -per_task_avail + min(max(0, target - held), target * 0.08)
        else:
            deficit = max(0, target - held - per_task_avail)
        relief = 0.75 if stage.family == "join" else 1.0
        if self.cost_aware and stage.spill_build > 0:
            amp = (stage.spill_build + stage.spill_probe) / stage.spill_build
            if amp > 2.5:
                deficit *= 0.55
        return min(1.0, max(1, ceil(self.partitions * deficit / max(1, target) / relief)) / self.partitions)


TIER_REACTIVE = TieredBehavior(tier="reactive", optional=False, reclaim=False, min_task_mem=MIB)
TIER_CPP_PATCH = TieredBehavior(
    tier="cpp_patch", optional=True, reclaim=True, release_rate=512 * MIB, min_task_mem=MIB,
)
TIER_FULL_MODEL = TieredBehavior(
    tier="full_model", optional=True, reclaim=True, patience=0.1,
    reversible=True, cost_aware=True, release_rate=512 * MIB, min_task_mem=MIB,
)


class TieredOperator(Operator):
    def __init__(self, job, stage, lane, behavior):
        super().__init__(job, stage, lane, behavior)
        init_mem = getattr(behavior, "min_task_mem", MIB)
        self.quota = init_mem
        self.peak = init_mem
        self.target = max(init_mem, self.target)
        self.packed = min(self.target, self.packed)
        self.resident = min(self.target, max(init_mem, self.resident))
        self.spillable = behavior.spillable and self.build > 0 and self.target > 2 * init_mem

    def raw_working_set(self, phase, progress):
        p = progress ** self.policy.growth_power
        if phase == 0:
            return self.packed * p
        if phase == 1:
            return self.packed + (self.target - self.packed) * p
        if self.stage.family == "join":
            return self.resident
        if self.stage.family in ("aggregate", "sort"):
            return self.target * (p ** self.stage.growth)
        return self.target

    def demand(self, phase, progress):
        tier = getattr(self.policy, "tier", "reactive")
        if tier == "reactive":
            return super().demand(phase, progress)
        init_mem = getattr(self.policy, "min_task_mem", MIB)
        size = self.raw_working_set(phase, progress)
        if self.external > 0:
            keep = max(1 / self.policy.partitions, 1.0 - self.external)
            size = size * keep
            if self.ceiling is not None:
                size = min(self.ceiling, size)
        return max(init_mem, ceil(size / self.policy.quantum) * self.policy.quantum)

    def advance(self, phase, progress, dt):
        tier = getattr(self.policy, "tier", "reactive")
        if getattr(self.policy, "reversible", False) and self.external > 0 and not self.reclaiming:
            per_task_avail = self.job.memory.available(self.job) / max(1, self.stage.tasks)
            if per_task_avail > 192 * MIB:
                full_unspilled = max(1, self.raw_working_set(phase, progress))
                room_frac = per_task_avail / full_unspilled
                if room_frac >= 2 / self.policy.partitions:
                    self.external = max(0.0, self.external - min(self.external, room_frac * 0.5))
                    self.ceiling = max(self.ceiling or 0, round(full_unspilled * (1.0 - self.external)))

        if tier != "reactive" and self.spillable:
            amount = self.demand(phase, progress)
            memory = self.job.memory
            if amount > self.quota:
                granted = self.resize(amount, optional=True)
                if not granted and self.wait < self.policy.patience:
                    self.wait += dt
                    self.job.wait += dt
                    return False
                self.wait = 0.0
                while not granted and amount > self.quota and self.evict(memory.available(self.job)):
                    amount = self.demand(phase, progress)
                    if amount <= self.quota:
                        granted = True
                        break
                    granted = self.resize(amount, optional=True)
                if not granted and amount > self.quota:
                    if not self.resize(amount, optional=False):
                        raise Exhausted("oom")
            self.spill(phase, progress)
            if amount < self.quota and not self.reclaiming:
                self.resize(amount)
            return True
        return super().advance(phase, progress, dt)

    def reclaim(self, phase, progress, dt):
        tier = getattr(self.policy, "tier", "reactive")
        init_mem = getattr(self.policy, "min_task_mem", MIB)
        # In C++, once TNeumannJoinTable is built (join phase == 2), CPP_PATCH cannot evict it mid-probe.
        if tier == "cpp_patch" and self.stage.family == "join" and phase >= 2:
            return
        if not self.policy.reclaim or not self.spillable or self.quota <= init_mem or self.io.pending:
            return
        available = self.job.memory.available(self.job)
        if not self.reclaiming and available < 0 and self.evict(available):
            self.spill(phase, progress)
            self.reclaiming = True
        if self.reclaiming:
            target = self.demand(phase, progress)
            freed = min(int(dt * self.policy.release_rate), max(0, self.quota - target))
            self.resize(self.quota - freed)
            self.reclaiming = self.quota > target

    def start_replay(self):
        init_mem = getattr(self.policy, "min_task_mem", MIB)
        if self.written:
            self.resize(min(self.quota, max(init_mem, self.target // self.policy.partitions)))
            self.replay = self.written / self.policy.replay_rate
        elif self.stage.family == "join":
            self.resize(init_mem)


class TieredTask(Task):
    def __init__(self, job, stage, lane):
        self.job, self.stage, self.lane = job, stage, lane
        policy = job.request.behavior
        self.op = TieredOperator(job, stage, lane, policy(stage, lane) if callable(policy) else policy)
        self.inputs = {0: [], 2: []}
        self.outputs = []
        self.phase = 0 if any(i.kind == "Broadcast" for i in stage.inputs) else 2
        self.progress = self.output = 0.0
        self.service = stage.service
        self.load = stage.cpu / stage.tasks / max(sum(self.service), 1e-12)
        self.finished = None


class ShowcaseMemory:
    """Supports 'rm' (26-4-1 uncapped / static pool limits) and 'scheduler' (current branch)."""

    def __init__(self, machine: Machine, pools: set[str], pool_limits=None, pool_weights=None):
        self.cfg = machine
        self.pool_limits = pool_limits or {}
        self.pool_weights = pool_weights or {}
        self.sim = None
        self.used = self.peak = 0
        self.pool_used = defaultdict(int)
        self.next_tick = 0.0
        if machine.allocator == "scheduler":
            self.sim = SimClient(resolve_simulator_library(machine.lib))
            self.sim.limits(machine.cores, int(machine.ram), machine.reserve_pct)
            for p in sorted(pools):
                self.sim.pool(p, mem_limit=self.pool_limits.get(p, -1), weight=self.pool_weights.get(p, 1.0))

    def advance(self, now: float):
        if self.sim:
            self.sim.at(round(now * 1e6))
            if now + 1e-9 >= self.next_tick:
                self.sim.update()
                self.next_tick += self.cfg.tick

    def register(self, job, estimate: int):
        job._declared_estimate = estimate
        if self.sim:
            self.sim.query(job.id, job.request.pool, estimate)

    def handoff_demand(self, job, demand_bytes: int):
        if self.sim and demand_bytes > 0:
            self.sim.demand(job.id, demand_bytes)

    def available(self, job) -> int:
        if self.sim:
            return self.sim.avail(job.id)
        avail = int(self.cfg.ram * (1 - self.cfg.reserve_pct / 100)) - self.used
        p = job.request.pool
        if p in self.pool_limits and self.pool_limits[p] >= 0:
            p_lim = self.pool_limits[p]
            avail = min(avail, int(p_lim * (1 - self.cfg.reserve_pct / 100)) - self.pool_used[p])
        return avail

    def change(self, job, delta: int, optional: bool = False) -> bool:
        p = job.request.pool
        if delta > 0:
            if self.sim:
                if not self.sim.mem(job.id, delta, optional):
                    return False
            else:
                if optional:
                    if delta > self.available(job):
                        return False
                else:
                    if self.used + delta > self.cfg.ram:
                        return False
                    if p in self.pool_limits and self.pool_limits[p] >= 0 and self.pool_used[p] + delta > self.pool_limits[p]:
                        return False
        elif delta < 0 and self.sim:
            self.sim.free(job.id, -delta)
        self.used += delta
        self.pool_used[p] += delta
        job.used += delta
        self.peak = max(self.peak, self.used)
        job.peak = max(job.peak, job.used)
        return True

    def finish(self, job):
        if self.sim:
            self.sim.query_end(job.id)
        self.used -= job.used
        self.pool_used[job.request.pool] -= job.used
        job.used = 0

    def close(self):
        if self.sim:
            self.sim.close()


class ShowcaseJob(Job):
    def __init__(self, qid, request, memory, disk, report_working_set: bool = False):
        super().__init__(qid, request, memory, disk)
        self.report_working_set = report_working_set

    def start_phase(self):
        stages = [s for s in self.request.plan.stages if s.phase == self.phase]
        if not stages:
            return False
        group = {(s.id, i): TieredTask(self, s, i) for s in stages for i in range(s.tasks)}
        self.group = list(group.values())
        self.tasks.extend(self.group)
        self.pipes = [Pipe(c, group[c.source], group[c.target])
                      for c in self.request.plan.channels() if c.target in group]
        first = self.status == "pending"
        init_bytes = sum(t.op.quota for t in self.group)
        if first:
            estimate = max(init_bytes, sum((1 if s.family == "stream" else 30) * MIB * s.tasks for s in stages))
            self.memory.register(self, estimate)
            self.status = "active"
        if not self.memory.change(self, init_bytes):
            raise Exhausted("startup")
        if first:
            self.memory.handoff_demand(self, getattr(self, "_declared_estimate", init_bytes))
        return True

    def update(self, now):
        if self.report_working_set and self.memory.sim:
            desired = self.buffers
            for t in self.group:
                if t.finished is None:
                    if t.phase == 0:
                        logical = t.op.target * (min(1.0, t.progress + 0.05) ** t.op.policy.growth_power)
                    elif t.phase == 1:
                        keep = max(1 / t.op.policy.partitions, 1.0 - t.op.external)
                        logical = t.op.target * keep
                    else:
                        keep = max(1 / t.op.policy.partitions, 1.0 - t.op.external)
                        logical = t.op.raw_working_set(t.phase, min(1.0, t.progress + 0.05)) * keep
                    desired += max(t.op.quota, round(logical))
            self.memory.handoff_demand(self, max(getattr(self, "_declared_estimate", 0), desired))

        buffered = sum(pipe.buffer() for pipe in self.pipes)
        if buffered != self.buffers:
            delta = buffered - self.buffers
            if delta < 0 or self.memory.change(self, delta):
                self.buffers = buffered
            elif self.memory.used + delta > self.cfg.ram:
                raise Exhausted("channel_oom")
        if all(t.finished is not None for t in self.group) and not any(
                stream.pending or stream.stored > 0.01 for stream in self.streams):
            self.phase += 1
            if not self.start_phase():
                self.finish("ok", now)


def run_mix(
    requests,
    machine: Machine,
    *,
    pool_limits=None,
    pool_weights=None,
    report_working_set: bool = False,
):
    requests = list(requests)
    smallest = min(r.plan.sf for r in requests)
    if machine.step is None:
        machine = replace(machine, step=min(machine.tick, 0.1, max(0.005, 0.005 * smallest)))
    disk = Disk(machine)
    memory = ShowcaseMemory(machine, {r.pool for r in requests}, pool_limits=pool_limits, pool_weights=pool_weights)
    jobs = [ShowcaseJob(i, r, memory, disk, report_working_set=report_working_set)
            for i, r in enumerate(requests, 1)]
    dt = machine.step
    timeout = max(r.at for r in requests) + 60 + 10 * sum(
        sum(s.service) + (s.spill_build + s.spill_probe) / machine.bandwidth
        for r in requests for s in r.plan.stages)
    try:
        for step in range(math.ceil(timeout / dt)):
            now = step * dt
            memory.advance(now)
            disk.advance()
            ready = []
            scans = defaultdict(set)
            direct = defaultdict(set)
            for job in jobs:
                if job.end is not None or job.request.at + job.request.plan.compile_s > now + 1e-9:
                    continue
                try:
                    if job.status == "pending":
                        job.start_phase()
                    for task in job.group:
                        work = task.ready(dt)
                        if work:
                            ready.append((task, *work))
                            if task.phase == 2 and task.stage.table:
                                scans[task.stage.table].add(job.id)
                                if task.stage.family == "stream":
                                    direct[task.stage.table].add(job.id)
                except Exhausted as exc:
                    job.finish(str(exc), now)
            for k, (task, delta, cpu) in enumerate(ready):
                if task.phase == 2 and task.stage.table:
                    speed = min(1.0, machine.scan_slots / len(scans[task.stage.table]))
                    if task.stage.family == "join" and direct[task.stage.table] - {task.job.id}:
                        speed = min(speed, machine.fused_scan_share)
                    rate = dt / max(dt, task.service[2])
                    allowed = min(delta, speed * rate)
                    ready[k] = (task, allowed, cpu * allowed / delta)
            scale = machine.cores / max(machine.cores, sum(w[2] for w in ready))
            offset = step % len(ready) if ready else 0
            for task, delta, cpu in ready[offset:] + ready[:offset]:
                if task.job.end is not None:
                    continue
                try:
                    task.advance(now, dt, delta * scale, cpu * scale)
                except Exhausted as exc:
                    task.job.finish(str(exc), now + dt)
            for job in jobs:
                if job.status == "active":
                    try:
                        job.update(now + dt)
                    except Exhausted as exc:
                        job.finish(str(exc), now + dt)
            if all(job.end is not None for job in jobs):
                break
        for job in jobs:
            if job.end is None:
                job.finish("timeout", timeout)
        return dict(
            queries=[j.summary() for j in jobs],
            peak=memory.peak,
            disk_peak=round(disk.peak),
            disk_busy_s=round(disk.busy, 6),
        )
    finally:
        memory.close()


def format_run(label: str, res: dict, expected_fail_ids: set[int] | None = None) -> str:
    expected_fail_ids = expected_fail_ids or set()
    healthy_ok = all(
        (j["status"] == "ok") if j["id"] not in expected_fail_ids else (j["status"] != "ok")
        for j in res["queries"]
    )
    badge = "PASS" if healthy_ok else "FAIL"
    tot_sp = sum(j["compute_write"] + j["channel_write"] for j in res["queries"]) / GIB
    qs = " | ".join(
        f"Q{j['query']}({j['pool']}):{j['status']}[{j['seconds']:.1f}s,pk={j['peak']/GIB:.1f}G,sp={(j['compute_write']+j['channel_write'])/GIB:.1f}G]"
        for j in res["queries"]
    )
    return f"  [{badge}] {label:<28} | disk_pk={res['disk_peak']/GIB:5.2f}G tot_sp={tot_sp:5.2f}G | {qs}"


def run_all_showcases(lib: Path | None = None) -> dict[str, object]:
    ram = round(14.4 * GIB)
    disk = 20 * GIB
    m_rm = Machine(ram=ram, cores=32, disk=disk, allocator="rm", step=0.1, lib=lib)
    m_sc = Machine(ram=ram, cores=32, disk=disk, allocator="scheduler", step=0.1, lib=lib)
    report: dict[str, object] = {}

    print("TPC-H SF50 Showcase | 32 CPUs | 14.4 GiB KQP RAM | 20.0 GiB Spill Limit\n")

    # S1: FCFS Lock-in vs Per-Query Share in ONE pool (works even on unedited REACTIVE!)
    print("=== S1: Same-Pool FCFS Lock-In vs Per-Query Quota (Q4@0 + Q9@0 + Q5@0 + Mandatory Q18@24s in 'prod') ===")
    s1 = {}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [
            Request(plan(4, 50), "prod", 0, tier),
            Request(plan(9, 50), "prod", 0, tier),
            Request(plan(5, 50), "prod", 0, tier),
            Request(plan(18, 50), "prod", 24, replace(tier, spillable=False)),
        ]
        for aname, m in (("26-4-1 (RM)", m_rm), ("Branch (Sched)", m_sc)):
            key = f"{tname} | {aname}"
            s1[key] = run_mix(reqs, m)
            print(format_run(key, s1[key]))
    report["S1"] = s1

    # S2: Same-Pool 20 GiB Spill Rescue under Runaway Non-Spillable Query (id=3 is runaway Q4)
    print("\n=== S2: Same-Pool 20 GiB Spill Survival vs Runaway Query (Innocent Q13 + Q10 + Runaway Q4@10s in 'prod') ===")
    s2 = {}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [
            Request(plan(13, 50), "prod", 0, tier),
            Request(plan(10, 50), "prod", 0, tier),
            Request(plan(4, 50), "prod", 10, replace(tier, spillable=False)),
        ]
        for aname, m in (("26-4-1 (RM)", m_rm), ("Branch (Sched)", m_sc)):
            key = f"{tname} | {aname}"
            s2[key] = run_mix(reqs, m, report_working_set=(tier.tier != "reactive"))
            print(format_run(key, s2[key], expected_fail_ids={3}))
    report["S2"] = s2

    # S3: Per-Query Water-Filling inside ONE pool (Medium/Short Queries Protected from Heavy Hog)
    print("\n=== S3a: Per-Query Water-Filling in One Pool (Runaway Q4 + Mandatory Q18 + Medium Q3 & Q16 in 'prod') ===")
    s3a = {}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [
            Request(plan(4, 50), "prod", 0, replace(tier, spillable=False)),
            Request(plan(18, 50), "prod", 5, replace(tier, spillable=False)),
            Request(plan(3, 50), "prod", 8, tier),
            Request(plan(16, 50), "prod", 10, tier),
        ]
        for aname, m in (("26-4-1 (RM)", m_rm), ("Branch (Sched)", m_sc)):
            key = f"{tname} | {aname}"
            s3a[key] = run_mix(reqs, m)
            print(format_run(key, s3a[key], expected_fail_ids={1}))
    report["S3a"] = s3a

    print("\n=== S3b: Pure Spillable Same-Pool Stream (Heavy Q13 + Medium Q3@8s + Q14@10s + Q16@14s in 'prod') ===")
    s3b = {}
    for tname, tier in (("REACTIVE", REACTIVE), ("NOBLE (opt=True)", NOBLE), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [
            Request(plan(13, 50), "prod", 0, tier),
            Request(plan(3, 50), "prod", 8, tier),
            Request(plan(14, 50), "prod", 10, tier),
            Request(plan(16, 50), "prod", 14, tier),
        ]
        for aname, m in (("26-4-1 (RM)", m_rm), ("Branch (Sched)", m_sc)):
            key = f"{tname} | {aname}"
            s3b[key] = run_mix(reqs, m)
            print(format_run(key, s3b[key]))
    report["S3b"] = s3b

    # S4: Cross-Pool Static-Limit Catch-22 (Mixed Day vs Idle-Neighbor Night on ONE config)
    print("\n=== S4: Cross-Pool Catch-22 — Day (prod w=2: Q13+Q10 vs adhoc w=1: Runaway Q22) & Night (prod alone: Q13+Q10+Q3) ===")
    s4 = {}
    static_caps = {"prod": round(6.0 * GIB), "adhoc": round(8.4 * GIB)}
    weights = {"prod": 2.0, "adhoc": 1.0}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        day_reqs = [
            Request(plan(13, 50), "prod", 0, tier),
            Request(plan(10, 50), "prod", 0, tier),
            Request(plan(22, 50), "adhoc", 10, replace(tier, spillable=False)),
        ]
        night_reqs = [
            Request(plan(13, 50), "prod", 0, tier),
            Request(plan(10, 50), "prod", 0, tier),
            Request(plan(3, 50), "prod", 25, tier),
        ]
        ws = tier.tier != "reactive"
        for cfg_name, m, lims, wts in (
            ("26-4-1 (uncapped)", m_rm, None, None),
            ("26-4-1 (static cap)", m_rm, static_caps, None),
            ("Branch (Sched 2:1)", m_sc, None, weights),
        ):
            k_day = f"{tname} Day | {cfg_name}"
            k_night = f"{tname} Night | {cfg_name}"
            s4[k_day] = run_mix(day_reqs, m, pool_limits=lims, pool_weights=wts, report_working_set=ws)
            s4[k_night] = run_mix(night_reqs, m, pool_limits=lims, pool_weights=wts, report_working_set=ws)
            print(format_run(k_day, s4[k_day], expected_fail_ids={3}))
            print(format_run(k_night, s4[k_night]))
    report["S4"] = s4

    # S5: Model-Only Showcase — Mid-Probe Eviction & Wave Re-Expansion
    print("\n=== S5a: Model-Only Wave Re-Expansion (Long Q9+Q10 in 'batch' w=1 hit by 14s spike 2xQ16 in 'front' w=2 at t=35s) ===")
    s5a = {}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [
            Request(plan(9, 50), "batch", 0, tier),
            Request(plan(10, 50), "batch", 0, tier),
            Request(plan(16, 50), "front", 35, tier),
            Request(plan(16, 50), "front", 35, tier),
        ]
        for aname, m in (("26-4-1 (RM)", m_rm), ("Branch (Sched 1:2)", m_sc)):
            key = f"{tname} | {aname}"
            s5a[key] = run_mix(reqs, m, pool_weights={"batch": 1.0, "front": 2.0})
            print(format_run(key, s5a[key]))
    report["S5a"] = s5a

    print("\n=== S5b: Model-Only Mid-Probe Hash-Table Eviction (Q9 in Phase-2 Probing 10.3G -> VIP 2x Mandatory Q18 10.9G at t=95s) ===")
    s5b = {}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [
            Request(plan(9, 50), "batch", 0, tier),
            Request(plan(18, 50), "vip", 95, replace(tier, spillable=False)),
            Request(plan(18, 50), "vip", 95, replace(tier, spillable=False)),
        ]
        for aname, m in (("26-4-1 (RM)", m_rm), ("Branch (Sched 1:4)", m_sc)):
            key = f"{tname} | {aname}"
            s5b[key] = run_mix(reqs, m, pool_weights={"batch": 1.0, "vip": 4.0})
            print(format_run(key, s5b[key]))
    report["S5b"] = s5b

    return report


ALL_21_QUERIES = [q for q in range(1, 23) if q != 21]
MEDIUM_QUERIES = [3, 5, 14, 16, 18, 19]
SMALL_MANDATORY_QUERIES = [2, 3, 8, 12, 14]
HEAVY_QUERIES = [4, 7, 9, 10, 13, 20, 22]


def _mc1_seed(seed: int) -> dict[str, dict]:
    """MC1: Chaotic Poisson stream of 10 random queries from all 21 TPC-H queries in 1 pool (100% spillable)."""
    rng = random.Random(101000 + seed)
    qs = rng.sample(ALL_21_QUERIES, 10)
    t = 0.0
    arr = []
    for i, q in enumerate(qs):
        if i > 0:
            t += rng.expovariate(1.0 / 13.0)
        arr.append((q, round(t, 2)))

    ram, disk = round(14.4 * GIB), 20 * GIB
    out = {}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [Request(plan(q, 50), "prod", at, tier) for q, at in arr]
        ws = tier.tier != "reactive"
        for aname, alloc in (("26-4-1", "rm"), ("Branch", "scheduler")):
            m = Machine(ram=ram, cores=32, disk=disk, allocator=alloc, tick=0.1, step=0.1)
            out[f"{tname} | {aname}"] = run_mix(reqs, m, report_working_set=ws)
    return out


def _mc2_seed(seed: int) -> dict[str, dict]:
    """MC2: 100% spillable same-pool mix (2 random Heavy + 4 random Medium queries at Poisson arrivals)."""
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

    ram, disk = round(14.4 * GIB), 20 * GIB
    out = {}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("NOBLE", NOBLE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [Request(plan(q, 50), "prod", at, tier) for q, at, _ in events]
        ws = getattr(tier, "tier", "reactive") != "reactive"
        for aname, alloc in (("26-4-1", "rm"), ("Branch", "scheduler")):
            m = Machine(ram=ram, cores=32, disk=disk, allocator=alloc, tick=0.1, step=0.1)
            res = run_mix(reqs, m, report_working_set=ws)
            for j, (_, _, cls) in zip(res["queries"], events):
                j["cls"] = cls
            out[f"{tname} | {aname}"] = res
    return out


def _mc3_seed(seed: int) -> dict[str, dict]:
    """MC3: Same-pool chaotic arrivals with 2 spillable + 1 mandatory medium + 1 heavy runaway."""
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

    ram, disk = round(14.4 * GIB), 20 * GIB
    out = {}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [
            Request(plan(q, 50), "prod", at, tier if sp else replace(tier, spillable=False))
            for q, at, sp, _ in events
        ]
        ws = tier.tier != "reactive"
        for aname, alloc in (("26-4-1", "rm"), ("Branch", "scheduler")):
            m = Machine(ram=ram, cores=32, disk=disk, allocator=alloc, tick=0.1, step=0.1)
            res = run_mix(reqs, m, report_working_set=ws)
            for j, (_, _, _, role) in zip(res["queries"], events):
                j["role"] = role
            out[f"{tname} | {aname}"] = res
    return out


def _mc4_seed(seed: int) -> dict[str, dict]:
    """MC4: Two-pool stochastic traffic ('prod' w=2 + random 'adhoc' w=1 bursts and quiet periods)."""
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

    ram, disk = round(14.4 * GIB), 20 * GIB
    cap_45 = {"prod": round(6.5 * GIB), "adhoc": round(7.9 * GIB)}
    cap_60 = {"prod": round(8.6 * GIB), "adhoc": round(5.8 * GIB)}
    weights = {"prod": 2.0, "adhoc": 1.0}
    out = {}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [
            Request(plan(q, 50), pool, at, tier if sp else replace(tier, spillable=False))
            for q, pool, at, sp, _ in events
        ]
        ws = tier.tier != "reactive"
        for cname, alloc, lims, wts in (
            ("26-4-1 (uncap)", "rm", None, None),
            ("26-4-1 (cap45%)", "rm", cap_45, None),
            ("26-4-1 (cap60%)", "rm", cap_60, None),
            ("Branch (w=2:1)", "scheduler", None, weights),
        ):
            m = Machine(ram=ram, cores=32, disk=disk, allocator=alloc, tick=0.1, step=0.1)
            res = run_mix(reqs, m, pool_limits=lims, pool_weights=wts, report_working_set=ws)
            for j, (_, _, _, _, role) in zip(res["queries"], events):
                j["role"] = role
            out[f"{tname} | {cname}"] = res
    return out


def _mc5_seed(seed: int) -> dict[str, dict]:
    """MC5: Long background queries in 'batch' (w=1) hit by urgent 'vip' (w=4) mandatory burst at uniform U[10s, 95s]."""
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

    ram, disk = round(14.4 * GIB), 20 * GIB
    weights = {"batch": 1.0, "vip": 4.0}
    out = {}
    for tname, tier in (("REACTIVE", TIER_REACTIVE), ("CPP_PATCH", TIER_CPP_PATCH), ("FULL_MODEL", TIER_FULL_MODEL)):
        reqs = [
            Request(plan(q, 50), pool, at, tier if sp else replace(tier, spillable=False))
            for q, pool, at, sp, _ in events
        ]
        ws = tier.tier != "reactive"
        for aname, alloc in (("26-4-1", "rm"), ("Branch (w=1:4)", "scheduler")):
            m = Machine(ram=ram, cores=32, disk=disk, allocator=alloc, tick=0.1, step=0.1)
            res = run_mix(reqs, m, pool_weights=weights if alloc == "scheduler" else None, report_working_set=ws)
            for j, (_, _, _, _, role) in zip(res["queries"], events):
                j["role"] = role
            out[f"{tname} | {aname}"] = res
    return out


def run_monte_carlo(seeds: int = 50, workers: int = 8) -> dict[str, object]:
    print(f"TPC-H SF50 Monte-Carlo Chaos Benchmark ({seeds} random seeds/suite) | 32 CPUs | 14.4 GiB RAM | 20.0 GiB Spill\n")
    ctx = multiprocessing.get_context("fork")
    with ProcessPoolExecutor(max_workers=workers, mp_context=ctx) as pool:
        m1 = list(pool.map(_mc1_seed, range(seeds)))
        m2 = list(pool.map(_mc2_seed, range(seeds)))
        m3 = list(pool.map(_mc3_seed, range(seeds)))
        m4 = list(pool.map(_mc4_seed, range(seeds)))
        m5 = list(pool.map(_mc5_seed, range(seeds)))

    print(f"=== MC1: Chaotic All-21 TPC-H Poisson Stream in 1 Pool (N={seeds} seeds, {10*seeds} queries, 100% spillable) ===")
    for k in m1[0]:
        seeds_ok = q_ok = df = oom = 0
        tot_sp, dpk, med_sp = [], [], []
        for ep in m1:
            r = ep[k]
            dpk.append(r["disk_peak"] / GIB)
            tot_sp.append(sum(j["compute_write"] + j["channel_write"] for j in r["queries"]) / GIB)
            if all(j["status"] == "ok" for j in r["queries"]):
                seeds_ok += 1
            for j in r["queries"]:
                if j["status"] == "ok":
                    q_ok += 1
                    if j["query"] in MEDIUM_QUERIES:
                        med_sp.append((j["compute_write"] + j["channel_write"]) / GIB)
                elif j["status"] == "disk_full":
                    df += 1
                else:
                    oom += 1
        p90_sp = sorted(tot_sp)[int(0.9 * (seeds - 1))]
        print(
            f"  {k:<22} | pass_seeds={seeds_ok:2d}/{seeds} | q_ok={q_ok:3d}/{10*seeds} (disk_full={df:2d}, oom={oom:2d}) "
            f"| tot_sp={statistics.mean(tot_sp):5.2f}G (p90={p90_sp:5.2f}G) | disk_pk={statistics.mean(dpk):5.2f}G"
        )

    print(f"\n=== MC2: 100% Spillable Heavy + Medium Mix in 1 Pool (N={seeds} seeds, 2 Heavy + 4 Medium/seed) ===")
    for k in m2[0]:
        seeds_ok = df = oom = med_zero = med_cnt = 0
        tot_sp, dpk, med_sp, med_t = [], [], [], []
        for ep in m2:
            r = ep[k]
            dpk.append(r["disk_peak"] / GIB)
            tot_sp.append(sum(j["compute_write"] + j["channel_write"] for j in r["queries"]) / GIB)
            if all(j["status"] == "ok" for j in r["queries"]):
                seeds_ok += 1
            for j in r["queries"]:
                if j["status"] == "ok":
                    if j["cls"] == "medium":
                        med_cnt += 1
                        sp_g = (j["compute_write"] + j["channel_write"]) / GIB
                        med_sp.append(sp_g)
                        med_t.append(j["seconds"])
                        if sp_g < 0.05:
                            med_zero += 1
                elif j["status"] == "disk_full":
                    df += 1
                else:
                    oom += 1
        print(
            f"  {k:<22} | pass_seeds={seeds_ok:2d}/{seeds} (df={df:2d}, oom={oom:2d}) "
            f"| med_spill={statistics.mean(med_sp):4.2f}G (zero_spill={med_zero:3d}/{med_cnt}) "
            f"| tot_sp={statistics.mean(tot_sp):5.2f}G | disk_pk={statistics.mean(dpk):5.2f}G"
        )

    print(f"\n=== MC3: Same-Pool Random Runaway + Mandatory Medium + Spillable Neighbors (N={seeds} seeds) ===")
    for k in m3[0]:
        healthy_seeds = mand_ok = sp_ok = df = 0
        dpk, r_pk, sp_q_sp = [], [], []
        for ep in m3:
            r = ep[k]
            dpk.append(r["disk_peak"] / GIB)
            healthy = [j for j in r["queries"] if j["role"] != "runaway"]
            if all(j["status"] == "ok" for j in healthy):
                healthy_seeds += 1
            for j in r["queries"]:
                if j["role"] == "mand_med" and j["status"] == "ok":
                    mand_ok += 1
                elif j["role"] == "spill":
                    if j["status"] == "ok":
                        sp_ok += 1
                        sp_q_sp.append((j["compute_write"] + j["channel_write"]) / GIB)
                    elif j["status"] == "disk_full":
                        df += 1
                elif j["role"] == "runaway":
                    r_pk.append(j["peak"] / GIB)
        print(
            f"  {k:<22} | healthy_seeds={healthy_seeds:2d}/{seeds} | mand_med_ok={mand_ok:2d}/{seeds} "
            f"| spill_ok={sp_ok:3d}/{2*seeds} (df={df:2d}) | runaway_pk={statistics.mean(r_pk):5.2f}G "
            f"| neighbor_sp={statistics.mean(sp_q_sp):4.2f}G | disk_pk={statistics.mean(dpk):5.2f}G"
        )

    print(f"\n=== MC4: Two-Pool Stochastic Traffic ('prod' w=2 vs 'adhoc' w=1 bursts/quiet, N={seeds} seeds) ===")
    for k in m4[0]:
        p_seeds = p_ok = p_tot = df = 0
        p_sp, dpk = [], []
        for ep in m4:
            r = ep[k]
            dpk.append(r["disk_peak"] / GIB)
            pqs = [j for j in r["queries"] if j["role"] == "prod"]
            p_sp.append(sum(j["compute_write"] + j["channel_write"] for j in pqs) / GIB)
            if all(j["status"] == "ok" for j in pqs):
                p_seeds += 1
            for j in pqs:
                p_tot += 1
                if j["status"] == "ok":
                    p_ok += 1
                elif j["status"] == "disk_full":
                    df += 1
        print(
            f"  {k:<28} | prod_seeds_ok={p_seeds:2d}/{seeds} | prod_q_ok={p_ok:3d}/{p_tot} (disk_full={df:2d}) "
            f"| prod_sp={statistics.mean(p_sp):5.2f}G | disk_pk={statistics.mean(dpk):5.2f}G"
        )

    print(f"\n=== MC5: Model-Feature Study — Urgent VIP Burst at Uniform U[10s, 95s] Over Long Batch (N={seeds} seeds) ===")
    for k in m5[0]:
        all_ok = vip_ok = vip_tot = 0
        tot_sp = []
        for ep in m5:
            r = ep[k]
            tot_sp.append(sum(j["compute_write"] + j["channel_write"] for j in r["queries"]) / GIB)
            if all(j["status"] == "ok" for j in r["queries"]):
                all_ok += 1
            for j in r["queries"]:
                if j["role"] == "vip":
                    vip_tot += 1
                    if j["status"] == "ok":
                        vip_ok += 1
        print(
            f"  {k:<26} | all_ok_seeds={all_ok:2d}/{seeds} | vip_q_ok={vip_ok:3d}/{vip_tot} | tot_sp={statistics.mean(tot_sp):5.2f}G"
        )
    return {"MC1": len(m1), "MC2": len(m2), "MC3": len(m3), "MC4": len(m4), "MC5": len(m5)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lib", type=Path, help="override libsimulator_api.so path")
    parser.add_argument("--json", type=Path, help="write full showcase metrics to JSON")
    parser.add_argument("--mc", action="store_true", help="run multi-seed chaotic Monte-Carlo suites (MC1-MC5)")
    parser.add_argument("--seeds", type=int, default=50, help="number of random seeds per Monte-Carlo suite")
    args = parser.parse_args()
    if args.lib:
        os.environ["KQP_SIMULATOR_API_LIB"] = str(args.lib.resolve())
    if args.mc:
        report = run_monte_carlo(seeds=args.seeds)
    else:
        report = run_all_showcases(lib=args.lib)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
