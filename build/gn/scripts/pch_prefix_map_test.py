"""Check the global PCH prefix maps in GN's actual compiler argv (no build)."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from pch_check import argv_of


ROOT = Path(__file__).resolve().parents[3]
GLOBAL_PCH = "build/gn/pch/global/"


class PchPrefixMapTest(unittest.TestCase):
    def test_producers_and_consumers_map_both_spellings_of_the_source_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Use an external output directory: a literal "../../" must not pass.
            out = Path(tmp) / "out"
            subprocess.run(["gn", "gen", str(out), '--args=pch_mode="global"',
                            "--script-executable=" + sys.executable], cwd=ROOT, check=True)
            with (out / "compile_commands.json").open() as f:
                entries = json.load(f)

        producers = consumers = 0
        for entry in entries:
            producer = GLOBAL_PCH in entry["file"]
            if not producer:
                command = entry.get("command") or " ".join(entry["arguments"])
                if "-include-pch" not in command or GLOBAL_PCH not in command:
                    continue
            argv = argv_of(entry)
            if not producer and not any(a == "-include-pch" and GLOBAL_PCH in path
                                        for a, path in zip(argv, argv[1:])):
                continue
            relative = os.path.relpath(ROOT, entry["directory"])
            expected = ["-ffile-prefix-map=%s/=" % path for path in (ROOT, relative)]
            self.assertEqual([a for a in argv if a in expected], expected, entry["file"])
            if producer:
                producers += 1
            else:
                consumers += 1
        self.assertGreater(producers, 0, "no global PCH producer in the GN graph")
        self.assertGreater(consumers, 0, "no C++ consumer of a global PCH in the GN graph")


if __name__ == "__main__":
    unittest.main()
