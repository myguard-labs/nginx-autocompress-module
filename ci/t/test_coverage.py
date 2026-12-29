"""Small real-server exercise for modules built with optional codecs disabled."""

import os
import unittest
from itertools import product

from codings import unpack
from harness import Nginx, fetch, web_root
from test_legacy import error


class CoverageFixture(unittest.TestCase):
    def test_release_and_test_directive(self):
        body = b"coverage fixture\n" * 4096
        root = web_root({"page.html": body}, self.addCleanup)
        enabled = {"gzip", "deflate", *filter(None, os.environ["COVERAGE_CODECS"].split(","))}
        for test_directive, codings in product(
            ("", "autocompress_test step=0;"), ("", "autocompress_codings all;")
        ):
            server = Nginx(
                "", root, self.addCleanup, outer=f"autocompress on; {test_directive} {codings}"
            )
            for coding in ("gzip", "deflate", "br", "zstd", "dcz"):
                with self.subTest(
                    test_directive=bool(test_directive), codings=codings, coding=coding
                ):
                    expected = coding if coding in enabled else None
                    response = fetch(server.port, "/page.html", {"Accept-Encoding": coding})
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers.get("content-encoding"), expected)
                    self.assertEqual(unpack(response.body, expected), body)

    def test_switches_for_unavailable_encoders(self):
        unavailable = {"br", "zstd"} - set(os.environ["COVERAGE_CODECS"].split(","))
        if "zstd" in unavailable:
            unavailable.add("dcz")
        for coding in sorted(unavailable):
            with self.subTest(coding):
                self.assertIsNone(error(f"autocompress_codings all -{coding};"))
                self.assertEqual(
                    error(f"autocompress_codings {coding};"),
                    f'coding "{coding}" in "autocompress_codings" is not built in',
                )


if __name__ == "__main__":
    unittest.main()
