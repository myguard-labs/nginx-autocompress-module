"""Small real-server exercise for modules built with optional codecs disabled."""

import json
import os
import unittest
from itertools import product
from unittest import mock

import harness
from codings import unpack
from harness import Nginx, fetch, web_root
from test_coexist import BROTLI_SO, config_test, load_order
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

    def test_brotli_filter_is_turned_off(self):
        """Fails if the brotli filter keeps nginx from starting, or still compresses."""
        body = b"coverage fixture\n" * 4096
        root = web_root({"page.html": body}, self.addCleanup)
        built = "br" in os.environ["COVERAGE_CODECS"].split(",")
        ours = harness.MODULE_SO
        # The harness finds the build with autocompress_test by the last module.
        for modules, test_directive in (
            ((BROTLI_SO, ours), ""),
            ((ours, BROTLI_SO), ""),
            ((BROTLI_SO, ours), "autocompress_test step=0;"),
        ):
            with load_order(*modules):
                server = Nginx(
                    f"autocompress on; {test_directive}", root, self.addCleanup, outer="brotli on;"
                )
            for coding, expected in (("br", "br" if built else None), ("gzip", "gzip")):
                with self.subTest(modules[0], test_directive=test_directive, coding=coding):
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

    def test_switch_for_an_unavailable_decoder(self):
        """One decoder is enough: nginx refuses the directive only without any."""
        has_one = {"br", "zstd"} & set(os.environ["COVERAGE_CODECS"].split(","))
        self.assertEqual(
            error("server { autocompress_decompress on; }"),
            None if has_one else '"autocompress_decompress" needs a build with br or zstd',
        )
        self.assertIsNone(error("server { autocompress_decompress off; }"))

    def test_report_names_the_unavailable_encoders(self):
        unavailable = {"br", "zstd"} - set(os.environ["COVERAGE_CODECS"].split(","))
        if "zstd" in unavailable:
            unavailable.add("dcz")
        root = web_root({}, self.addCleanup)
        server = Nginx("", root, self.addCleanup, outer="autocompress on;")
        with mock.patch.dict(os.environ, {"AUTOCOMPRESS_REPORT": "1"}):
            result = config_test(server.work, server.work / "nginx.conf", "stderr", check=True)
        records = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([record["block"] for record in records], ["server"])
        for record in records:
            why = {name for name, reason in record["excluded"].items() if reason == "not-built"}
            self.assertEqual(why, unavailable)
            self.assertFalse(unavailable & set(record["codings"]))


if __name__ == "__main__":
    unittest.main()
