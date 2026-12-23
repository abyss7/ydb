"""Memory admission and a single, capacity-limited read/write spill device."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from pathlib import Path

from engine import SimClient, find_default_library

from .profile import GIB, MIB


@dataclass(frozen=True)
class Machine:
    ram: int = 24 * GIB
    cores: int = 32
    disk: int = 20 * GIB
    bandwidth: float = 2048 * MIB
    channel: int = 8 * MIB
    scan_slots: int = 2        # concurrent isolated-rate scans of the same table
    fused_scan_share: float = .2
    reserve_pct: float = 20
    tick: float = .5
    step: float | None = None
    allocator: str = "scheduler"
    lib: Path | None = None

    def __post_init__(self):
        if self.allocator not in ("scheduler", "rm"):
            raise ValueError("allocator must be scheduler or rm")
        for value in (self.ram, self.cores, self.bandwidth, self.channel, self.tick,
                      self.scan_slots):
            if not isfinite(value) or value <= 0:
                raise ValueError("expected finite positive resource limits and time steps")
        if not 0 < self.fused_scan_share <= 1:
            raise ValueError("fused scan share must be in (0, 1]")
        if self.disk < 0 or not 0 <= self.reserve_pct <= 100:
            raise ValueError("invalid disk capacity or mandatory reserve")
        if self.step is not None and not 0 < self.step <= self.tick:
            raise ValueError("invalid disk, reserve or step > tick")


class Exhausted(Exception):
    """Only the query making the failed request is terminated."""


class Memory:
    """One real scheduler per run, or an RM-like global yellow zone."""

    def __init__(self, machine, pools):
        self.cfg = machine
        self.sim = None
        self.used = self.peak = 0
        self.next_tick = 0
        if machine.allocator == "scheduler":
            self.sim = SimClient(machine.lib or find_default_library())
            self.sim.limits(machine.cores, int(machine.ram), machine.reserve_pct)
            for pool in sorted(pools):
                self.sim.pool(pool)

    def advance(self, now):
        if self.sim:
            self.sim.at(round(now * 1e6))
            if now + 1e-9 >= self.next_tick:
                self.sim.update()
                self.next_tick += self.cfg.tick

    def register(self, job, estimate):
        if self.sim:
            self.sim.query(job.id, job.request.pool, estimate)

    def available(self, job):
        if self.sim:
            return self.sim.avail(job.id)
        return int(self.cfg.ram * (1 - self.cfg.reserve_pct / 100)) - self.used

    def change(self, job, delta, optional=False):
        if delta > 0:
            if self.sim:
                if not self.sim.mem(job.id, delta, optional):
                    return False
            elif delta > (self.available(job) if optional else self.cfg.ram - self.used):
                return False
        elif delta < 0 and self.sim:
            self.sim.free(job.id, -delta)
        self.used += delta
        job.used += delta
        self.peak = max(self.peak, self.used)
        job.peak = max(job.peak, job.used)
        return True

    def finish(self, job):
        if self.sim:
            self.sim.query_end(job.id)
        self.used -= job.used
        job.used = 0

    def close(self):
        if self.sim:
            self.sim.close()


class Disk:
    def __init__(self, machine):
        self.cfg = machine
        self.used = self.peak = 0
        self.active = []
        self.busy = 0.

    def advance(self):
        # Processor sharing, redistributing unused slices of short requests.
        budget = self.cfg.step * self.cfg.bandwidth
        while self.active and budget > 1e-6:
            share = budget / len(self.active)
            remaining = []
            for stream in self.active:
                amount = min(share, stream.pending)
                stream.pending -= amount
                budget -= amount
                self.busy += amount / self.cfg.bandwidth
                if stream.reading:
                    stream.stored -= amount
                    self.used -= amount
                    stream.job.read += amount
                if stream.pending > 0:
                    remaining.append(stream)
            self.active = remaining


class Stream:
    """One FIFO per task or channel. Writes reserve space; reads consume it."""

    def __init__(self, job, channel=False):
        self.job = job
        self.disk = job.disk
        self.channel = channel
        self.pending = self.stored = 0.
        self.reading = False
        job.streams.append(self)

    def write(self, size):
        if size <= 0:
            return
        if size + self.disk.used > self.disk.cfg.disk:
            raise Exhausted("disk_full")
        if not self.pending:
            self.disk.active.append(self)
            self.reading = False
        assert not self.reading
        self.pending += size
        self.stored += size
        self.disk.used += size
        self.disk.peak = max(self.disk.used, self.disk.peak)
        if self.channel:
            self.job.channel_write += size
        else:
            self.job.compute_write += size

    def drain(self):
        if self.pending:
            return False
        if self.stored > .01:
            self.reading = True
            self.pending = self.stored
            self.disk.active.append(self)
            return False
        return True

    def close(self):
        if self.pending:
            self.disk.active.remove(self)
        self.disk.used -= self.stored
        self.stored = self.pending = 0.
