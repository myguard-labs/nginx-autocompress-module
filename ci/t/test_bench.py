"""The command line of ci/t/bench.py, without a server: nothing here starts nginx."""

import contextlib
import io
import os
import sys
import unittest
from unittest import mock

# harness.py reads these at import; no test here runs either file.
os.environ.setdefault("NGINX_BIN", "unused-nginx")
os.environ.setdefault("MODULE_SO", "unused-module.so")

import bench


class Stop(Exception):
    """Ends a run at the point where it would begin to measure."""


class Cpus(unittest.TestCase):
    def run_bench(self, *arguments):
        """Runs main() up to the measurement. Returns its error output and how it ended."""
        self.start = mock.patch.object(bench, "start_nginx").start()
        self.pin = mock.patch.object(bench.os, "sched_setaffinity").start()
        self.pick = mock.patch.object(bench, "pick_cpus").start()
        mock.patch.object(bench, "print_conditions", side_effect=Stop).start()
        self.addCleanup(mock.patch.stopall)
        errors = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["bench.py", *arguments]),
            contextlib.redirect_stderr(errors),
        ):
            try:
                bench.main()
            except (SystemExit, Stop) as end:
                return errors.getvalue(), end
        raise AssertionError("main() returned without a measurement")

    def refused(self, value):
        errors, end = self.run_bench("--cpus", value)
        self.assertIsInstance(end, SystemExit)
        self.assertEqual(end.code, 2)
        self.assertIn("argument --cpus: must be two CPU IDs", errors)
        self.assertEqual(self.start.call_count, 0)
        self.assertEqual(self.pin.call_count, 0)

    def test_missing_id(self):
        self.refused("2")

    def test_extra_id(self):
        self.refused("2,3,4")

    def test_not_a_number(self):
        self.refused("x,3")

    def test_negative_id(self):
        self.refused("2,-3")

    def test_empty(self):
        self.refused("")

    def test_valid_pair(self):
        errors, end = self.run_bench("--cpus", "2,3")
        self.assertIsInstance(end, Stop, errors)
        self.assertEqual(self.start.call_count, 3)
        self.assertEqual(self.pick.call_count, 0)
        worker = self.start.return_value.worker.return_value
        self.assertEqual(
            self.pin.call_args_list, [mock.call(worker, {2})] * 3 + [mock.call(0, {3})]
        )

    def test_sizes_only(self):
        errors, end = self.run_bench("--rounds", "0")
        self.assertIsInstance(end, Stop, errors)
        self.assertEqual(self.start.call_count, 3)
        self.assertEqual(self.pick.call_count, 0)
        self.assertEqual(self.pin.call_count, 0)


if __name__ == "__main__":
    unittest.main()
