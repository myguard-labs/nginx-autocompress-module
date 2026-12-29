"""What a test and nginx get from memcheck.py: their environment, and more time."""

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


if __name__ == "__main__":
    unittest.main()
