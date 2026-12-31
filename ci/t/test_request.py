"""src/request.c by itself, compiled with nginx's headers: what no response shows."""

import argparse
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).with_name("request_test.c")
# The objs directory of the nginx that the module is built for.
OBJS = Path(os.environ["NGINX_BUILD_DIR"])


def build(program, request_object=None):
    makefile = (OBJS / "Makefile").read_text()
    includes = re.search(r"^ALL_INCS = ((?:.*\\\n)*.*)", makefile, re.MULTILINE)[1]
    includes = shlex.split(includes.replace("\\\n", " "))
    if "src/http" not in includes:
        raise ValueError(f"{OBJS}: no nginx HTTP headers in Makefile")
    compiler = shlex.split(os.environ.get("CC", "cc"))
    coverage_flags = (
        ["-DREQUEST_EVENT_FIXTURE", "--coverage", "-Wl,--build-id=sha1"] if request_object else []
    )
    # Discard functions whose nginx symbols are available only in the server.
    subprocess.run(
        [
            *compiler,
            "-Wall",
            "-Wextra",
            "-Werror",
            "-ffunction-sections",
            "-Wl,--gc-sections",
            *coverage_flags,
            *includes,
            "-o",
            program,
            SOURCE,
            *([request_object] if request_object else []),
        ],
        cwd=OBJS.parent,
        check=True,
    )


class Request(unittest.TestCase):
    def test_allowed_leaves_the_request_as_it_was(self):
        """Fails if autocompress_allowed() keeps nginx's answer or the header it made, or if
        a headers probe that failed leaves something of itself in the response."""
        with tempfile.TemporaryDirectory(prefix="autocompress-request-") as work:
            program = Path(work) / "request_test"
            build(program)
            result = subprocess.run([program], stdout=subprocess.PIPE, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout)


if __name__ == "__main__":
    if "--coverage-object" in sys.argv:
        parser = argparse.ArgumentParser(description="Link the event fixture to the module object")
        parser.add_argument("--coverage-object", type=Path, required=True)
        parser.add_argument("--output", type=Path, required=True)
        args = parser.parse_args()
        build(args.output, args.coverage_object)
    else:
        unittest.main()
