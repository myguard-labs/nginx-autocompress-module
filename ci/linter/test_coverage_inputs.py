"""Check coverage inputs and command diagnostics."""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType
from typing import Protocol, cast
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
COVERAGE_TOOL = Path(os.environ.get("COVERAGE_TOOL", ROOT / "ci/tools/coverage.py"))
SPEC = importlib.util.spec_from_file_location("coverage_tool", COVERAGE_TOOL)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError(f"cannot load coverage tool from {COVERAGE_TOOL}")


class CoverageTool(Protocol):
    ROOT: Path
    BUILD_INPUTS: tuple[str, ...]

    def build_input_hashes(self) -> dict[str, str]: ...

    def digest(self, path: Path) -> str: ...

    def run(self, *args: str) -> str: ...


coverage_module: ModuleType = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(coverage_module)
coverage = cast(CoverageTool, coverage_module)
coverage.ROOT = ROOT

FIXTURES = (
    "ci/fixtures/incompatible-zstd/config",
    "ci/fixtures/incompatible-zstd/ngx_http_zstd_filter_module.c",
    "ci/fixtures/incompatible-zstd-order/config",
    "ci/fixtures/incompatible-zstd-order/ngx_http_zstd_filter_module.c",
    "ci/fixtures/redirected-gzip/config",
    "ci/fixtures/redirected-gzip/ngx_http_redirected_gzip_module.c",
    "ci/fixtures/replaced-value/config",
    "ci/fixtures/replaced-value/ngx_http_replaced_value_filter_module.c",
)


class CoverageCommands(unittest.TestCase):
    def test_subprocess_failure_diagnostic_prefers_stderr(self):
        for status, stderr, expected in (
            (1, "", "pause fixture failed"),
            (1, "stderr diagnostic", "stderr diagnostic"),
            (0, "stderr diagnostic", "stderr diagnostic"),
        ):
            with self.subTest(status=status, stderr=stderr):
                command = (
                    f"import sys; print('pause fixture failed'); "
                    f"sys.stderr.write({stderr!r}); sys.exit({status})"
                )
                with self.assertRaises(ValueError) as error:
                    coverage.run(sys.executable, "-c", command)
                self.assertEqual(
                    str(error.exception), f"{sys.executable} (status {status}): {expected}"
                )

    def test_subprocess_failure_keeps_a_bounded_stdout_tail(self):
        command = "import sys; print('x' * 5000 + 'fixture summary'); sys.exit(1)"
        with self.assertRaises(ValueError) as error:
            coverage.run(sys.executable, "-c", command)
        diagnostic = str(error.exception).split("(status 1): ", 1)[1]
        self.assertEqual(len(diagnostic), 4096)
        self.assertTrue(diagnostic.endswith("fixture summary"))

    def test_subprocess_success_returns_stdout(self):
        self.assertEqual(coverage.run(sys.executable, "-c", "print('success')"), "success\n")


class CoverageInputs(unittest.TestCase):
    def test_snapshot_hashes_all_real_filter_fixtures(self):
        hashes = coverage.build_input_hashes()
        for name in FIXTURES:
            with self.subTest(path=name):
                self.assertEqual(hashes[name], coverage.digest(ROOT / name))

    def test_snapshot_hashes_the_c_sources_of_the_suites(self):
        sources = sorted((ROOT / "ci/t").glob("*.c"))
        self.assertTrue(sources)
        hashes = coverage.build_input_hashes()
        for path in sources:
            name = path.relative_to(ROOT).as_posix()
            with self.subTest(path=name):
                self.assertEqual(hashes.get(name), coverage.digest(path))

    def test_snapshot_hashes_the_workspace_rustc_wrapper(self):
        wrapper = "ci/tools/coverage-rustc.sh"
        self.assertEqual(
            coverage.build_input_hashes().get(wrapper), coverage.digest(ROOT / wrapper)
        )

    def test_each_filter_fixture_drift_changes_its_hash(self):
        local_git_vars = subprocess.check_output(
            ["git", "rev-parse", "--local-env-vars"], text=True
        ).splitlines()
        isolated_env = {
            key: value for key, value in os.environ.items() if key not in local_git_vars
        }
        with (
            patch.dict(os.environ, isolated_env, clear=True),
            tempfile.TemporaryDirectory() as directory,
        ):
            root = Path(directory)
            for name in FIXTURES:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("original\n")
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(root), "add", "--force", "--", *FIXTURES], check=True)

            with patch.object(coverage, "ROOT", root), patch.object(coverage, "BUILD_INPUTS", ()):
                original = coverage.build_input_hashes()
                self.assertEqual(set(original), set(FIXTURES))
                for name in FIXTURES:
                    with self.subTest(path=name):
                        path = root / name
                        path.write_text("independent drift\n")
                        changed = coverage.build_input_hashes()
                        self.assertNotEqual(changed[name], original[name])
                        self.assertEqual(
                            {key for key in FIXTURES if changed[key] != original[key]},
                            {name},
                        )
                        path.write_text("original\n")


if __name__ == "__main__":
    unittest.main()
