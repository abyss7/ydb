import json
import os
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import link_slot_weak as weak
from link_slot_weak import compile_argv


class DepfileTest(unittest.TestCase):
    def test_relative_dependencies_and_make_escaping(self):
        with tempfile.TemporaryDirectory() as tmp:
            dep = Path(tmp) / "weak.d"
            dep.write_text("out.h: a.h \\\n types\\ with\\ \\#$$\\:.h\n")
            self.assertEqual(weak.read_deps(dep, tmp), {
                os.path.join(tmp, "a.h"), os.path.join(tmp, "types with #$:.h")})


class CacheTest(unittest.TestCase):
    OLD = "_ZN4NYql17TInputStreamValueC1EPN7NKikimr8NMiniKQL16TMemoryUsageInfoEPNS_11IInputStateE"
    NEW = "_ZN4NYql17TInputStreamValueC1EPN7NKikimr8NMiniKQL17TMemoryUsageApiV1EPNS_11IInputStateE"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="weak cache ")
        self.addCleanup(tmp.cleanup)
        self.root, self.build = Path(tmp.name) / "src", Path(tmp.name) / "build"
        self.root.mkdir()
        self.build.mkdir()
        self.header = self.root / "slot.h"
        self.transitive = self.root / "types with #$:.h"
        self.source = self.root / "own.cpp"
        self.source_header = self.root / "own.h"
        self.header.write_text('namespace NYql { void f(); void own(); }\n')
        self.transitive.write_text(self.OLD)
        self.source.write_text('#include "own.h"\n')
        self.source_header.write_text("_Zown")
        self.cc = self.build / "cc.json"
        self.out, self.stamp, self.dep = (self.build / n for n in ("weak.h", "weak.stamp", "weak.d"))
        # Header and source commands have different working directories.
        self.entries = [
            {"directory": str(self.build), "file": "../src/flags.cpp",
             "arguments": ["clang++", "-DHEADER", "-c", "../src/flags.cpp", "-o", "flags.o"]},
            {"directory": str(self.root), "file": "own.cpp",
             "arguments": ["clang++", "-DSOURCE", "-c", "own.cpp", "-o", "own.o"]},
            {"directory": str(self.build), "file": "../src/other.cpp",
             "arguments": ["clang++", "-DOTHER", "-c", "../src/other.cpp", "-o", "other.o"]},
        ]
        self.save_commands()

    def save_commands(self):
        self.cc.write_text(json.dumps(self.entries))

    def fake_ast(self, directory, argv, filters, text=None, path=None, deps=()):
        # Fake only Clang, including its transitive depfile. The real declared,
        # defined, rendering and cache code run, including source subtraction.
        dep = deps[deps.index("-MF") + 1]
        output = deps[deps.index("-MQ") + 1]
        if path is None:
            inputs = [self.header, self.transitive]
            nodes = [{"kind": "FunctionDecl", "loc": {"file": str(self.header)}, "mangledName": n}
                     for n in (self.transitive.read_text(), "_Zown")]
        else:
            inputs = [self.source, self.source_header]
            nodes = [{"kind": "FunctionDecl", "loc": {"file": str(self.source)},
                      "mangledName": self.source_header.read_text(),
                      "inner": [{"kind": "CompoundStmt"}]}]
        Path(dep).write_text(weak.depfile_escape(output) + ": \\\n " + " ".join(
            weak.depfile_escape(os.path.relpath(p, directory)) for p in inputs) + "\n")
        return nodes

    def run_main(self, cached=False, sources=True):
        argv = ["link_slot_weak.py", "--slot", "s", "--compile-commands", str(self.cc),
                "--root", str(self.root), "--header", "slot.h", "--flags-from", "flags.cpp",
                "--output", "weak.h", "--depfile", "weak.d", "--stamp", "weak.stamp"]
        if sources:
            argv += ["--source", "own.cpp"]
        side_effect = AssertionError("cache hit must not dump any AST") if cached else self.fake_ast
        cwd = os.getcwd()
        try:
            os.chdir(self.build)
            with patch.object(sys, "argv", argv), \
                 patch.object(weak, "ast", side_effect=side_effect) as dumps, \
                 patch.object(weak.subprocess, "run", side_effect=AssertionError("unexpected compiler")):
                weak.main()
            self.assertEqual(dumps.call_count, 0 if cached else (2 if sources else 1))
        finally:
            os.chdir(cwd)

    def test_same_inputs_skip_header_and_source_ast(self):
        self.run_main()
        before = self.out.stat().st_mtime_ns
        self.run_main(cached=True)
        self.assertEqual(self.out.stat().st_mtime_ns, before)

    def test_unrelated_flags_skip_ast_and_restore_full_depfile(self):
        self.run_main()
        before = self.out.stat().st_mtime_ns
        dep_before = self.dep.read_text()
        self.dep.unlink()                 # Ninja may consume it
        self.entries[2]["arguments"].insert(1, "-DUNRELATED_CHANGE")
        self.save_commands()
        self.run_main(cached=True)
        self.assertEqual(self.out.stat().st_mtime_ns, before)
        self.assertEqual(self.dep.read_text(), dep_before)
        deps = weak.read_deps(self.dep, str(self.build))
        self.assertTrue({str(p) for p in (
            self.header, self.transitive, self.source, self.source_header, self.cc)} <= deps)

    def test_transitive_abi_change_with_unchanged_flags(self):
        self.run_main()
        self.transitive.write_text(self.NEW)
        self.run_main()
        self.assertIn(".weak " + self.NEW, self.out.read_text())
        self.assertNotIn(self.OLD, self.out.read_text())
        self.run_main(cached=True)

    def test_source_transitive_dependency_changes_defined_symbols(self):
        self.run_main()
        self.assertNotIn(".weak _Zown", self.out.read_text())
        self.source_header.write_text("_Zother")
        self.run_main()
        self.assertIn(".weak _Zown", self.out.read_text())
        self.run_main(cached=True)

    def test_direct_inputs_invalidate_but_unchanged_names_keep_output_mtime(self):
        self.run_main()
        before = self.out.stat().st_mtime_ns
        for path in (self.header, self.source):
            with self.subTest(path=path):
                path.write_text(path.read_text() + "// changed\n")
                self.run_main()
                self.assertEqual(self.out.stat().st_mtime_ns, before)
                self.run_main(cached=True)

    def test_borrowed_header_and_source_flags_invalidate(self):
        self.run_main()
        for index in (0, 1):
            with self.subTest(index=index):
                self.entries[index]["arguments"].insert(1, "-DCHANGED")
                self.save_commands()
                self.run_main()
                self.run_main(cached=True)

    def test_source_list_is_part_of_cache_key(self):
        self.run_main()
        self.run_main(sources=False)
        self.assertIn(".weak _Zown", self.out.read_text())
        self.run_main(cached=True, sources=False)

    def test_missing_output_is_recreated(self):
        self.run_main()
        self.out.unlink()
        self.run_main()
        self.assertIn(self.OLD, self.out.read_text())
        self.run_main(cached=True)

    def test_changed_input_with_restored_mtime_is_not_a_hit(self):
        self.run_main()
        st = self.source_header.stat()
        self.source_header.write_text("_Znew")       # same size
        os.utime(self.source_header, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.run_main()
        self.assertIn(".weak _Zown", self.out.read_text())

    def test_missing_dependency_is_not_a_hit(self):
        self.run_main()
        self.transitive.unlink()
        with self.assertRaises(FileNotFoundError):
            self.run_main()

    def test_legacy_and_broken_stamps_are_rebuilt_once(self):
        for text in ("old-flags-hash\n", "{", "{}", "[]"):
            with self.subTest(stamp=text):
                self.stamp.write_text(text)
                self.run_main()
                self.run_main(cached=True)


class CompileArgvTest(unittest.TestCase):
    def test_borrowed_generated_source_is_not_an_input(self):
        with tempfile.TemporaryDirectory() as build:
            relative = "gen/certs with spaces/certs_resources.cpp"
            absolute = os.path.join(build, relative)
            # Deliberately absent, as in a sampled build. Path matching must
            # work without building this unrelated generated translation unit.
            self.assertFalse(os.path.exists(absolute))
            flags = ["clang++", "-Igen", "-DRESOURCE=" + relative, "-std=c++20"]
            spellings = [
                (relative, absolute),
                (absolute, relative),
                (relative, "./gen/../" + relative),
                (relative, relative),
            ]
            for file, source_arg in spellings:
                argv = flags + [
                    "-c", source_arg, "-o", "certs.o", "-MD", "-MF", "certs.o.d",
                    "-include-pch", "unbuilt.pch", "-include", "unbuilt_slot.h",
                    "-Xclang", "-include", "-Xclang", "another_unbuilt_slot.h",
                ]
                for field in ("command", "arguments"):
                    with self.subTest(file=file, source_arg=source_arg, field=field):
                        entry = {"directory": build, "file": file}
                        entry[field] = " ".join(shlex.quote(a) for a in argv) if field == "command" else argv
                        directory, actual = compile_argv([entry], None, build)
                        self.assertEqual(directory, build)
                        self.assertEqual(actual, flags)

    def test_distinct_positional_input_is_not_removed(self):
        with tempfile.TemporaryDirectory() as build:
            source = "gen/a/source.cpp"
            other = "gen/b/source.cpp"
            entry = {
                "directory": build,
                "file": source,
                "arguments": ["clang++", "-c", os.path.join(build, source), other],
            }
            _, argv = compile_argv([entry], None, build)
            self.assertEqual(argv, ["clang++", other])


if __name__ == "__main__":
    unittest.main()
