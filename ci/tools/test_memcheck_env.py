"""What a test and nginx get from memcheck.py: their environment, and more time.
And that its tables of test classes are complete, without a server."""

import ast
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import memcheck


class ServerEnvironment(unittest.TestCase):
    def test_asan_server_does_not_inherit_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            server = root / "server"
            server.write_text('#!/bin/sh\n# __asan_init\ntest "${NGINX+x}" != x\n')
            server.chmod(0o700)
            module = root / "module"
            module.write_bytes(b"__asan_init")
            with patch.dict(os.environ, {"NGINX": "oldest", "MODULE_SO": str(module)}):
                start, options = memcheck.asan(str(server), root)
                self.assertEqual(os.environ["NGINX"], "oldest")
                result = subprocess.run([start], env={"NGINX": "oldest", **options}, check=False)
                self.assertEqual(result.returncode, 0, "server inherited NGINX")
                self.assertIn("detect_stack_use_after_return=1", options["ASAN_OPTIONS"])
                self.assertIn("suppressions=", options["LSAN_OPTIONS"])

    def test_valgrind_keeps_options_and_arguments_without_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            valgrind = root / "valgrind"
            valgrind.write_text(
                "#!/bin/sh\n"
                'test "${NGINX+x}" != x || exit 1\n'
                'test "$1" = --leak-check=full || exit 2\n'
                "shift 5\n"
                'exec "$@"\n'
            )
            valgrind.chmod(0o700)
            server = root / "server"
            server.write_text('#!/bin/sh\ntest "$1" = "argument with spaces"\n')
            server.chmod(0o700)
            with patch.dict(os.environ, {"NGINX": "stable", "PATH": str(root)}):
                start, options = memcheck.valgrind(str(server), root)
                result = subprocess.run(
                    [start, "argument with spaces"],
                    env={"NGINX": "stable", "PATH": str(root), **options},
                    check=False,
                )
                self.assertEqual(result.returncode, 0)
                self.assertEqual(os.environ["NGINX"], "stable")


class SlowerRun(unittest.TestCase):
    # The condition is true after 0.4 seconds, twice the limit.
    TEST = """
import time
import unittest

from harness import wait_for


class Late(unittest.TestCase):
    def test_late(self):
        end = time.monotonic() + 0.4
        wait_for(lambda: time.monotonic() > end, "a slow server", seconds=0.2)


unittest.main()
"""

    def run_with(self, slowdown):
        with tempfile.TemporaryDirectory() as directory:
            test = Path(directory) / "test_late.py"
            test.write_text(self.TEST)
            return subprocess.run(
                [sys.executable, memcheck.__file__, "--run", slowdown, test],
                env={**os.environ, "NGINX_BIN": "unused", "MODULE_SO": "unused"},
                capture_output=True,
                text=True,
                check=False,
            )

    def test_waits_as_many_times_longer_as_the_tool_is_slower(self):
        result = self.run_with("10")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_wait_still_has_an_end(self):
        result = self.run_with("1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("timed out waiting for a slow server", result.stderr)


def read_classes(name, seen=None):
    """The classes that test_<name>.py has, read without running it: whether each is a
    test case, and the names of its tests. Those imported from another test file count,
    since memcheck.py lists them too."""
    seen = {} if seen is None else seen
    if name in seen:
        return seen[name]
    found = seen[name] = {}
    tree = ast.parse((memcheck.TESTS / f"test_{name}.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("test_"):
            other = read_classes(node.module.removeprefix("test_"), seen)
            found.update(
                (alias.asname or alias.name, other[alias.name])
                for alias in node.names
                if alias.name in other
            )
        elif isinstance(node, ast.ClassDef):
            case, tests = False, set()
            for base in node.bases:
                text = ast.unparse(base)
                base_case, base_tests = found.get(text, (text == "unittest.TestCase", set()))
                case, tests = case or base_case, tests | base_tests
            tests |= {
                item.name
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and item.name.startswith("test")
            }
            found[node.name] = case, tests
    # setattr(Class, f"test_...", ...) adds tests after the class.
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and ast.unparse(node.func) == "setattr"
            and ast.unparse(node.args[0]) in found
        ):
            found[ast.unparse(node.args[0])][1].add("test (added by setattr)")
    return found


def table_problems():
    """What is wrong with the tables of memcheck.py."""
    problems, methods = [], set()
    for table in ("CODED", "UNCHECKED"):
        for name in sorted(getattr(memcheck, table).keys() - memcheck.CHECKED.keys()):
            problems.append(f"{table}: {name} is not in CHECKED")
    for name, groups in memcheck.CHECKED.items():
        if not (memcheck.TESTS / f"test_{name}.py").is_file():
            problems.append(f"CHECKED: there is no test_{name}.py")
            continue
        classes = read_classes(name)
        present = {key for key, (case, tests) in classes.items() if case and tests}
        methods.update(*(classes[key][1] for key in present))
        unchecked = memcheck.UNCHECKED.get(name, set())
        grouped = [case for group in groups for case in group]
        coded = [case for group in memcheck.CODED.get(name, []) for case in group]
        for case in sorted({*grouped, *coded, *unchecked} - present):
            problems.append(f"test_{name}.py: has no test class {case}")
        if groups == [[]]:
            # The whole file runs, so nothing of it can be left out.
            problems += [f"test_{name}.py: runs whole, {c} too" for c in sorted(unchecked)]
            continue
        for case in sorted(present - set(grouped) - unchecked):
            problems.append(f"test_{name}.py: {case} is in no group and not in UNCHECKED")
        for case in sorted(set(grouped)):
            if grouped.count(case) > 1 or case in unchecked:
                problems.append(f"test_{name}.py: {case} is in the tables twice")
    for test in sorted(memcheck.NATIVE_ONLY - methods):
        problems.append(f"NATIVE_ONLY: no checked file has {test}")
    return problems


class Tables(unittest.TestCase):
    def test_every_test_class_is_named(self):
        self.assertEqual(table_problems(), [])

    def test_a_wrong_table_is_seen(self):
        static = memcheck.CHECKED["static"][0]
        for table, value, expected in (
            ("CHECKED", {"memory": [["FlatMemory"]]}, "Lifecycle is in no group"),
            ("CHECKED", {"static": [static[1:]]}, f"{static[0]} is in no group"),
            ("CHECKED", {"nothing": [[]]}, "there is no test_nothing.py"),
            ("CODED", {"body": [["Gone"]]}, "has no test class Gone"),
            ("UNCHECKED", {"memory": {"Server"}}, "has no test class Server"),
            ("NATIVE_ONLY", {"test_gone"}, "no checked file has test_gone"),
        ):
            with self.subTest(expected), patch.object(memcheck, table, value):
                self.assertIn(expected, "\n".join(table_problems()))


if __name__ == "__main__":
    unittest.main()
