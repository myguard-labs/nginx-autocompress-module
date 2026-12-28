"""Small real-server exercise for modules built with optional codecs disabled."""

import os
import unittest

from codings import unpack
from harness import Nginx, fetch, web_root


class CoverageFixture(unittest.TestCase):
    def test_release_and_test_directive(self):
        body = b"coverage fixture\n" * 4096
        root = web_root({"page.html": body}, self.addCleanup)
        enabled = ["gzip", *filter(None, os.environ["COVERAGE_CODECS"].split(","))]
        for test_directive in ("", "autocompress_test step=0;"):
            server = Nginx("", root, self.addCleanup, outer=f"autocompress on; {test_directive}")
            for coding in ("gzip", "br", "zstd"):
                with self.subTest(test_directive=bool(test_directive), coding=coding):
                    expected = coding if coding in enabled else None
                    response = fetch(server.port, "/page.html", {"Accept-Encoding": coding})
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers.get("content-encoding"), expected)
                    self.assertEqual(unpack(response.body, expected), body)


if __name__ == "__main__":
    unittest.main()
