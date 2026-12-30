"""Small real-server exercise for modules built with optional codecs disabled."""

import json
import os
import random
import re
import unittest
from itertools import product
from unittest import mock

import harness
from codings import unpack
from harness import Nginx, Upstream, fetch, web_root
from test_cdn_check import brotli, zstd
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

    def test_a_long_body_pauses_only_while_something_is_left(self):
        """Level 9 on 64 KiB of hex digits takes far longer than the time slice, which starts
        to run after 16 KiB, so every slice is over after two steps of the compressor, however
        fast the host is. A buffer of 512 KiB has work left then, and the response lets the
        other connections have their turn. A buffer of 64 KiB is used up by each step, so
        nothing is left to compress, and the response goes on with the next one at once."""
        body = random.Random(1).randbytes(1 << 20).hex().encode()
        root = web_root({"large.html": body}, self.addCleanup)
        for test_directive, size in product(("", "autocompress_test step=0;"), ("512k", "64k")):
            # One output buffer takes the whole response, so that no step ends for want of room.
            server = Nginx(
                f"gzip on; gzip_comp_level 9; gzip_buffers 4 4m; output_buffers 1 {size}; "
                f"{test_directive}",
                root,
                self.addCleanup,
            )
            with self.subTest(test_directive=bool(test_directive), buffers=size):
                start = len(server.module_log())
                response = fetch(server.port, "/large.html", {"Accept-Encoding": "gzip"})
                self.assertEqual(response.headers.get("content-encoding"), "gzip")
                self.assertEqual(unpack(response.body, "gzip"), body)
                log = "\n".join(server.module_log(start))
                pauses = re.findall(r"pause after \d+ bytes", log)
                if size == "512k":
                    self.assertGreaterEqual(len(pauses), len(body) // (512 << 10))
                else:
                    self.assertEqual(pauses, [], "a pause with nothing left to compress")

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

    def test_unpacks_what_is_built_in(self):
        """A client that does not accept br or zstd gets the plain body if this build has the
        decoder. A body in the other coding goes on as it came."""
        body = b"coverage fixture\n" * 4096
        packed = {"br": brotli(body), "zstd": zstd(body)}
        built = packed.keys() & set(os.environ["COVERAGE_CODECS"].split(","))

        def reply(request):
            coding = request.argument
            request.reply(packed[coding], {"Content-Encoding": coding, "ETag": '"v1"'})

        upstream = Upstream({"packed": reply}, self.addCleanup)
        # Without any decoder nginx refuses the directive.
        unpacks = "autocompress_decompress on;" if built else ""
        for test_directive in ("", "autocompress_test step=0;"):
            server = Nginx(
                f"location / {{ {unpacks} proxy_pass http://127.0.0.1:{upstream.port}; }}",
                "/nonexistent",
                self.addCleanup,
                outer=test_directive,
            )
            for coding, accept in product(packed, (None, "gzip", "br", "zstd")):
                with self.subTest(test_directive=test_directive, coding=coding, accept=accept):
                    headers = {"Accept-Encoding": accept} if accept else {}
                    response = fetch(server.port, f"/packed/{coding}", headers)
                    self.assertEqual(response.status, 200)
                    plain = coding in built and accept != coding
                    expected = body if plain else packed[coding]
                    self.assertEqual(response.body, expected)
                    names = ("content-encoding", "content-length", "etag", "vary")
                    self.assertEqual(
                        [response.headers.get(name) for name in names],
                        [
                            None if plain else coding,
                            None if plain else str(len(expected)),
                            'W/"v1"' if plain else '"v1"',
                            "Accept-Encoding" if coding in built else None,
                        ],
                    )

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
