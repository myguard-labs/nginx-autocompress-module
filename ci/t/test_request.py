"""src/request.c by itself, compiled with nginx's headers: what no response shows."""

import os
import re
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).with_name("request_test.c")
# The objs directory of the nginx that the module is built for.
OBJS = Path(os.environ["NGINX_BUILD_DIR"])


class Request(unittest.TestCase):
    def test_allowed_leaves_the_request_as_it_was(self):
        """Fails if autocompress_allowed() keeps nginx's answer or the header it made, or if
        a headers probe that failed leaves something of itself in the response."""
        makefile = (OBJS / "Makefile").read_text()
        includes = re.search(r"^ALL_INCS = ((?:.*\\\n)*.*)", makefile, re.MULTILINE)[1]
        includes = shlex.split(includes.replace("\\\n", " "))
        self.assertIn("src/http", includes)
        with tempfile.TemporaryDirectory(prefix="autocompress-request-") as work:
            program = Path(work) / "request_test"
            compiler = shlex.split(os.environ.get("CC", "cc"))
            # The standalone fixture does not call the Cache Turbo variable readers.
            # Discard those functions, whose nginx symbols are available in the server.
            subprocess.run(
                [
                    *compiler,
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-ffunction-sections",
                    "-Wl,--gc-sections",
                    *includes,
                    "-o",
                    program,
                    SOURCE,
                ],
                cwd=OBJS.parent,
                check=True,
            )
            result = subprocess.run([program], stdout=subprocess.PIPE, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout)


if __name__ == "__main__":
    unittest.main()
