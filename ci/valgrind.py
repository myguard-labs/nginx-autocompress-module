"""The request tests again with nginx under Valgrind: no errors, no lost memory.

Needs NGINX_BIN and MODULE_SO, like the tests themselves.
"""

import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

CI = Path(__file__).resolve().parent
# What to run under Valgrind. FlatMemory measures the process, so it stays out.
CHECKED = [
    ["test_header.py"],
    ["test_body.py"],
    ["test_cache.py"],
    ["test_memory.py", "Lifecycle"],
]
# Valgrind manages the address space itself, so the limit that makes the
# compressor allocation fail has no effect.
NATIVE_ONLY = {"test_failed_creation_ends_only_that_request"}


def run_test(path, *args):
    """One test file, in a harness that allows for Valgrind's slow start."""
    import harness

    worker = harness.Nginx.worker

    def patient(nginx):
        # The port answers before the worker is forked, which only shows here.
        harness.wait_for(
            lambda: worker(nginx) or nginx.process.poll() is not None, "the worker", 60
        )
        return worker(nginx)

    harness.Nginx.worker = patient

    # The tests' pauses are meant for a native nginx.
    sleep = time.sleep

    def slow_sleep(seconds):
        sleep(10 * seconds)

    time.sleep = slow_sleep

    names = unittest.TestLoader.getTestCaseNames
    unittest.TestLoader.getTestCaseNames = lambda loader, case: [
        name for name in names(loader, case) if name not in NATIVE_ONLY
    ]
    sys.argv = [path, *args]
    runpy.run_path(path, run_name="__main__")


def main():
    nginx = shutil.which(os.environ["NGINX_BIN"])
    work = Path(tempfile.mkdtemp(prefix="zlibng-valgrind-"))
    failed = []
    for number, test in enumerate(CHECKED):
        logs = work / str(number)
        logs.mkdir()
        options = [
            "--leak-check=full",
            # The module is unloaded before the leak report names it.
            "--keep-debuginfo=yes",
            "--num-callers=40",
            f"--log-file={logs}/%p.log",
        ]
        suppressions = CI / "valgrind.supp"
        if suppressions.exists():
            options.append(f"--suppressions={suppressions}")
        wrapper = logs / "nginx"
        wrapper.write_text(f'#!/bin/sh\nexec {shlex.join(["valgrind", *options, nginx])} "$@"\n')
        wrapper.chmod(0o700)
        print(f"== {' '.join(test)}", flush=True)
        status = subprocess.run(
            [sys.executable, __file__, "--run", str(CI / test[0]), *test[1:]],
            env={**os.environ, "NGINX_BIN": str(wrapper)},
            check=False,
        ).returncode
        reports = sorted(logs.glob("*.log"))
        bad = [
            report
            for report in reports
            # No summary: the process was killed before it could report.
            if not re.search(r"ERROR SUMMARY: 0 errors", report.read_text(errors="replace"))
        ]
        print(f"== {len(reports)} Valgrind reports, {len(bad)} with errors", flush=True)
        for report in bad[:3]:
            print(f"-- {report}\n{report.read_text(errors='replace')[:6000]}")
        if status or bad or not reports:
            failed.append(" ".join(test))
    if failed:
        sys.exit(f"failed under Valgrind: {', '.join(failed)}; reports kept in {work}")
    shutil.rmtree(work)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--run"]:
        run_test(*sys.argv[2:])
    else:
        main()
