"""The profile stays available to tests but is not passed to nginx."""

import os
import subprocess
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


if __name__ == "__main__":
    unittest.main()
