"""Deterministic, concurrent DQ pipelines on a virtual clock."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from typing import Callable

from .operators import Behavior, Operator, REACTIVE
from .profile import MIB, Plan, Stage
from .resources import Disk, Exhausted, Machine, Memory, Stream


@dataclass(frozen=True)
class Request:
    plan: Plan
    pool: str = "prod"
    at: float = 0.
    behavior: Behavior | Callable[[Stage, int], Behavior] = REACTIVE

    def __post_init__(self):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", self.pool) or self.pool == "default":
            raise ValueError("use a named scheduler pool")
        if not math.isfinite(self.at) or self.at < 0:
            raise ValueError("invalid arrival time")


class Pipe:
    def __init__(self, spec, src, dst):
        self.src, self.dst = src, dst
        self.phase = 0 if spec.kind == "Broadcast" else 2
        self.size = spec.bytes
        self.capacity = min(spec.bytes, src.job.cfg.channel)
        self.stream = Stream(src.job, channel=True) if spec.spillable else None
        self.reader = Stream(src.job, channel=True) if spec.spillable else None
        src.outputs.append(self)
        dst.inputs[self.phase].append(self)

    def consumed(self):
        if self.dst.phase == self.phase:
            return self.dst.progress
        return float(self.dst.phase > self.phase)

    def limit(self, step):
        if self.stream:
            return self.src.output if self.stream.pending else 1.
        # Cut-through for a receiver that can run this tick. A stopped receiver
        # can only accept another channel buffer, regardless of the tick length.
        credit = self.capacity / max(1, self.size) if self.size else 1.
        if self.dst.phase == self.phase and not self.dst.op.io.pending:
            credit += step / max(step, self.dst.service[self.phase])
        return self.consumed() + credit

    def buffer(self):
        queued = max(0, round((self.src.output - self.consumed()) * self.size))
        if self.stream:
            # Only the change of the overflow is I/O. A slow reader must not
            # re-read the entire spool every time the producer appends a row.
            excess = max(0, queued - self.capacity) - self.stream.stored
            if excess > 0:
                self.stream.write(excess)
            elif excess < 0 and not self.stream.pending:
                self.stream.stored += excess
                self.reader.stored -= excess
                self.reader.drain()
        return min(queued, self.capacity)


class Task:
    def __init__(self, job, stage, lane):
        self.job, self.stage, self.lane = job, stage, lane
        policy = job.request.behavior
        self.op = Operator(job, stage, lane, policy(stage, lane) if callable(policy) else policy)
        self.inputs = {0: [], 2: []}
        self.outputs = []
        self.phase = 0 if any(i.kind == "Broadcast" for i in stage.inputs) else 2
        self.progress = self.output = 0.
        self.service = stage.service
        self.load = stage.cpu / stage.tasks / max(sum(self.service), 1e-12)
        self.finished = None

    def ready(self, dt):
        if self.finished is not None:
            return None
        phase = self.phase
        if phase < 3:
            self.op.reclaim(phase, self.progress, dt)
        if self.op.io.pending:
            return None
        if phase == 3:
            if not self.op.io.drain():
                return None
            if self.op.replay > 0:
                return (0., min(1., self.op.replay / dt))
        duration = self.service[phase]
        limit = min(1., self.progress + dt / max(duration, dt))
        for pipe in self.inputs.get(phase, ()):
            if pipe.reader and pipe.reader.pending:
                return None
            limit = min(limit, pipe.src.output)
        if phase == (3 if self.stage.blocking else 2):
            for pipe in self.outputs:
                limit = min(limit, pipe.limit(dt))
        if limit <= self.progress + 1e-12:
            return None
        delta = limit - self.progress
        return (delta, self.load * duration * delta / dt)

    def advance(self, now, dt, delta, cpu):
        if not delta:  # CPU work to reconstruct the spilled partitions
            self.op.replay = max(0., self.op.replay - cpu * dt)
            self.job.cpu += cpu * dt
            return
        progress = self.progress + delta
        if progress >= 1 - 1e-10:
            progress = 1.
        if self.phase < 3 and not self.op.advance(self.phase, progress, dt):
            return
        self.job.cpu += cpu * dt
        self.progress = progress
        if self.phase == (3 if self.stage.blocking else 2):
            # A streaming consumer may overlap probe but cannot observe EOF
            # before its producer has drained the last external partition.
            self.output = min(progress, .999999) if self.phase == 2 and self.op.written else progress
        if progress < 1:
            return
        self.phase += 1
        self.progress = 0.
        if self.phase == 3:
            self.op.start_replay()
        if self.phase == 4:
            self.output = 1.
            self.op.resize(0)
            self.finished = now + dt


class Job:
    def __init__(self, qid, request, memory, disk):
        self.id, self.request = qid, request
        self.memory, self.disk, self.cfg = memory, disk, disk.cfg
        self.used = self.peak = self.buffers = 0
        self.compute_write = self.channel_write = self.read = 0.
        self.cpu = self.wait = 0.
        self.tasks, self.pipes, self.streams = [], [], []
        self.phase = 0
        self.status = "pending"
        self.end = None

    def start_phase(self):
        stages = [s for s in self.request.plan.stages if s.phase == self.phase]
        if not stages:
            return False
        group = {(s.id, i): Task(self, s, i) for s in stages for i in range(s.tasks)}
        self.group = list(group.values())
        self.tasks.extend(self.group)
        self.pipes = [Pipe(c, group[c.source], group[c.target])
                      for c in self.request.plan.channels() if c.target in group]
        if self.status == "pending":
            estimate = sum((1 if s.family == "stream" else 30) * MIB * s.tasks for s in stages)
            self.memory.register(self, estimate)
            self.status = "active"
        if not self.memory.change(self, len(group) * MIB):
            raise Exhausted("startup")
        return True

    def update(self, now):
        buffered = sum(pipe.buffer() for pipe in self.pipes)
        if buffered != self.buffers:
            if not self.memory.change(self, buffered - self.buffers):
                raise Exhausted("channel_oom")
            self.buffers = buffered
        if all(t.finished is not None for t in self.group) and not any(
                stream.pending or stream.stored > .01 for stream in self.streams):
            self.phase += 1
            if not self.start_phase():
                self.finish("ok", now)

    def finish(self, status, now):
        self.status, self.end = status, now
        for stream in self.streams:
            stream.close()
        self.memory.finish(self)

    def summary(self):
        request = self.request
        return dict(id=self.id, query=request.plan.query, sf=request.plan.sf, pool=request.pool,
                    status=self.status, seconds=round(self.end - request.at, 6),
                    tasks=len(self.tasks), peak=self.peak, cpu_s=round(self.cpu, 6),
                    compute_write=round(self.compute_write), channel_write=round(self.channel_write),
                    read=round(self.read), wait_task_s=round(self.wait, 6),
                    spilled_tasks=sum(t.op.written > 0 for t in self.tasks))


def simulate(requests, machine=Machine(), *, sample=None, timeout=None):
    """Run requests together. Optional sample(now, job) sees live task and disk state."""
    requests = list(requests)
    if not requests:
        raise ValueError("empty workload")
    if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("expected a positive virtual time limit")
    if machine.step is None:
        # Bound quantization error on subsecond plans. Keep the same quantum
        # for every job sharing the machine, including delayed arrivals.
        smallest = min(r.plan.sf for r in requests)
        machine = replace(machine, step=min(machine.tick, .1, max(.005, .005 * smallest)))
    disk = Disk(machine)
    memory = Memory(machine, {r.pool for r in requests})
    jobs = [Job(i, r, memory, disk) for i, r in enumerate(requests, 1)]
    dt = machine.step
    if timeout is None:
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
            # Count one scan per query/table, not one per shard. A backpressured
            # scan doesn't compete until its consumer can make progress.
            for k, (task, delta, cpu) in enumerate(ready):
                if task.phase == 2 and task.stage.table:
                    speed = min(1., machine.scan_slots / len(scans[task.stage.table]))
                    # In the shared-table traces a scan fused with a join
                    # spends most of its time waiting behind a direct reader.
                    if task.stage.family == "join" and direct[task.stage.table] - {task.job.id}:
                        speed = min(speed, machine.fused_scan_share)
                    rate = dt / max(dt, task.service[2])
                    allowed = min(delta, speed * rate)
                    ready[k] = (task, allowed, cpu * allowed / delta)
            # Fluid CPU sharing, identical for both allocators. Rotate grants
            # so that the last query is not always first to see the yellow zone.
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
                    if sample:
                        sample(now + dt, job)
            if all(job.end is not None for job in jobs):
                break
        for job in jobs:
            if job.end is None:
                if job.status == "pending":
                    job.status, job.end = "not_started", job.request.at
                else:
                    job.finish("timeout", timeout)
        assert memory.used == 0 and abs(disk.used) < 1 and not disk.active
        return dict(queries=[j.summary() for j in jobs], peak=memory.peak,
                    disk_peak=round(disk.peak), disk_busy_s=round(disk.busy, 6))
    finally:
        memory.close()
