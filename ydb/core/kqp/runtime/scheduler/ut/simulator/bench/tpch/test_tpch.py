"""Model invariants independent of a GN installation (run from bench/)."""

import unittest
from collections import Counter
from dataclasses import replace

from . import Behavior, GIB, MIB, Machine, PATIENT, REACTIVE, Request, plan, simulate


RM = Machine(allocator="rm", step=.2)


class PhysicalPlans(unittest.TestCase):
    def test_graph(self):
        counts = [18, 36, 38, 48, 21, 11, 41, 23, 21, 22, 49, 33, 43, 26, 37, 61,
                  34, 43, 26, 29, 84, 34]
        for q, expected in enumerate(counts, 1):
            p = plan(q)
            self.assertEqual(sum(s.tasks for s in p.stages), expected, q)
            # Every channel has a producer in the same execution phase. Neither
            # CTE reuse nor broadcast expansion should duplicate measured bytes.
            ports = Counter()
            for c in p.channels():
                ports[c.target[0], c.port] += c.bytes
                if c.kind == "Map":
                    self.assertEqual(c.source[1], c.target[1])
            seen = {}
            for s in p.stages:
                for i, edge in enumerate(s.inputs):
                    self.assertEqual(seen[edge.source], s.phase)
                    self.assertEqual(ports[s.id, i], edge.bytes)
                seen[s.id] = s.phase

    def test_ctes_and_precompute(self):
        self.assertEqual(len(list(plan(13).channels())), 147)
        q21 = list(plan(21).channels())
        self.assertEqual(len(q21), 751)
        self.assertEqual(len({c.port for c in q21 if c.source[0] == 4 and c.target[0] == 16}), 2)
        self.assertEqual({s.phase for s in plan(22).stages}, {0, 1})

    def test_scale(self):
        def scan_rows(sf):
            return {s.table: s.scan_rows for s in plan(9, sf).stages if s.table}
        self.assertEqual(scan_rows(100)["lineitem"], 2 * scan_rows(50)["lineitem"])
        self.assertEqual(scan_rows(100)["nation"], 25)
        self.assertLess(scan_rows(2.5)["lineitem"], scan_rows(5)["lineitem"])
        for sf in (0, -1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                plan(1, sf)


class Replay(unittest.TestCase):
    def test_interchangeable_behavior(self):
        p = plan(13)
        def compact(stage, lane):
            return Behavior(footprint=.35) if stage.family == "join" else REACTIVE
        reactive = simulate([Request(p)], RM)["queries"][0]
        compacted = simulate([Request(p, behavior=compact)], RM)["queries"][0]
        self.assertEqual((reactive["status"], compacted["status"]), ("ok", "ok"))
        self.assertGreater(reactive["compute_write"], 0)
        self.assertEqual(reactive["read"], reactive["compute_write"])
        self.assertEqual(compacted["compute_write"], 0)
        self.assertLess(compacted["peak"], reactive["peak"])

    def test_exhaustion_is_local(self):
        result = simulate([Request(plan(13)), Request(plan(6), at=80)],
                          replace(RM, disk=64 * MIB))
        self.assertEqual([j["status"] for j in result["queries"]], ["disk_full", "ok"])
        self.assertLessEqual(result["disk_peak"], 64 * MIB)

    def test_repeatable_concurrency(self):
        requests = [Request(plan(3), "front"), Request(plan(13), "batch", 6, PATIENT)]
        result = simulate(requests, RM)
        self.assertEqual(result, simulate(requests, RM))
        self.assertLessEqual(result["peak"], RM.ram)
        self.assertEqual([j["status"] for j in result["queries"]], ["ok", "ok"])
        self.assertGreater(result["queries"][1]["wait_task_s"], 0)

    def test_shared_cpu_and_disk(self):
        p = plan(1)
        single = simulate([Request(p)], replace(RM, cores=2, scan_slots=2))["queries"][0]
        pair = simulate([Request(p), Request(p)], replace(RM, cores=2, scan_slots=2))
        for j in pair["queries"]:
            self.assertGreater(j["seconds"], 1.8 * single["seconds"])
        fast = simulate([Request(plan(13))], RM)
        slow = simulate([Request(plan(13))], replace(RM, bandwidth=256 * MIB))
        self.assertGreater(slow["queries"][0]["seconds"], fast["queries"][0]["seconds"])
        self.assertGreater(slow["disk_busy_s"], fast["disk_busy_s"])

    def test_channel_spill_and_phase_order(self):
        r = simulate([Request(plan(2))], RM)["queries"][0]
        self.assertGreater(r["channel_write"], 0)
        self.assertEqual(r["channel_write"], r["read"])
        phases = []
        def inspect(now, job):
            phases.append(job.phase)
        r = simulate([Request(plan(22))], replace(RM, ram=32 * GIB), sample=inspect)
        self.assertEqual(r["queries"][0]["status"], "ok")
        self.assertIn(1, phases)
        self.assertEqual(phases, sorted(phases))


if __name__ == "__main__":
    unittest.main()
