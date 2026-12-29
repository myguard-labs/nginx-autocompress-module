"""The test stage of ci/run.sh fails when the settings matrix does not run.

It runs the real ci/run.sh in a copy of the tree where every part is a stub, so no server
and no compiler are needed.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Stands in for ci/tools/env.sh.
ENV = """ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CARGO_BUILD_JOBS=2 NGINX_RELEASE=r NGINX_SHA256=s NGINX_OLDEST=o NGINX_OLDEST_SHA256=s
unpack_nginx() { :; }
"""
# Stands in for the matrix: it reports this many scenarios.
MATRIX = """import os
with open(os.environ["MATRIX_RAN"], "w") as file:
    file.write("{}\\n")
"""
# What ci/t/test_matrix.py imports from files that need a server.
IMPORTS = {
    "codings": "unpack = None\n",
    "harness": "Nginx = Upstream = fetch = wait_for = web_root = None\n",
    "test_dictionaries": "DICTIONARY = MAGIC = b''\nnamed = unzstd = None\nclass CodingVhosts: pass\n",
    "test_header": "VERSION = b'nginx version: stub'\n",
}
# The real matrix with these scenarios, each shown by one case that passes.
REAL = """import sys
import unittest

import real_matrix


class Stub(unittest.TestCase):
    def test_pass(self):
        pass


real_matrix.Stub = Stub
real_matrix.SCENARIOS = {}
real_matrix.CASES = [(name, "test_matrix.Stub.test_pass", "", "") for name in real_matrix.SCENARIOS]
sys.exit(real_matrix.main())
"""
FAILURE = "failed: settings matrix: no scenario ran"


class TestStage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tree = Path(temp.name)
        for directory in ("ci/t", "ci/tools", "bin"):
            (self.tree / directory).mkdir(parents=True)
        for directory in ("ci/t", "ci/tools"):
            for part in (ROOT / directory).iterdir():
                if part.suffix in (".py", ".sh"):
                    self.put(f"{directory}/{part.name}", "")
        self.put("ci/tools/env.sh", ENV)
        self.put("ci/tools/memcheck.py", "print(4)\n")
        self.put("bin/rustc", "#!/bin/sh\necho 'host: stub'\n")
        shutil.copy(ROOT / "ci/run.sh", self.tree / "ci/run.sh")

    def put(self, name, text):
        path = self.tree / name
        path.write_text(text or ("#!/bin/sh\n" if name.endswith(".sh") else ""))
        path.chmod(0o755)

    def stage(self, profile, scenarios, matrix=MATRIX):
        self.put("ci/t/test_matrix.py", matrix.format(scenarios))
        env = dict(
            os.environ, TEST_PROFILE=profile, PATH=f"{self.tree / 'bin'}:{os.environ['PATH']}"
        )
        env.pop("MATRIX_RAN", None)
        return subprocess.run(
            ["bash", str(self.tree / "ci/run.sh"), "test"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def test_matrix_ran(self):
        for profile in ("full", "quick"):
            with self.subTest(profile=profile):
                done = self.stage(profile, 12)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_no_scenario(self):
        for profile in ("full", "quick"):
            with self.subTest(profile=profile):
                self.assertEqual(self.stage(profile, 12).returncode, 0)
                done = self.stage(profile, 0)
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(FAILURE, done.stderr)

    def test_real_matrix(self):
        for name, text in IMPORTS.items():
            self.put(f"ci/t/{name}.py", text)
        shutil.copy(ROOT / "ci/t/test_matrix.py", self.tree / "ci/t" / "real_matrix.py")
        for profile in ("full", "quick"):
            with self.subTest(profile=profile):
                done = self.stage(profile, ("config", "types"), REAL)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual((self.tree / ".build/matrix-ran").read_text(), "2\n")
                done = self.stage(profile, (), REAL)
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn("matrix: 0 scenarios, 0 cases, 0 run here", done.stdout)
                self.assertIn(FAILURE, done.stderr)

    def test_call_removed(self):
        script = self.tree / "ci/run.sh"
        original = script.read_text()
        calls = {
            "full": '        parts+=("with_filters python3 ci/t/test_matrix.py")\n',
            "quick": '        parts+=("python3 ci/t/test_matrix.py")\n',
        }
        for profile, call in calls.items():
            with self.subTest(profile=profile):
                # The count that this run leaves must not serve the next one.
                script.write_text(original)
                self.assertEqual(self.stage(profile, 12).returncode, 0)
                self.assertEqual(original.count(call), 1)
                script.write_text(original.replace(call, ""))
                done = self.stage(profile, 12)
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(FAILURE, done.stderr)


if __name__ == "__main__":
    unittest.main()
