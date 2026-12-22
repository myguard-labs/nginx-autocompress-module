"""Run by ci/test-flags.sh, against an nginx that keeps its request flags elsewhere."""

import tempfile
import unittest
from pathlib import Path

import harness
from harness import Nginx, fetch, gunzip

LINES = b"".join(b"<p>line %d</p>\n" % n for n in range(4000))
# Not HTML: the SSI filter would then ask for this file in memory by itself.
PAGE = b'<b>begin</b><!--# include virtual="/part.txt" --><b>end</b>'


class Flags(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(tempfile.mkdtemp(prefix="zlibng-root-"))
        cls.addClassCleanup(harness.shutil.rmtree, root)
        (root / "page.html").write_bytes(PAGE)
        (root / "part.txt").write_bytes(LINES)
        (root / "plain.html").write_bytes(LINES)
        cls.server = Nginx("zlibng on; zlibng_min_length 0; ssi on; sendfile on;", root)
        cls.addClassCleanup(cls.server.stop)

    def check(self, path, expected):
        response = fetch(self.server.port, path, {"Accept-Encoding": "gzip"})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        body = gunzip(response.body)
        self.assertEqual(len(body), len(expected))
        self.assertEqual(body, expected)

    def test_file(self):
        self.check("/plain.html", LINES)

    def test_included_file(self):
        """A subrequest reads the file into memory only if the right flag is set."""
        self.check("/page.html", b"<b>begin</b>" + LINES + b"<b>end</b>")


if __name__ == "__main__":
    unittest.main()
