"""Replaceable memory behavior for an individual DQ task's fused program."""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil

from .profile import MIB, Stage
from .resources import Exhausted, Stream


@dataclass(frozen=True)
class Behavior:
    optional: bool = False
    patience: float = 0.       # seconds before converting a refusal to spill
    reclaim: bool = False      # inspect availability even on a plateau
    spillable: bool = True
    partitions: int = 64
    footprint: float = 1.
    growth_power: float = 1.
    write_ratio: float = 1.
    quantum: int = MIB
    release_rate: float = 256 * MIB
    replay_rate: float = 420 * MIB  # serialized bytes per CPU second

    def __post_init__(self):
        if self.patience < 0 or min(self.partitions, self.footprint, self.growth_power,
                                    self.write_ratio, self.quantum, self.release_rate,
                                    self.replay_rate) <= 0:
            raise ValueError("invalid operator behavior")

    def fraction(self, stage: Stage, target: int, available: int, held: int) -> float:
        """Bucket choice on pressure; override e.g. for cost-aware selection."""
        # A build bucket also avoids its future index. The earlier the yellow
        # zone is reached, the more probe tuples must follow it to disk.
        relief = .5 if stage.family == "join" else 1.
        deficit = max(0, target - held - available)
        return min(1., max(1, ceil(self.partitions * deficit / target / relief)) / self.partitions)


REACTIVE = Behavior()
NOBLE = Behavior(optional=True)
PATIENT = Behavior(optional=True, patience=1.)
RECLAIMABLE = Behavior(optional=True, reclaim=True)


class Operator:
    """Pack -> index -> probe/aggregate -> replay/drain, with sticky eviction."""

    def __init__(self, job, stage, lane, behavior):
        self.job = job
        self.stage = stage
        self.policy = behavior
        self.io = Stream(job)
        self.quota = MIB  # included in startup admission
        weight = (1 + stage.skew * (2 * lane / (stage.tasks - 1) - 1)
                  if stage.tasks > 1 else 1) / stage.tasks
        self.target = max(MIB, round(stage.state * weight * behavior.footprint))
        self.packed = min(self.target, round(stage.packed * weight * behavior.footprint))
        self.resident = min(self.target, round(stage.resident * weight * behavior.footprint))
        self.build = stage.spill_build * weight * behavior.write_ratio
        self.probe = stage.spill_probe * weight * behavior.write_ratio
        self.external = 0.
        self.ceiling = None
        self.reclaiming = False
        self.written = self.wait = self.replay = 0.
        self.peak = MIB
        self.spillable = behavior.spillable and self.build > 0 and self.target > 2 * MIB

    def demand(self, phase, progress):
        progress = progress ** self.policy.growth_power
        if phase == 0:
            size = self.packed * progress
        elif phase == 1:
            size = self.packed + (self.target - self.packed) * progress
        elif self.stage.family == "join":
            size = self.resident
        elif self.stage.family in ("aggregate", "sort"):
            size = self.target * progress ** self.stage.growth
        else:
            size = self.target
        # A spill decision cannot instantaneously return all its memory to
        # sibling builders. They still need the old buffers until the write
        # finishes. Stop growing the build; shed spilled buckets at probe.
        if self.external:
            if phase < 2:
                size = self.ceiling
            else:
                size = min(self.ceiling, size * max(1 / self.policy.partitions, 1 - self.external))
        return max(MIB, ceil(size / self.policy.quantum) * self.policy.quantum)

    def resize(self, amount, optional=False):
        if not self.job.memory.change(self.job, amount - self.quota, optional):
            return False
        self.quota = amount
        self.peak = max(self.peak, amount)
        return True

    def evict(self, available):
        if not self.spillable or self.external >= 1:
            return False
        p = self.policy
        fraction = p.fraction(self.stage, self.target, available, self.quota)
        self.external = min(1., max(self.external + 1 / p.partitions, fraction))
        self.ceiling = self.quota
        return True

    def spill(self, phase, progress):
        if not self.external:
            return
        if self.stage.family == "join":
            # During ingestion the existing packed pages still fit. Evict
            # overflowing pages incrementally; only index construction forces
            # the rest of the selected partitions out.
            if phase == 0:
                progress = max(0., progress - .92 * self.ceiling / max(1, self.packed))
            data = self.build * (progress if phase == 0 else 1)
            if phase == 2:
                data += self.probe * progress
        else:
            data = self.build * progress
        amount = max(0, self.external * data - self.written)
        self.io.write(amount)
        self.written += amount

    def advance(self, phase, progress, dt):
        """Return False on a cooperative pause. Reactive checks only on growth."""
        amount = self.demand(phase, progress)
        memory = self.job.memory
        if amount > self.quota:
            optional = self.policy.optional and self.spillable and self.external < 1
            granted = self.resize(amount, optional)
            if not granted and optional and self.wait < self.policy.patience:
                self.wait += dt
                self.job.wait += dt
                return False
            self.wait = 0.
            if not granted or (not optional and self.spillable and memory.available(self.job) < 0):
                if self.evict(memory.available(self.job)):
                    amount = self.demand(phase, progress)
                    if amount > self.quota and not self.resize(amount):
                        raise Exhausted("oom")
                elif not granted:
                    raise Exhausted("oom")
        self.spill(phase, progress)
        if amount < self.quota and not self.reclaiming:
            self.resize(amount)
        return True

    def reclaim(self, phase, progress, dt):
        if not self.policy.reclaim or not self.spillable or self.quota <= MIB or self.io.pending:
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
        if self.written:
            self.resize(min(self.quota, max(MIB, self.target // self.policy.partitions)))
            self.replay = self.written / self.policy.replay_rate
        elif self.stage.family == "join":
            self.resize(MIB)
