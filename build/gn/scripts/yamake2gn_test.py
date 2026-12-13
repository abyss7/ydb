import io
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import yamake2gn


def read(path):
    with open(path) as f:
        return f.read()


class DqCodegenTest(unittest.TestCase):
    def test_follows_annotation_round_trip(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "codec"))
            path = os.path.join(root, "codec", "ya.make")
            with open(path, "w") as f:
                f.write("LIBRARY()\n# gn: slot codec follows mode\n"
                        "SRCS(api.h  # gn: slot codec\n)\nEND()\n")
            mod = yamake2gn.parse_yamake(path, "codec", root)
            self.assertEqual(mod.slot_follows, {"codec": "mode"})
            text = yamake2gn._render_target("slot_interface_group", "codec", [], [], [],
                                            link_slot_interface="codec",
                                            link_slot_follows=mod.slot_follows["codec"])
            self.assertIn('link_slot_follows = "mode"', text)

    def test_leave_dq_selection_to_the_final_link_graph(self):
        # A GN-derived dep can bring DQ into a test whose ya closure picks a
        # different MiniKQL variant than the legacy DQ facade's PEERDIR.
        mods = {}
        def module(d, *deps):
            mods[d] = yamake2gn.Module(d)
            mods[d].peerdirs = list(deps)
        module("dq", "dq/llvm16")
        for value in ("llvm16", "no_llvm"):
            module("mkql/" + value)
            module("dq/" + value, "mkql/" + value)
        module("with_llvm", "dq")
        module("without_llvm", "mkql/no_llvm")
        module("only_mkql", "mkql/no_llvm")
        slots = {(slot, value): {d + "/" + value}
                 for slot, d in (("minikql_codegen", "mkql"), ("dq_codegen", "dq"))
                 for value in ("llvm16", "no_llvm")}
        report = yamake2gn.Report()
        selected = yamake2gn.link_selects(
            mods, types.SimpleNamespace(alias=lambda d: d, absorbed={}), slots,
            {"minikql_codegen": {"mkql"}, "dq_codegen": {"dq"}}, {}, {},
            ["with_llvm", "without_llvm", "only_mkql"], {}, report,
            {"dq": {"without_llvm"}}, followers={"dq_codegen"})
        self.assertEqual(selected, {
            "with_llvm": ["minikql_codegen=llvm16"],
            "without_llvm": ["minikql_codegen=no_llvm"],
            "only_mkql": ["minikql_codegen=no_llvm"],
        })
        self.assertFalse(report.link_select_missing or report.link_select_conflicts)


class BinaryDepsTest(unittest.TestCase):
    def test_program_headers_and_unittest_for_are_not_link_deps(self):
        with tempfile.TemporaryDirectory() as root:
            files = {
                "build/gn/testing.gni": 'template("unittest_executable") { ya_test(target_name) { main = "//framework" } }',
                "tool/ya.make": "PROGRAM(tool_bin)\nSRCS(main.cpp)\nEND()",
                "tool/main.cpp": "",
                "tool/api.h": "#pragma once",
                "tool/suite.cpp": '#include "api.h"',
                "tool/ut/ya.make": "UNITTEST_FOR(tool)\nSRCS(suite.cpp)\nDEPENDS(tool)\nEND()",
            }
            for path, body in files.items():
                filename = os.path.join(root, path)
                os.makedirs(os.path.dirname(filename), exist_ok=True)
                with open(filename, "w") as f:
                    f.write(body + "\n")

            def generate():
                argv = ["yamake2gn", "--root", root, "--as-target", "--dry-run", os.path.join(root, "tool/ut")]
                with patch.object(sys, "argv", argv), patch("sys.stdout", new_callable=io.StringIO) as out, \
                        patch("sys.stderr", new_callable=io.StringIO) as err:
                    yamake2gn.main()
                body = next(b for tmpl, _, b, _ in yamake2gn.target_blocks(out.getvalue())
                            if tmpl == "unittest_executable")
                return body, err.getvalue()

            body, report = generate()
            self.assertNotIn("//tool:tool_bin", yamake2gn._list_uncommented(body, "deps"))
            self.assertIn("//tool:tool_bin", yamake2gn._list_uncommented(body, "data_deps"))
            self.assertIn("//tool/suite.cpp", yamake2gn._list_uncommented(body, "sources"))
            self.assertIn("//tool", yamake2gn._list_uncommented(body, "include_dirs"))
            self.assertNotIn("ERROR: module deps/public_deps on executable targets", report)
            for directive in ("PEERDIR(tool)", "# gn: peerdir tool"):
                with open(os.path.join(root, "tool/ut/ya.make"), "w") as f:
                    f.write(files["tool/ut/ya.make"].replace("END()", directive + "\nEND()\n"))
                _, report = generate()
                self.assertIn("//tool/ut:ut deps -> //tool:tool_bin", report)

    def test_check_link_edges_against_exact_rendered_and_existing_targets(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "tools"))
            with open(os.path.join(root, "tools/BUILD.gn"), "w") as f:
                f.write('library("lib") {}\nlinked_executable("tools") {}\npython_binary("helper") {}\n')
            rendered = {"suite": '''unittest_executable("suite") {
  deps = [
    "//tools:lib",
    ":local",
    # "//tools:helper",
  ]
  public_deps = [ "//tools" ]
  data_deps = [ "//tools:helper" ]
}
executable("local") {}
'''}
            report = yamake2gn.Report()
            report.binary_deps = yamake2gn.deps_on_binaries(root, rendered)
            self.assertEqual(report.binary_deps, [
                ("//suite:suite", "deps", "//suite:local"),
                ("//suite:suite", "public_deps", "//tools:tools"),
            ])
            out = io.StringIO()
            report._dump(out, problems_only=True)
            self.assertIn("ERROR: module deps/public_deps on executable targets:", out.getvalue())


class PythonModulesTest(unittest.TestCase):
    def test_test_depends_builds_named_python_program(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "build/gn"))
            with open(os.path.join(root, "build/gn/testing.gni"), "w") as f:
                f.write('template("unittest_executable") { ya_test(target_name) { main = "//test/main" } }\n')
            for d, body in (
                ("suite", "UNITTEST()\nSRCS(test.cpp)\nDEPENDS(tool/bin recipe)\nEND()"),
                ("tool/bin", "PY3_PROGRAM(helper)\nPY_SRCS(MAIN cli.py)\nEND()"),
                ("recipe", "PY3_PROGRAM()\nPY_SRCS(MAIN cli.py)\nPEERDIR(missing)\nEND()"),
            ):
                os.makedirs(os.path.join(root, d))
                with open(os.path.join(root, d, "ya.make"), "w") as f:
                    f.write(body + "\n")
                open(os.path.join(root, d, "test.cpp" if d == "suite" else "cli.py"), "w").close()

            def generate(*args):
                argv = ["yamake2gn", "--root", root, "--dry-run", *args, os.path.join(root, "suite")]
                with patch.object(sys, "argv", argv), patch("sys.stdout", new_callable=io.StringIO) as out, \
                        patch("sys.stderr", new_callable=io.StringIO) as err:
                    yamake2gn.main()
                    return out.getvalue(), err.getvalue()

            gn, report = generate("--as-target")
            self.assertIn('python_binary("helper")', gn)
            self.assertNotIn('python_binary("recipe")', gn)
            self.assertRegex(gn, r'data_deps = \[\s*"//tool/bin:helper"')
            self.assertRegex(gn, r'test_depends_unbuilt = \[\s*"//recipe"\s*,?\s*\]')
            self.assertRegex(report, r'(?m)^  suite\s+recipe$')

            # Regenerating only the consumer retains the same edge to the
            # already-generated sibling, without rewriting that sibling.
            with open(os.path.join(root, "tool/bin/BUILD.gn"), "w") as f:
                f.write('python_binary("helper") {\n}\n')
            gn, _ = generate()
            self.assertRegex(gn, r'data_deps = \[\s*"//tool/bin:helper"')
            self.assertNotIn("tool/bin/BUILD.gn", gn)

    def test_py_srcs_main(self):
        with tempfile.TemporaryDirectory() as root:
            pkg = os.path.join(root, "pkg")
            os.makedirs(os.path.join(pkg, "sub"))
            for name in ("sub/cli.py", "helper.py", "__main__.py"):
                open(os.path.join(pkg, name), "w").close()
            path = os.path.join(pkg, "ya.make")

            def spec(body):
                with open(path, "w") as f:
                    f.write("PY3_PROGRAM()\n" + body + "\nEND()\n")
                return yamake2gn.python_spec(yamake2gn.parse_yamake(path, "pkg", root))

            for prefix, module in (("", "pkg"), ("TOP_LEVEL", ""), ("NAMESPACE a.b", "a.b")):
                target, why = spec(f"PY_SRCS({prefix} helper.py MAIN sub/cli.py)")
                self.assertIsNone(why)
                self.assertEqual(target.sources, ["helper.py", "sub/cli.py"])
                self.assertEqual(target.py_entry, (module + "." if module else "") + "sub.cli:main")
            for body in ("PY_SRCS(MAIN)", "PY_SRCS(MAIN helper.py MAIN sub/cli.py)",
                         "PY_SRCS(MAIN helper.py)\nPY_MAIN(pkg.sub.cli)",
                         "PY_SRCS(__main__.py)\nPY_SRCS(MAIN sub/cli.py)"):
                target, why = spec(body)
                self.assertIsNone(target)
                self.assertRegex(why, "requires a .py file|conflicting Python entry points")

    def test_module_namespace_and_source_overrides(self):
        with tempfile.TemporaryDirectory() as root:
            pkg = os.path.join(root, "pkg")
            os.mkdir(pkg)
            open(os.path.join(pkg, "api.py"), "w").close()
            path = os.path.join(pkg, "ya.make")
            for namespace, sources, expected in (
                ("sdk.behavior", "api.py", "sdk.behavior"),
                (".", "api.py", ""),
                ("sdk.behavior", "TOP_LEVEL api.py", ""),
                ("sdk.behavior", "NAMESPACE other.pkg api.py", "other.pkg"),
            ):
                with self.subTest(namespace=namespace, sources=sources):
                    with open(path, "w") as f:
                        f.write(f"PY23_LIBRARY()\nPY_NAMESPACE({namespace})\nPY_SRCS({sources})\nEND()\n")
                    mod = yamake2gn.parse_yamake(path, "pkg", root)
                    spec, reason = yamake2gn.python_spec(mod)
                    self.assertIsNone(reason)
                    self.assertEqual(spec.py_namespace, expected)

    def test_python_proto_peer_uses_remapped_owner(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "ya.make")
            with open(path, "w") as f:
                f.write("PY3_LIBRARY()\nPEERDIR(pkg/types pkg/common)\nEND()\n")
            mod = yamake2gn.parse_yamake(path, "pkg/lib", root)
            spec, why = yamake2gn.python_spec(mod)
            self.assertIsNone(why)
            spec.py_proto_peers.add("//pkg/types")
            for remap, expected in (({}, "//pkg/types:types_py"),
                                    ({"//pkg/types": "//pkg:wire"}, "//pkg:wire_py")):
                text = yamake2gn.render_python_spec(spec, remap)
                self.assertIn('"' + expected + '"', text)
                self.assertIn('"//pkg/common"', text)

    def test_python3_variant(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "ya.make")
            for declaration, expected in (("PY23_LIBRARY(named)", "PY3_LIBRARY"),
                                          ("PY3_LIBRARY()", "PY3_LIBRARY"),
                                          ("PY23_NATIVE_LIBRARY()", "LIBRARY"),
                                          ("PY23_TEST()", None)):
                with self.subTest(declaration=declaration):
                    with open(path, "w") as f:
                        f.write(declaration + "\nIF (NOT PYTHON3)\nPEERDIR(enum34)\n"
                                "ELSE()\nPEERDIR(py3)\nENDIF()\nEND()\n")
                    mod = yamake2gn.parse_yamake(path, "pkg", root)
                    self.assertEqual(mod.kind, expected)
                    self.assertEqual(mod.peerdirs, ["py3"])
                    if mod.kind == "PY3_LIBRARY":
                        spec, why = yamake2gn.python_spec(mod)
                        self.assertIsNone(why)
                        self.assertEqual(spec.name, "pkg")
                    elif expected == "LIBRARY":
                        self.assertTrue(mod.py3_native)
                    else:
                        self.assertTrue(yamake2gn.is_test(mod))

    def test_program_uses_library_and_callable_entry(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "ya.make")
            with open(path, "w") as f:
                f.write("PY3_PROGRAM(tool)\nPEERDIR(pkg/lib pkg/native)\nPY_MAIN(pkg.lib.go)\nEND()\n")
            mod = yamake2gn.parse_yamake(path, "pkg/bin", root)
            spec, reason = yamake2gn.python_spec(mod)
            self.assertIsNone(reason)
            spec.py_native_peers.add("//pkg/native")
            text = yamake2gn.render_python_spec(spec, {})
            self.assertEqual(yamake2gn._list_uncommented(text, "imports"), {"//pkg/lib"})
            self.assertEqual(yamake2gn._list_uncommented(text, "deps"), {"//pkg/native"})
            self.assertIn('imports = [ ":tool__modules" ]', text)
            self.assertIn('entry_point = "pkg.lib.go:main"', text)

    def test_dont_drop_resources(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "ya.make")
            with open(path, "w") as f:
                f.write("PY3_LIBRARY()\nPY_REGISTER(pkg.native)\nEND()\n")
            mod = yamake2gn.parse_yamake(path, "pkg", root)
            self.assertEqual(yamake2gn.python_spec(mod), (None, "PY_REGISTER"))

    def test_python_resource_files_preserve_key(self):
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, "pkg"))
            path = os.path.join(root, "pkg", "ya.make")
            open(os.path.join(root, "pkg", "payload"), "w").close()
            with open(path, "w") as f:
                f.write("PY23_LIBRARY()\nRESOURCE_FILES(PREFIX app/ payload)\nEND()\n")
            mod = yamake2gn.parse_yamake(path, "pkg", root)
            spec, reason = yamake2gn.python_spec(mod)
            self.assertIsNone(reason)
            text = yamake2gn.render_python_spec(spec, {})
            self.assertIn('resource_files = [', text)
            self.assertIn('prefix = "app/"', text)
            self.assertIn('"payload",', text)


class ExprNodesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.module = os.path.join(tmp.name, "provider")
        os.mkdir(self.module)
        gen = os.path.join(tmp.name, yamake2gn.EXPR_NODES_DIR)
        os.makedirs(gen)
        for path in (os.path.join(gen, "yql_expr_nodes_gen.jnj"),
                     os.path.join(self.module, "custom.json")):
            with open(path, "w"):
                pass

    def call(self, macro, ns=""):
        return """%s(yql/essentials/core/expr_nodes_gen/gen
            yql_expr_nodes_gen.jnj custom.json custom.gen.h custom.decl.inl.h custom.defs.inl.h %s
            IN yql_expr_nodes_gen.jnj IN custom.json
            OUT custom.gen.h OUT custom.decl.inl.h OUT custom.defs.inl.h OUTPUT_INCLUDES
            ${ARCADIA_ROOT}/yql/essentials/core/expr_nodes_gen/yql_expr_nodes_gen.h
            ${ARCADIA_ROOT}/util/generic/hash_set.h)""" % (macro, ns)

    def parse(self, body):
        path = os.path.join(self.module, "ya.make")
        with open(path, "w") as f:
            f.write("YQL_LIBRARY()\nSRCDIR(yql/essentials/core/expr_nodes_gen)\n"
                    + body + "\nEND()\n")
        return yamake2gn.parse_yamake(path, "provider", self.root)

    def test_render_header_generator_and_required_edge(self):
        for macro, ns in (("RUN_PROGRAM", ""), ("RUN_PY3_PROGRAM", "NDq")):
            with self.subTest(macro=macro):
                mod = self.parse("IF(EXPORT_CMAKE)\nRUN_PYTHON3(other.py)\nELSE()\n"
                                 + self.call(macro, ns) + "\nENDIF()")
                self.assertTrue(yamake2gn.is_trivial(mod))
                self.assertIn("provider/custom.defs.inl.h", mod.generated)
                spec = yamake2gn.TargetSpec(mod)
                spec.sources = ["provider/provider.cpp"]
                spec.header_owners["provider/api.h"] = set()
                spec.header_internal["provider/api.h"].add("provider/detail.h")
                spec.header_internal["provider/detail.h"].add("provider/custom.gen.h")
                yamake2gn.finalize_publicity([spec], set())
                private = yamake2gn.render_file(self.root, mod.dir, [spec], {})
                self.assertRegex(private, r'\n\s*deps = \[\s*":gen"')
                yamake2gn.finalize_publicity([spec], {"provider/api.h"})
                gn = yamake2gn.render_file(self.root, mod.dir, [spec], {})
                self.assertIn('import("//yql/essentials/core/expr_nodes_gen/gen.gni")', gn)
                self.assertIn('generate_expr_nodes("gen") {\n  sources = [ "custom.json" ]', gn)
                self.assertEqual('node_namespace = "NDq"' in gn, bool(ns))
                self.assertIn('library("provider")', gn)
                self.assertRegex(gn, r'public_deps = \[\s*":gen"')

    def test_near_matches_stay_unsupported(self):
        call = self.call("RUN_PROGRAM")
        for body in (call.replace("OUT custom.gen.h", "OUT other.h"), call + "\n" + call,
                     call + "\nRUN_PROGRAM(other/tool)", call.replace("custom.json", "../custom.json"),
                     call.replace("IN custom.json", "IN custom.json extra.json")):
            with self.subTest(body=body):
                self.assertFalse(yamake2gn.is_trivial(self.parse(body)))


class GlobalPchPruneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.mods = {"src": types.SimpleNamespace(kind="LIBRARY")}
        self.generated = {"src/output.h": "src"}
        self.external = yamake2gn.ExternalTargets(self.root)
        self.pch = "build/gn/pch/global/group_1/pch.cc"

    def put(self, path, text):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)

    def plan(self):
        return yamake2gn.prune_global_pch(self.root, self.mods, self.generated, self.external)

    def test_deleted_and_moved_headers_are_removed_without_replacement(self):
        self.put("src/current.h", "")
        self.put("src/new/moved.h", "")
        original = '#pragma once\n#include "src/old.h"\n#include "src/moved.h"\n#include "src/current.h"\n'
        self.put(self.pch, original)
        changes, removed = self.plan()
        self.assertEqual(changes[self.pch], '#pragma once\n#include "src/current.h"\n')
        self.assertEqual(removed, [(self.pch, "src/old.h"), (self.pch, "src/moved.h")])
        # Planning (also used by dry-run) never mutates the source.
        self.assertEqual(read(os.path.join(self.root, self.pch)), original)
        for path, text in changes.items():
            yamake2gn.write_if_changed(os.path.join(self.root, path), text)
        self.assertEqual(self.plan(), ({}, []))

    def test_generated_and_unmodelled_headers_survive_without_build_dir(self):
        self.put("src/custom/BUILD.gn", '# yamake2gn: keep\n')
        headers = ["src/output.h", "src/message.pb.h", "src/nodes.gen.h",
                   "src/generated/plain.h", "src/custom/plain.h", "unknown/plain.h",
                   "contrib/lib/plain.h", "../relative.h", "/absolute.h", "pch.h"]
        text = "".join('#include "%s"\n' % h for h in headers) + "#include <vector>\n"
        self.put(self.pch, text)
        self.assertEqual(self.plan(), ({}, []))

    def test_conditional_or_commented_lists_are_not_rewritten(self):
        for text in ('#if 0\n#include "src/old.h"\n#endif\n',
                     '/*\n#include "src/old.h"\n*/\n'):
            self.put(self.pch, text)
            self.assertEqual(self.plan(), ({}, []))


class StalePchTest(unittest.TestCase):
    def test_enum_object_assignments_in_a_split_module(self):
        with tempfile.TemporaryDirectory() as root:
            group = os.path.join(root, yamake2gn.PCH_GLOBAL_DIR, "group_0")
            os.makedirs(group)
            open(os.path.join(group, "pch.cc"), "w").close()
            missing = ("plain", "proto", "removed")
            with open(os.path.join(root, yamake2gn.PCH_GROUPS), "w") as f:
                f.write('pch_groups = [ {\n  name = "group_0"\n  targets = [\n')
                for owner in ("events", "tool", "ut", "direct") + missing:
                    f.write('    "//pkg:%s_enum_objs",\n' % owner)
                f.write("  ]\n} ]\n")

            rendered = {"pkg": '''library("events") { serialize_enum_headers = [ "event.h" ] }
linked_executable("tool") { serialize_enum_headers = [ "tool.h" ] }
unittest_executable("ut") { serialize_enum_headers = [ "test.h" ] }
serialize_enums("direct") { headers = [ "manual.h" ] }
library("plain") {
  # serialize_enum_headers = [ "old.h" ]
}
protobuf_library("proto") { serialize_enum_headers = [ "msg.pb.h" ] }
# library("removed") { serialize_enum_headers = [ "old.h" ] }
'''}
            self.assertEqual(yamake2gn.stale_pch(root, rendered),
                             [("global", "//pkg:%s_enum_objs" % owner, "no such target (group group_0)")
                              for owner in missing])


class TreeScanTest(unittest.TestCase):
    """find_yamakes() and find_variant_incs() share one os.walk of the tree."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(yamake2gn._tree_scan_cache.clear)
        self.root = os.path.realpath(self.tmp.name)
        for rel in ("a/ya.make", "a/b/ya.make", "a/b/ya.make.inc", "c/ya.make.inc",
                    "contrib/x/ya.make", "contrib/x/BUILD.gn", "out/gn/ya.make"):
            path = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").close()
        self.build = os.path.join(self.root, "out", "gn")
        self.addCleanup(setattr, yamake2gn, "_build_dir", None)
        yamake2gn._build_dir = os.path.join(self.root, "out", "gn")

    def test_yamakes_skip_contrib_and_the_build_dir(self):
        self.assertEqual(sorted(yamake2gn.find_yamakes(self.root, self.root)),
                         ["a", os.path.join("a", "b")])

    def test_variant_incs_of_the_whole_tree(self):
        self.assertEqual(sorted(yamake2gn.find_variant_incs(self.root, ["."])),
                         [os.path.join("a", "b", "ya.make.inc"), "c/ya.make.inc"])

    def test_one_walk_for_both(self):
        with patch.object(yamake2gn.os, "walk", wraps=os.walk) as walk:
            list(yamake2gn.find_yamakes(self.root, self.root))
            list(yamake2gn.find_variant_incs(self.root, ["."]))
        self.assertEqual(walk.call_count, 1)

    def test_a_subtree_still_walks_itself(self):
        self.assertEqual(sorted(yamake2gn.find_yamakes(self.root, os.path.join(self.root, "a"))),
                         ["a", os.path.join("a", "b")])


class IntoModuleTest(unittest.TestCase):
    """`# gn: into <dir>[:<part>]` of the whole target: every source of the
    module goes there, so a source added later needs no comment of its own."""

    def parse(self, srcs, directive):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.realpath(tmp)
            directory = os.path.join(root, "a")
            os.makedirs(directory)
            path = os.path.join(directory, "ya.make")
            with open(path, "w") as f:
                f.write("%s\nLIBRARY()\n\nSRCS(\n%s)\n\nEND()\n" % (directive, srcs))
            return yamake2gn.parse_yamake(path, "a", root)

    def test_every_source_goes_to_the_named_target(self):
        self.assertEqual(self.parse("    x.cpp\n    y.h\n", "# gn: into b").src_into,
                         {"x.cpp": ("b", None), "y.h": ("b", None)})

    def test_a_part_of_the_target(self):
        self.assertEqual(self.parse("    x.cpp\n", "# gn: into b:p").src_into,
                         {"x.cpp": ("b", "p")})

    def test_a_source_saying_its_own_target_wins(self):
        self.assertEqual(self.parse("    x.cpp\n    y.cpp  # gn: into c\n",
                                    "# gn: into b").src_into,
                         {"x.cpp": ("b", None), "y.cpp": ("c", None)})


class PeerdirPolicyTest(unittest.TestCase):
    def test_incoming_policy_does_not_block_conversion_or_add_dependencies(self):
        with tempfile.TemporaryDirectory() as root:
            directory = os.path.join(root, "a")
            os.makedirs(directory)
            path = os.path.join(directory, "ya.make")
            for kind, source in (("LIBRARY", "a.cpp"), ("PROTO_LIBRARY", "a.proto")):
                with self.subTest(kind=kind):
                    with open(path, "w") as f:
                        f.write(
                            f"{kind}()\n"
                            f"SRCS({source})\n"
                            "PEERDIR(existing/dep)\n"
                            "PEERDIR_FROM_POLICY(ALLOW allowed/consumer)\n"
                            "PEERDIR_FROM_POLICY(DENY .*)\n"
                            "END()\n"
                        )
                    mod = yamake2gn.parse_yamake(path, "a", root)
                    self.assertTrue(yamake2gn.is_trivial(mod), yamake2gn.nontrivial_macros(mod))
                    self.assertEqual(mod.peerdirs, ["existing/dep"])


class WriteBuildgnsTest(unittest.TestCase):
    """write_buildgns() formats and writes only what it did not write before."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.cache = os.path.join(self.root, "out", "gn", "yamake2gn_render.json")
        self.formatted = []
        patches = [
            patch.object(yamake2gn, "gn_version", return_value="test"),
            patch.object(yamake2gn, "format_buildgns", side_effect=self.format),
            patch.object(yamake2gn, "normalize_dep_lists", side_effect=lambda t: t),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.a = os.path.join(self.root, "a", "BUILD.gn")
        self.b = os.path.join(self.root, "b", "BUILD.gn")
        os.makedirs(os.path.dirname(self.a))
        os.makedirs(os.path.dirname(self.b))

    def format(self, root, texts):
        self.formatted.append(list(texts))
        return [t + "\n# laid out\n" for t in texts]

    def write(self, **texts):
        self.formatted = []
        yamake2gn.write_buildgns(self.root, texts, False, self.cache)

    def test_the_same_render_is_written_and_formatted_once(self):
        self.write(**{self.a: "a"})
        self.assertEqual(read(self.a), "a\n# laid out\n")
        self.write(**{self.a: "a"})
        self.assertEqual(self.formatted, [])
        self.assertEqual(read(self.a), "a\n# laid out\n")

    def test_a_changed_render_is_formatted_again(self):
        self.write(**{self.a: "a", self.b: "b"})
        self.write(**{self.a: "a", self.b: "b2"})
        self.assertEqual(self.formatted, [["b2"]])
        self.assertEqual(read(self.b), "b2\n# laid out\n")

    def test_a_file_edited_by_hand_is_put_back(self):
        self.write(**{self.a: "a"})
        with open(self.a, "w") as f:
            f.write("hand written")
        self.write(**{self.a: "a"})
        self.assertEqual(len(self.formatted), 1)
        self.assertEqual(read(self.a), "a\n# laid out\n")

    def test_a_new_file_is_formatted(self):
        self.write(**{self.a: "a"})
        self.write(**{self.a: "a", self.b: "b"})
        self.assertEqual(self.formatted, [["b"]])

    def test_another_gn_formats_everything_again(self):
        self.write(**{self.a: "a"})
        with patch.object(yamake2gn, "gn_version", return_value="other"):
            self.write(**{self.a: "a"})
        self.assertEqual(self.formatted, [["a"]])

    def test_no_cache_means_always_format(self):
        yamake2gn.write_buildgns(self.root, {self.a: "a"}, False, None)
        yamake2gn.write_buildgns(self.root, {self.a: "a"}, False, None)
        self.assertEqual(len(self.formatted), 2)

    def test_no_temporary_file_is_left(self):
        self.write(**{self.a: "a"})
        leftovers = [f for f in os.listdir(os.path.dirname(self.cache)) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class AutomationMacrosTest(unittest.TestCase):
    def test_no_platform_uses_contrib_library(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "mod"))
            path = os.path.join(root, "mod", "ya.make")
            with open(path, "w") as f:
                f.write("LIBRARY()\nNO_PLATFORM()\nSRCS(a.c)\nEND()\n")
            with open(os.path.join(root, "mod", "a.c"), "w") as f:
                f.write("int x;\n")
            mod = yamake2gn.parse_yamake(path, "mod", root)
            self.assertTrue(yamake2gn.is_trivial(mod))
            self.assertTrue(mod.no_util)

    def test_proto_namespace_allowed_in_library(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "mod"))
            path = os.path.join(root, "mod", "ya.make")
            with open(path, "w") as f:
                f.write("LIBRARY()\nPROTO_NAMESPACE(yt)\nSRCS(a.cpp)\nEND()\n")
            mod = yamake2gn.parse_yamake(path, "mod", root)
            self.assertTrue(yamake2gn.is_trivial(mod))
            self.assertEqual(mod.proto_namespace, "yt")

    def test_slot_flags_from_falls_back_to_srcdir(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "iface", "sub"))
            with open(os.path.join(root, "iface", "interface.cpp"), "w") as f:
                f.write("int f() { return 0; }\n")
            with open(os.path.join(root, "iface", "type_desc.h"), "w") as f:
                f.write("#pragma once\n")
            path = os.path.join(root, "iface", "sub", "ya.make")
            with open(path, "w") as f:
                f.write("LIBRARY()\nSRCDIR(iface)\nSRCS(\n  type_desc.h  # gn: slot pg\n)\nEND()\n")
            mod = yamake2gn.parse_yamake(path, "iface/sub", root)
            mods = {"iface/sub": mod}
            resolver = yamake2gn.Resolver(root, mods)
            graph = yamake2gn.IncludeGraph(resolver, mods)
            external = yamake2gn.ExternalTargets(root)
            spec = yamake2gn.gen_spec(mod, resolver, graph, yamake2gn.Report(), external)
            self.assertEqual(spec.slot_flags_from, "iface/interface.cpp")

    def test_nontrivial_child_folded_into_external_parent_not_skipped(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "pkg", "sub"))
            with open(os.path.join(root, "pkg", "BUILD.gn"), "w") as f:
                f.write('# yamake2gn: keep\ngroup("sub") {}\n')
            with open(os.path.join(root, "pkg", "sub", "ya.make"), "w") as f:
                f.write("LIBRARY()\nNO_RUNTIME()\nEND()\n")
            argv = ["yamake2gn", "--root", root, "--dry-run", os.path.join(root, "pkg", "sub")]
            with patch.object(sys, "argv", argv), patch("sys.stdout", new_callable=io.StringIO), \
                    patch("sys.stderr", new_callable=io.StringIO) as err:
                yamake2gn.main()
            self.assertNotIn("skipped (non-trivial):", err.getvalue())
            self.assertIn("//pkg/sub -> //pkg:sub", err.getvalue())


if __name__ == "__main__":
    unittest.main()
