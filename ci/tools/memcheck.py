"""The request tests again, checking all memory: no errors, no lost memory.

    ci/tools/memcheck.py valgrind|asan [<test>...]

Needs NGINX_BIN and MODULE_SO, like the tests themselves. NGINX_BIN must be the
nginx that ci/tools/build-nginx.sh makes for this tool: in the plain one an output
buffer under about 4 KB is part of a larger block, and an overflow goes unseen.
For asan the module must be built with AddressSanitizer too.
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

TOOLS = Path(__file__).resolve().parent
TESTS = TOOLS.parent / "t"
# What to run. FlatMemory measures the process, so it stays out.
CHECKED = {
    "header": [],
    "body": [],
    "cache": [],
    "coexist": [],
    "memory": ["Lifecycle"],
}
# Both tools manage the address space themselves, so the limit that makes the
# compressor allocation fail does not work.
NATIVE_ONLY = {"test_failed_creation_ends_only_that_request"}


def run_test(slowdown, path, *args):
    """One test file, with pauses that many times longer."""
    sleep = time.sleep

    def slow_sleep(seconds):
        sleep(int(slowdown) * seconds)

    time.sleep = slow_sleep

    names = unittest.TestLoader.getTestCaseNames
    unittest.TestLoader.getTestCaseNames = lambda loader, case: [
        name for name in names(loader, case) if name not in NATIVE_ONLY
    ]
    sys.argv = [path, *args]
    sys.path.insert(0, str(TESTS))
    runpy.run_path(path, run_name="__main__")


def valgrind(nginx, logs):
    """Makes nginx run under Valgrind: what to start, and the environment for it."""
    options = [
        "--leak-check=full",
        # The module is unloaded before the leak report names it.
        "--keep-debuginfo=yes",
        "--num-callers=40",
        f"--log-file={logs}/%p.log",
        f"--suppressions={TOOLS / 'valgrind.supp'}",
    ]
    wrapper = logs / "nginx"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.join(["valgrind", *options, nginx])} "$@"\n')
    wrapper.chmod(0o700)
    return wrapper, {}


def asan(nginx, logs):
    """The same for AddressSanitizer, which is in nginx and the module already."""
    for file in (nginx, os.environ["MODULE_SO"]):
        if b"__asan_init" not in Path(file).read_bytes():
            sys.exit(f"{file} is built without AddressSanitizer")
    return nginx, {
        "ASAN_OPTIONS": f"log_path={logs}/log:detect_stack_use_after_return=1",
        "LSAN_OPTIONS": f"suppressions={TOOLS / 'lsan.supp'}:print_suppressions=0",
    }


def failures(tool, logs):
    """The reports with an error, and how many there are in all."""
    if tool == "asan":
        # It writes nothing if there is nothing to say.
        reports = sorted(logs.glob("log.*"))
        return reports, len(reports)
    reports = sorted(logs.glob("*.log"))
    if not reports:
        sys.exit("Valgrind wrote no reports")
    # No summary: the process was killed before it could report.
    clean = re.compile(r"ERROR SUMMARY: 0 errors")
    return [r for r in reports if not clean.search(r.read_text(errors="replace"))], len(reports)


def main(tool, *names):
    nginx = shutil.which(os.environ["NGINX_BIN"])
    work = Path(tempfile.mkdtemp(prefix=f"zlibng-{tool}-"))
    failed = []
    for name in names or CHECKED:
        logs = work / name
        logs.mkdir()
        start, environment = {"valgrind": valgrind, "asan": asan}[tool](nginx, logs)
        slowdown = {"valgrind": "10", "asan": "2"}[tool]
        test = [str(TESTS / f"test_{name}.py"), *CHECKED[name]]
        print(f"== {name}", flush=True)
        status = subprocess.run(
            [sys.executable, __file__, "--run", slowdown, *test],
            env={**os.environ, **environment, "NGINX_BIN": str(start)},
            check=False,
        ).returncode
        bad, count = failures(tool, logs)
        print(f"== {count} {tool} reports, {len(bad)} with errors", flush=True)
        for report in bad[:3]:
            print(f"-- {report}\n{report.read_text(errors='replace')[:6000]}")
        if status or bad:
            failed.append(name)
    if failed:
        sys.exit(f"failed under {tool}: {', '.join(failed)}; reports kept in {work}")
    shutil.rmtree(work)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--run"]:
        run_test(*sys.argv[2:])
    elif sys.argv[1:2] in (["valgrind"], ["asan"]) and CHECKED.keys() >= set(sys.argv[2:]):
        main(*sys.argv[1:])
    else:
        sys.exit(__doc__)
