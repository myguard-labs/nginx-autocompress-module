"""autocompress on: which client gets which coding, the directives, and the variables."""

import gzip
import itertools
import os
import random
import re
import subprocess
import tempfile
import unittest
import zlib
from pathlib import Path

from codings import unpack
from harness import (
    GZIP,
    MODULE_SO,
    NGINX_BIN,
    Nginx,
    Response,
    Upstream,
    connect,
    fetch,
    read_all,
    wait_for,
    web_root,
)
from test_header import DEGRADATION

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))
PACKED = gzip.compress(PAGE)
NOISE = random.Random(1).randbytes(100_000)
# A client without gzip: nginx's function with its other rules always says no to this header.
DEFLATE = {"Accept-Encoding": "deflate"}
README = Path(__file__).resolve().parents[2] / "README.md"
VARIABLES = ("coding", "level", "ratio", "bytes_in", "bytes_out", "reason", "accept")


def packed(request):
    request.reply(PACKED, {"Content-Encoding": "gzip"})


def encoded(request):
    request.reply(PAGE, {"Content-Encoding": "br"})


def digest(request):
    request.reply(PAGE, {"Content-Digest": "sha-256=:AA==:"})


def chunked(request):
    request.chunks([PAGE])


def private(request):
    request.reply(PAGE, {"Cache-Control": "private"})


class Case(unittest.TestCase):
    """A server with pages of the same text, and a log with the variables."""

    @classmethod
    def files(cls):
        pages = {f"page.{suffix}": PAGE for suffix in ("html", "txt", "bin")}
        return pages | {f"{size}.html": PAGE[:size] for size in (19, 20, 99, 100, 200, 201, 1024)}

    @classmethod
    def start(cls, http, outer=""):
        cls.root = web_root(cls.files(), cls.addClassCleanup)
        cls.ids = itertools.count()
        cls.log = cls.root / "access.log"
        values = " ".join(f"{name}=$autocompress_{name}" for name in VARIABLES)
        log_format = (
            f"log_format facts 'id=$http_x_id {values} gzip_ratio=$gzip_ratio "
            "sent=$sent_http_content_encoding';"
        )
        cls.nginx = Nginx(
            f"access_log {cls.log} facts; {http.replace('ROOT', f'alias {cls.root}/;')}",
            cls.root,
            cls.addClassCleanup,
            outer=f"{log_format} {outer}",
        )

    def get(self, path, headers=GZIP, vary=True, body=PAGE, **options):
        """The coding of the answer, whose body and headers must be right."""
        response = fetch(self.nginx.port, path, headers, **options)
        self.assertEqual(response.status, 200)
        coding = response.headers.get("content-encoding")
        self.assertTrue(unpack(response.body, coding) == body, "another body")
        head = response.raw.partition(b"\r\n\r\n")[0].lower()
        self.assertEqual(head.count(b"\r\nvary: accept-encoding"), int(vary))
        if coding:
            self.assertNotIn("content-length", response.headers)
        self.response = response
        return coding

    def facts(self, path, headers=GZIP, parts=0, **options):
        """What is in the log line of a request, and in those of its subrequests before it."""
        number = next(self.ids)
        headers = {**headers, "X-Id": number}
        self.response = fetch(self.nginx.port, path, headers, **options)
        lines = []

        def logged():
            text = self.log.read_text()
            lines[:] = re.findall(rf"^id={number} (.*)\n", text, re.MULTILINE)
            return len(lines) > parts

        wait_for(logged, "the log lines")
        self.parts = [dict(re.findall(r"(\w+)=(\S+)", line)) for line in lines]
        return self.parts.pop()


class Rules(Case):
    """nginx's own rules hold for every coding, without its test for gzip in the header."""

    @classmethod
    def files(cls):
        include = b'<!--#include virtual="/%s/page.html"-->'
        return super().files() | {"on.html": include % b"on", "off.html": include % b"off"}

    @classmethod
    def setUpClass(cls):
        upstream = Upstream({"page": private}, cls.addClassCleanup)
        up = f"proxy_pass http://127.0.0.1:{upstream.port}/;"
        degraded = "location /degraded/ { ROOT gzip_disable degradation; }"
        cls.start(
            f"""
            autocompress on;
            location /on/ {{ ROOT log_subrequest on; }}
            location /off/ {{ ROOT autocompress off; }}
            location /http10/ {{ ROOT gzip_http_version 1.0; }}
            location /via/ {{ ROOT gzip_proxied any; }}
            location /up/ {{ {up} }}
            location /up_private/ {{ {up} gzip_proxied private; }}
            location /up_no_store/ {{ {up} gzip_proxied no-store auth; }}
            location /disable/ {{ ROOT gzip_disable Old; }}
            location /msie6/ {{ ROOT gzip_disable msie6; }}
            location /ssi/ {{ ROOT ssi on; }}
            location /ssi_off/ {{ ROOT ssi on; autocompress off; }}
            {degraded if DEGRADATION else ""}
            """,
            "degradation sbrk=1;" if DEGRADATION else "",
        )

    def test_control(self):
        """Without a rule against it, this client gets deflate."""
        self.assertEqual(self.get("/on/page.html", DEFLATE), "deflate")

    def test_http_version(self):
        self.assertIsNone(self.get("/on/page.html", DEFLATE, version="1.0"))
        # nginx ends an HTTP/1.0 body of unknown length by closing the connection.
        self.assertEqual(self.get("/http10/page.html", DEFLATE, version="1.0"), "deflate")

    def test_proxied(self):
        via = {**DEFLATE, "Via": "1.1 proxy"}
        password = {**via, "Authorization": "Basic dTpw"}
        for path, headers, expected in (
            ("/on/page.html", via, None),
            ("/via/page.html", via, "deflate"),
            # These look at the response, which is private.
            ("/up/page", via, None),
            ("/up_private/page", via, "deflate"),
            ("/up_no_store/page", via, None),
            ("/up_no_store/page", password, "deflate"),
        ):
            with self.subTest(path=path, headers=headers):
                self.assertEqual(self.get(path, headers), expected)

    def test_disable(self):
        for path, agent, expected in (
            ("/disable/page.html", "Old/1.0", None),
            ("/disable/page.html", "New/1.0", "deflate"),
            ("/msie6/page.html", "Mozilla/4.0 (MSIE 5.5;)", None),
            ("/on/page.html", "Mozilla/4.0 (MSIE 5.5;)", "deflate"),
        ):
            with self.subTest(path=path, agent=agent):
                self.assertEqual(self.get(path, {**DEFLATE, "User-Agent": agent}), expected)

    def test_subrequest(self):
        """The main request decides, and a part gets no coding of its own."""
        self.assertEqual(self.get("/ssi/on.html", DEFLATE), "deflate")
        self.assertEqual(self.get("/ssi/off.html", DEFLATE), "deflate")
        self.assertIsNone(self.get("/ssi_off/on.html", DEFLATE, vary=False))
        # No client sees the headers of a part, but its log line does. The variables there
        # are those of the main request, whose body is not at its end yet.
        for path, coding, reason in (
            ("/ssi/on.html", "deflate", "-"),
            ("/ssi_off/on.html", "-", "off"),
        ):
            with self.subTest(path):
                self.assertEqual(self.facts(path, DEFLATE, parts=1)["coding"], coding)
                (part,) = self.parts
                self.assertEqual((part["sent"], part["bytes_out"]), ("-", "-"))
                self.assertEqual((part["coding"], part["reason"]), (coding, reason))

    @unittest.skipUnless(DEGRADATION, "nginx is built without the degradation module")
    def test_degraded(self):
        self.assertIsNone(self.get("/degraded/page.html", DEFLATE))

    def test_header_is_put_back(self):
        """The log is written after the filters."""
        for value, accept in (("deflate", "deflate"), ("br;q=0.5, deflate", "br,deflate")):
            with self.subTest(value):
                facts = self.facts("/on/page.html", {"Accept-Encoding": value})
                self.assertEqual((facts["sent"], facts["accept"]), ("deflate", accept))


class Accept(Case):
    """The client's weights count, also where nginx's own gzip is on and would differ. Only
    gzip and deflate are on offer; the others are in Offer."""

    @classmethod
    def setUpClass(cls):
        cls.start(
            """
            location /on/ { ROOT autocompress on; }
            location /both/ { ROOT autocompress on; gzip on; }
            location /gzip/ { ROOT gzip on; }
            location /gzip_off/ { ROOT gzip on; autocompress off; }
            """,
            "autocompress_codings gzip deflate;",
        )

    CASES = (
        ("gzip", "gzip"),
        ("GZip", "gzip"),
        ("x-gzip", "gzip"),
        ("*", "gzip"),
        ("br, *;q=0.1", "gzip"),
        ("br;q=1, gzip\t;\tq=0.001", "gzip"),
        ("gzip, identity", "gzip"),
        ("gzip;q=0.5, identity;q=0.5", "gzip"),
        ("gzip;q=0.5, identity;q=0", "gzip"),
        ("gzip;q=0.5, identity", None),
        # br has the highest weight, but is not on offer; of the others the plain body has.
        ("br, gzip;q=0.5, identity;q=0.8", None),
        ("gzip;q=0", None),
        ("gzip;q=0, *", "deflate"),
        ("br", None),
        ("identity", None),
        ("", None),
        ("gzip;q=2", None),
        ("br gzip", None),
    )

    def test_weights(self):
        """The two locations differ only if nginx's own gzip gets its turn after ours."""
        for path in ("/on/page.html", "/both/page.html"):
            for value, expected in self.CASES:
                # What only the parser takes; the choice is the subject here.
                with self.subTest(path=path, value=value):
                    self.assertEqual(self.get(path, {"Accept-Encoding": value}), expected)
            with self.subTest(path=path, value="no header"):
                self.assertIsNone(self.get(path, {}))
            with self.subTest(path=path, value="two lines"):
                lines = [("Accept-Encoding", "br"), ("Accept-Encoding", "gzip")]
                self.assertEqual(self.get(path, lines), "gzip")

    def test_gzip_keeps_the_rule_of_nginx(self):
        for path in ("/gzip/page.html", "/gzip_off/page.html"):
            for value, expected in (
                ("gzip;q=0.5, identity", "gzip"),
                ("br gzip", "gzip"),
                ("*", None),
                ("x-gzip", None),
            ):
                with self.subTest(path=path, value=value):
                    self.assertEqual(self.get(path, {"Accept-Encoding": value}), expected)


class Offer(Case):
    """All four codings. The client's weights go first, and the order of the site decides only
    between codings of the same weight. But of gzip and deflate at the same weight it is gzip,
    whatever the order."""

    ALL = ("zstd", "br", "gzip", "deflate")

    @classmethod
    def files(cls):
        return super().files() | {"large.html": PAGE * 200}

    @classmethod
    def setUpClass(cls):
        cls.start(
            """
            location /default/ { ROOT }
            location /reverse/ { ROOT autocompress_codings deflate gzip br zstd; }
            location /two/ { ROOT autocompress_codings br gzip; }
            location /set/ {
                ROOT
                autocompress_zstd_level -5;
                autocompress_br_level 2;
                autocompress_zstd_window 1k;
                autocompress_br_window 1k;
            }
            """,
            "autocompress on;",
        )

    def check(self, value, **expected):
        for location, coding in expected.items():
            with self.subTest(value=value, location=location):
                path = f"/{location}/page.html"
                self.assertEqual(self.get(path, {"Accept-Encoding": value}), coding)

    def test_same_weight(self):
        self.check("gzip, deflate, br, zstd", default="zstd", reverse="gzip", two="br")
        self.check("gzip, deflate, br", default="br", reverse="gzip", two="br")
        self.check("zstd;q=0.7, br;q=0.7", default="zstd", reverse="br", two="br")
        self.check("*", default="zstd", reverse="gzip", two="br")
        self.check("*;q=0.5, zstd;q=0", default="br", reverse="gzip", two="br")
        self.check("identity, br, zstd", default="zstd", reverse="br", two="br")

    def test_weights_go_first(self):
        for coding in self.ALL:
            offered = {"default": coding, "reverse": coding}
            others = [name for name in self.ALL if name != coding]
            rest = ", ".join(f"{name};q=0.8" for name in others)
            self.check(coding, **offered)
            self.check(f"{rest}, {coding};q=0.801", **offered)
            self.check(f"{coding};q=0.002, {rest.replace('0.8', '0.001')}", **offered)
            # Preferred to the plain body, as good as that, and worse.
            self.check(f"{coding};q=0.5, identity;q=0.4", **offered)
            self.check(f"{coding};q=0.5, identity;q=0.5", **offered)
            self.check(f"{coding};q=0.5, identity;q=0.6", default=None, reverse=None)
            self.check(f"{coding};q=0.5, identity", default=None, reverse=None)

    def test_refused_by_the_client(self):
        for coding in self.ALL:
            self.check(f"{coding};q=0", default=None, reverse=None, two=None)
            others = [name for name in self.ALL if name != coding]
            left = ", ".join([f"{coding};q=0", *others])
            self.check(left, default=others[0], reverse="gzip" if coding != "gzip" else "deflate")
            self.check(f"{coding};q=0, *;q=0.1", default=others[0])

    def test_site_does_not_offer_it(self):
        self.check("zstd", two=None)
        self.check("zstd, gzip;q=0.1", two="gzip")
        self.check("zstd, gzip;q=0.1, identity;q=0.2", two=None)

    def test_settings_reach_the_compressor(self):
        """The level in the log, the window in the first bytes of the body."""
        body = PAGE * 200
        for path, coding, level, window in (
            ("/default/large.html", "zstd", "3", 19),
            ("/set/large.html", "zstd", "-5", 10),
            ("/default/large.html", "br", "4", 19),
            ("/set/large.html", "br", "2", 10),
        ):
            with self.subTest(path=path, coding=coding):
                facts = self.facts(path, {"Accept-Encoding": coding})
                self.assertEqual((facts["coding"], facts["level"]), (coding, level))
                data = self.response.body
                self.assertTrue(unpack(data, coding) == body)
                if coding == "zstd":
                    # RFC 8878, section 3.1.1.1: not one segment, then the exponent.
                    self.assertFalse(data[4] & 0x20)
                    self.assertEqual(data[5], (window - 10) << 3)
                else:
                    # RFC 7932, section 9.1: 7 bits for the small ones, 4 for the others.
                    bits = {10: (0x7F, 0b0100001), 19: (0x0F, 0b0101)}[window]
                    self.assertEqual(data[0] & bits[0], bits[1])


class Memory(Case):
    """autocompress_memory: a response that does not fit goes out plain."""

    # Neither fits in the sockets, so a client that does not read holds a compressor.
    LARGE = random.Random(4).randbytes(12 << 20)
    ZSTD = {"Accept-Encoding": "zstd"}
    WARNING = '"autocompress_memory" is used up'

    @classmethod
    def files(cls):
        return super().files() | {"large.html": cls.LARGE}

    def setUp(self):
        # Two zstd compressors with a window of 512 KiB need a little more than 4 MiB.
        self.start(
            """
            location /on/ { ROOT autocompress on; }
            location /gzip/ { ROOT gzip on; }
            """,
            "autocompress_memory 4m;",
        )

    def hold(self, path, headers):
        """A response of which the client reads nothing yet."""
        start = len(self.nginx.module_log())
        sock = connect(self.nginx.port, path, headers, receive_buffer=4096)
        self.addCleanup(sock.close)
        wait_for(
            lambda: re.search(
                "compressor (created|reused)", "\n".join(self.nginx.module_log(start))
            ),
            "the compressor",
        )
        return sock

    def test_plain_while_others_hold_it(self):
        sock = self.hold("/on/large.html", self.ZSTD)
        for _ in range(3):
            # Vary as always, or a cache would give the plain body to everybody.
            self.assertIsNone(self.get("/on/large.html", self.ZSTD, body=self.LARGE))
        facts = self.facts("/on/large.html", self.ZSTD)
        self.assertEqual((facts["reason"], facts["coding"]), ("memory", "-"))
        self.assertEqual(int(self.response.headers["content-length"]), len(self.LARGE))
        # Not a line for each of them.
        self.assertEqual(self.nginx.log_text().count(self.WARNING), 1)
        # There is room for less.
        self.assertEqual(self.get("/on/page.html", self.ZSTD), "zstd")
        # HEAD needs no compressor.
        head = fetch(self.nginx.port, "/on/large.html", self.ZSTD, method="HEAD")
        self.assertEqual(head.headers["content-encoding"], "zstd")

        start = len(self.nginx.module_log())
        self.assertTrue(unpack(Response(read_all(sock)).body, "zstd") == self.LARGE)
        self.assertEqual(self.get("/on/large.html", self.ZSTD, body=self.LARGE), "zstd")
        self.given_back(start)

    def test_client_that_leaves_gives_it_back(self):
        sock = self.hold("/on/large.html", self.ZSTD)
        start = len(self.nginx.module_log())
        sock.close()
        self.given_back(start)
        self.assertEqual(self.get("/on/large.html", self.ZSTD, body=self.LARGE), "zstd")

    def test_gzip_on_counts_but_is_never_refused(self):
        """About 340 KiB each, so 12 of them fit."""
        held = [self.hold("/gzip/large.html", GZIP) for _ in range(13)]
        self.assertIsNone(self.get("/on/page.html", GZIP))
        self.assertEqual(self.facts("/on/page.html")["reason"], "memory")
        self.assertEqual(self.get("/gzip/page.html", GZIP), "gzip")
        start = len(self.nginx.module_log())
        for sock in held:
            sock.close()
        self.given_back(start)
        self.assertEqual(self.get("/on/page.html", GZIP), "gzip")

    def given_back(self, start):
        """Waits for a release since then that leaves nothing counted."""

        def left():
            log = "\n".join(self.nginx.module_log(start))
            return re.findall(r"other responses take (\d+)", log)[-1:]

        wait_for(lambda: left() == ["0"], "the memory")


class Deflate(Case):
    """The second coding: the format of RFC 1950, only for a client that likes it better."""

    @classmethod
    def files(cls):
        return super().files() | {"noise.html": NOISE, "large.html": PAGE * 200}

    @classmethod
    def setUpClass(cls):
        upstream = Upstream({"packed": packed, "chunked": chunked}, cls.addClassCleanup)
        up = f"proxy_pass http://127.0.0.1:{upstream.port}/;"
        levels = "".join(
            f"location /level{n}/ {{ ROOT autocompress_gzip_level {n}; }}" for n in range(1, 10)
        )
        cls.start(
            f"""
            autocompress on;
            {levels}
            location /default/ {{ ROOT }}
            location /deflate_first/ {{ ROOT autocompress_codings deflate gzip; }}
            location /only_deflate/ {{ ROOT autocompress_codings deflate; }}
            location /only_gzip/ {{ ROOT autocompress_codings gzip; }}
            location /gzip_on/ {{ ROOT autocompress off; gzip on; }}
            location /small_window/ {{ ROOT gzip_window 1k; }}
            location /small_buffers/ {{ ROOT gzip_buffers 2 1k; }}
            location /up/ {{ {up} gunzip on; }}
            """,
            "autocompress_codings gzip deflate;",
        )

    def test_choice(self):
        """Only with more weight than gzip, whatever the order of the site."""
        locations = ("default", "deflate_first", "only_deflate", "only_gzip", "gzip_on")
        gz, de = "gzip", "deflate"
        for value, *expected in (
            ("deflate", de, de, de, None, None),
            ("gzip, deflate", gz, gz, None, gz, gz),
            ("deflate, gzip", gz, gz, None, gz, gz),
            ("gzip;q=0.5, deflate;q=0.5", gz, gz, None, gz, gz),
            ("gzip;q=0.5, deflate;q=0.501", de, de, de, gz, gz),
            ("gzip;q=0.5, deflate;q=0.499", gz, gz, None, gz, gz),
            ("gzip;q=0, deflate;q=0.001", de, de, de, None, None),
            ("*", gz, gz, None, gz, None),
            ("*;q=0.5, gzip;q=0", de, de, de, None, None),
            ("*;q=0.5, deflate;q=0", gz, gz, None, gz, None),
            ("br, deflate;q=0.1", de, de, de, None, None),
            ("deflate;q=0.5, identity", None, None, None, None, None),
            ("deflate;q=0", None, None, None, None, None),
        ):
            for location, coding in zip(locations, expected, strict=True):
                with self.subTest(value=value, location=location):
                    headers = {"Accept-Encoding": value}
                    self.assertEqual(self.get(f"/{location}/page.html", headers), coding)

    def test_format(self):
        """A zlib header, the data, and the Adler-32 of the body in network order."""
        for location in (*(f"level{n}" for n in range(1, 10)), "small_window", "small_buffers"):
            for name, body in (
                ("page", PAGE),
                ("20", PAGE[:20]),
                ("noise", NOISE),
                ("large", PAGE * 200),
            ):
                with self.subTest(location=location, name=name):
                    path = f"/{location}/{name}.html"
                    self.assertEqual(self.get(path, DEFLATE, body=body), "deflate")
                    data = self.response.body
                    # The window in the upper half: 32 KiB, or 1 KiB.
                    self.assertEqual(data[0], 0x28 if location == "small_window" else 0x78)
                    self.assertEqual(int.from_bytes(data[:2], "big") % 31, 0)
                    # No dictionary that the client would need.
                    self.assertFalse(data[1] & 0x20)
                    self.assertEqual(data[-4:], zlib.adler32(body).to_bytes(4, "big"))
                    self.assertEqual(zlib.decompress(data[2:-4], -15), body)

    def test_headers(self):
        self.assertEqual(self.get("/default/page.html", DEFLATE), "deflate")
        get = self.response.headers
        self.assertRegex(get["etag"], r'^W/"')
        self.assertNotIn("accept-ranges", get)
        head = fetch(self.nginx.port, "/default/page.html", DEFLATE, method="HEAD")
        self.assertEqual(head.wire, b"")
        for headers in (get, head.headers):
            headers.pop("transfer-encoding", None)
            headers.pop("date")
        self.assertEqual(head.headers, get)

    def test_upstream(self):
        """The first arrives as gzip, which gunzip takes off for this client."""
        for path in ("/up/packed", "/up/chunked"):
            with self.subTest(path):
                self.assertEqual(self.get(path, DEFLATE), "deflate")
        self.assertEqual(fetch(self.nginx.port, "/up/packed", GZIP).body, PACKED)

    def test_compressors_are_not_mixed(self):
        """An idle compressor keeps its wrapper, so the other coding never gets it."""
        path = "/level5/page.html"
        for number, headers in enumerate((GZIP, DEFLATE, DEFLATE, GZIP, GZIP, DEFLATE)):
            start = len(self.nginx.module_log())
            coding = self.get(path, headers)
            with self.subTest(number=number):
                self.assertEqual(coding, headers["Accept-Encoding"])
                line = f"compressor {'created' if number < 2 else 'reused'}, level 5"
                self.assertIn(line, self.nginx.module_log(start))


class Directives(Case):
    """Defaults, inheritance and override. /level<n>/ is gzip at that level."""

    LEVELS = "".join(
        f"location /level{n}/ {{ ROOT gzip on; autocompress off; gzip_comp_level {n}; }}"
        for n in range(2, 10)
    )

    def packed(self, path):
        self.assertEqual(self.get(path), "gzip")
        return self.response.body

    def check_level(self, location, level):
        """That level, for a large body and for a small one."""
        self.assertEqual(self.facts(f"{location}/page.html")["level"], str(level))
        self.assertEqual(self.facts(f"{location}/1024.html")["level"], str(level))
        if level > 1:
            packed = self.packed(f"{location}/page.html")
            self.assertTrue(packed == self.packed(f"/level{level}/page.html"))

    def check_lengths(self, location, shortest, longest=None):
        sizes = (19, 20, 99, 100, 200, 201, 1024)
        for size in sizes:
            with self.subTest(location=location, size=size):
                wanted = size >= shortest and (longest is None or size <= longest)
                coding = self.get(f"{location}/{size}.html", body=PAGE[:size], vary=wanted)
                self.assertEqual(coding, "gzip" if wanted else None)

    def check_types(self, location, *types):
        """The types besides text/html, which is always there."""
        for suffix in ("html", "txt", "bin"):
            with self.subTest(location=location, type=suffix):
                wanted = suffix in types or suffix == "html"
                coding = self.get(f"{location}/page.{suffix}", vary=wanted)
                self.assertEqual(coding, "gzip" if wanted else None)

    def test_gzip_directives_are_the_defaults(self):
        self.start(
            f"""
            {self.LEVELS}
            location /default/ {{ ROOT autocompress on; }}
            location /gzip/ {{
                ROOT
                autocompress on;
                gzip_comp_level 5;
                gzip_min_length 100;
                gzip_types text/plain;
            }}
            """
        )
        # As with "gzip on": level 1 is for small bodies only.
        self.assertEqual(self.facts("/default/page.html")["level"], "2")
        self.assertEqual(self.facts("/default/1024.html")["level"], "1")
        self.check_lengths("/default", 20)
        self.check_types("/default")
        self.check_level("/gzip", 5)
        self.check_lengths("/gzip", 100)
        self.check_types("/gzip", "txt")

    def test_own_directives_go_first(self):
        self.start(
            f"""
            {self.LEVELS}
            location /on/ {{ ROOT }}
            location /one/ {{ ROOT autocompress_gzip_level 1; }}
            location /unlimited/ {{ ROOT autocompress_max_length 0; }}
            location /every/ {{ ROOT autocompress_types *; }}
            location /not_on/ {{ ROOT gzip on; autocompress off; }}
            """,
            """
            autocompress on;
            autocompress_gzip_level 7;
            autocompress_min_length 100;
            autocompress_max_length 200;
            autocompress_types application/octet-stream;
            autocompress_codings gzip;
            gzip_comp_level 3;
            gzip_min_length 201;
            gzip_types text/plain;
            """,
        )
        for location in ("/on", "/one", "/every"):
            self.check_lengths(location, 100, 200)
        self.check_lengths("/unlimited", 100)
        # /on/ has a longest length, which page.html is over.
        self.check_types("/unlimited", "bin")
        self.check_level("/unlimited", 7)
        self.assertEqual(self.facts("/one/200.html")["level"], "1")
        # None of them counts for "gzip on".
        self.check_lengths("/not_on", 201)
        self.check_types("/not_on", "txt")
        self.check_level("/not_on", 3)

    def test_inheritance(self):
        """Every directive from the http block, the server, a location and one in it."""
        self.start(
            f"""
            {self.LEVELS}
            autocompress_gzip_level 4;
            location /server/ {{ ROOT }}
            location /outer/ {{
                ROOT
                autocompress_gzip_level 6;
                autocompress_types *;
                location /outer/inner/ {{ ROOT }}
                location /outer/own/ {{ ROOT
                    autocompress_types application/octet-stream;
                    autocompress_min_length 201;
                }}
                location /outer/off/ {{
                    ROOT
                    autocompress off;
                    location /outer/off/on/ {{ ROOT autocompress on; }}
                }}
            }}
            """,
            """
            autocompress on;
            autocompress_gzip_level 9;
            autocompress_min_length 100;
            autocompress_types text/plain;
            """,
        )
        self.check_level("/server", 4)
        self.check_types("/server", "txt")
        self.check_lengths("/server", 100)
        for location in ("/outer", "/outer/inner", "/outer/off/on"):
            self.check_level(location, 6)
            self.check_types(location, "txt", "bin")
            self.check_lengths(location, 100)
        self.check_types("/outer/own", "bin")
        self.check_lengths("/outer/own", 201)
        self.assertIsNone(self.get("/outer/off/page.html", vary=False))

    def test_if(self):
        self.start(
            """
            location /off/ { ROOT if ($arg_x) { autocompress on; } }
            location /on/ { ROOT autocompress on; if ($arg_x) { autocompress off; } }
            """
        )
        self.assertIsNone(self.get("/off/page.html", vary=False))
        self.assertEqual(self.get("/off/page.html?x=1"), "gzip")
        self.assertEqual(self.get("/on/page.html"), "gzip")
        self.assertIsNone(self.get("/on/page.html?x=1", vary=False))

    def test_both_off(self):
        """The README's advice for secret pages: one of the two alone is not enough."""
        self.start(
            """
            gzip on;
            autocompress on;
            location /gzip/ { ROOT gzip off; }
            location /autocompress/ { ROOT autocompress off; }
            location /both/ { ROOT gzip off; autocompress off; }
            """
        )
        self.assertEqual(self.get("/gzip/page.html"), "gzip")
        self.assertEqual(self.get("/autocompress/page.html"), "gzip")
        self.assertIsNone(self.get("/both/page.html", vary=False))

    def test_bypass(self):
        """nginx's own gzip, which is on in one location, does not step in."""
        self.start(
            """
            autocompress on;
            autocompress_bypass $arg_a $arg_b;
            location /on/ { ROOT }
            location /gzip/ { ROOT gzip on; }
            location /other/ { ROOT autocompress_bypass $arg_c; }
            location /not_on/ { ROOT gzip on; autocompress off; }
            """
        )
        for path in ("/on/page.html", "/gzip/page.html"):
            for arguments, coding in (
                ("", "gzip"),
                ("a=0", "gzip"),
                ("a=&b=0", "gzip"),
                ("c=1", "gzip"),
                ("a=1", None),
                ("a=0&b=x", None),
                ("b=00", None),
            ):
                with self.subTest(path=path, arguments=arguments):
                    self.assertEqual(self.get(f"{path}?{arguments}"), coding)
        self.assertIsNone(self.get("/on/page.html?a=1", DEFLATE))
        self.assertEqual(self.get("/other/page.html?a=1"), "gzip")
        self.assertIsNone(self.get("/other/page.html?c=1"))
        self.assertEqual(self.get("/not_on/page.html?a=1"), "gzip")

    def test_breach_guard(self):
        """It covers every coding."""
        self.start(
            """
            autocompress on;
            gzip_breach_guard on;
            location /on/ { ROOT }
            location /gzip/ { ROOT gzip on; }
            location /off/ { ROOT gzip_breach_guard off; }
            """
        )
        cookie = {**GZIP, "Cookie": "a=1"}
        for path in ("/on/page.html", "/gzip/page.html"):
            with self.subTest(path):
                self.assertIsNone(self.get(path, cookie))
                same = {**cookie, "Sec-Fetch-Site": "same-origin"}
                self.assertEqual(self.get(path, same), "gzip")
                self.assertEqual(self.get(path), "gzip")
                self.assertIsNone(self.get(path, cookie | DEFLATE))
                self.assertEqual(self.get(path, same | DEFLATE), "deflate")
        self.assertEqual(self.get("/off/page.html", cookie), "gzip")
        self.assertEqual(self.get("/off/page.html", cookie | DEFLATE), "deflate")


class Refused(unittest.TestCase):
    """What nginx says about a wrong directive when it starts."""

    def message(self, directives):
        """The error, or None if the configuration is good."""
        with tempfile.TemporaryDirectory(prefix="autocompress-refused-") as work:
            config = Path(work) / "nginx.conf"
            temp = "".join(
                f"{name}_temp_path {name};"
                for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
            )
            config.write_text(
                f"load_module {MODULE_SO}; pid nginx.pid; events {{}}\n"
                f"http {{ access_log off; {temp}\n{directives}\n}}\n"
            )
            result = subprocess.run(
                [NGINX_BIN, "-t", "-p", work, "-c", config, "-e", "stderr"],
                # What ci/run.sh knows as NGINX is a list of sockets for nginx.
                env={name: value for name, value in os.environ.items() if name != "NGINX"},
                capture_output=True,
                text=True,
                check=False,
            )
        if result.returncode == 0:
            return None
        # nginx looks for variables at the end, and then names no line.
        found = re.search(r"\[emerg\] (?:\d+#\d+: )?(.*?)(?: in \S+:3)?$", result.stderr, re.M)
        self.assertTrue(found, result.stderr)
        return found[1]

    def test_accepted(self):
        for directives in (
            "autocompress on;",
            "autocompress OFF;",
            "autocompress_codings gzip;",
            "autocompress_codings Deflate gzip;",
            "autocompress_codings zstd br gzip deflate;",
            "autocompress_types *;",
            "autocompress_types text/css text/plain;",
            "autocompress_min_length 0; autocompress_max_length 1g;",
            "autocompress_bypass $arg_a $http_x 1;",
            "autocompress_gzip_level 1;",
            "autocompress_gzip_level 9;",
            "autocompress_zstd_level -7; autocompress_br_level 0;",
            "autocompress_zstd_level 19; autocompress_br_level 11;",
            "autocompress_zstd_window 1k; autocompress_br_window 1k;",
            "autocompress_zstd_window 8m; autocompress_br_window 16m;",
            "autocompress_memory 1m;",
        ):
            with self.subTest(directives):
                self.assertIsNone(self.message(directives))

    def test_readme(self):
        """The examples of the README, without the lines that message() has itself."""
        blocks = re.findall(r"^```nginx\n(.*?)^```$", README.read_text(), re.MULTILINE | re.DOTALL)
        blocks = [re.sub(r"\s+", " ", block) for block in blocks if "autocompress" in block]
        examples = [block for block in blocks if "load_module" not in block]
        self.assertEqual(len(examples), 2)
        for example in examples:
            with self.subTest(example):
                self.assertIsNone(self.message(re.sub(r"^http \{(.*)\} $", r"\1", example)))

    def test_refused(self):
        level = 'in "autocompress_gzip_level", it must be 1 to 9'
        codings = 'in "autocompress_codings"'
        for directives, expected in (
            (
                "autocompress auto;",
                '"autocompress auto" is not available yet, use "autocompress on"',
            ),
            (
                "autocompress yes;",
                'invalid value "yes" in "autocompress", it must be "on" or "off"',
            ),
            ("autocompress on; autocompress on;", '"autocompress" directive is duplicate'),
            ("autocompress on off;", 'invalid number of arguments in "autocompress" directive'),
            ("autocompress_codings gzip gzip;", f'coding "gzip" {codings} is there twice'),
            ("autocompress_codings gzip GZIP;", f'coding "GZIP" {codings} is there twice'),
            (
                "autocompress_codings deflate gzip deflate;",
                f'coding "deflate" {codings} is there twice',
            ),
            ("autocompress_codings lz4;", f'coding "lz4" {codings} is unknown'),
            (
                "autocompress_codings gzip; autocompress_codings gzip;",
                '"autocompress_codings" directive is duplicate',
            ),
            ("autocompress_gzip_level 0;", f'invalid level "0" {level}'),
            ("autocompress_gzip_level 10;", f'invalid level "10" {level}'),
            ("autocompress_gzip_level x;", f'invalid level "x" {level}'),
            (
                "autocompress_zstd_level 20;",
                'invalid level "20" in "autocompress_zstd_level", it must be -7 to 19',
            ),
            (
                "autocompress_br_level -1;",
                'invalid level "-1" in "autocompress_br_level", it must be 0 to 11',
            ),
            (
                "autocompress_zstd_window 16m;",
                'invalid window "16m" in "autocompress_zstd_window", '
                "it must be a power of two from 1k to 8m",
            ),
            (
                "autocompress_br_window 3k;",
                'invalid window "3k" in "autocompress_br_window", '
                "it must be a power of two from 1k to 16m",
            ),
            (
                "autocompress_memory 1023k;",
                'invalid size "1023k" in "autocompress_memory", it must be 1m or more',
            ),
            (
                "autocompress_gzip_level 1 6;",
                '"autocompress_gzip_level" takes one level: a range is for "autocompress auto", '
                "which is not available yet",
            ),
            (
                "autocompress_gzip_level 1; autocompress_gzip_level 1;",
                '"autocompress_gzip_level" directive is duplicate',
            ),
            ("autocompress_min_length -1;", '"autocompress_min_length" directive invalid value'),
            ("autocompress_max_length x;", '"autocompress_max_length" directive invalid value'),
            ("autocompress_bypass $nope;", 'unknown "nope" variable'),
        ):
            with self.subTest(directives):
                self.assertEqual(self.message(directives), expected)


class Variables(Case):
    @classmethod
    def setUpClass(cls):
        routes = {"encoded": encoded, "digest": digest, "chunked": chunked}
        upstream = Upstream(routes, cls.addClassCleanup)
        cls.start(
            f"""
            location / {{ ROOT }}
            location /gzip/ {{ ROOT gzip on; }}
            location /on/ {{
                ROOT
                autocompress on;
                autocompress_bypass $arg_bypass;
                autocompress_max_length 7000;
                gzip_breach_guard on;
            }}
            location /up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; autocompress on; }}
            location = /on/500 {{ autocompress on; return 500; }}
            location /early/ {{ ROOT autocompress on; add_header X-Early $autocompress_coding; }}
            """
        )

    def compressed(self, path, coding, level, **options):
        facts = self.facts(path, **options)
        body = self.response.body
        self.assertEqual(self.response.headers["content-encoding"], coding)
        plain, packed = len(unpack(body, coding)), len(body)
        ratio = float(facts["ratio"])
        self.assertAlmostEqual(ratio, plain / packed, delta=0.011)
        self.assertEqual(facts["gzip_ratio"], facts["ratio"] if coding == "gzip" else "-")
        self.assertEqual(
            {name: facts[name] for name in ("coding", "level", "bytes_in", "bytes_out", "reason")},
            {
                "coding": coding,
                "level": str(level),
                "bytes_in": str(plain),
                "bytes_out": str(packed),
                "reason": "-",
            },
        )

    def test_compressed(self):
        for path in ("/on/page.html", "/gzip/page.html", "/up/chunked"):
            with self.subTest(path):
                self.compressed(path, "gzip", 2)
        self.compressed("/on/page.html", "deflate", 2, headers=DEFLATE)
        for coding, level in (("zstd", 3), ("br", 4)):
            self.compressed("/on/page.html", coding, level, headers={"Accept-Encoding": coding})
        # Asked for before there is an answer, and right in the log all the same.
        self.compressed("/early/page.html", "gzip", 2)
        self.assertNotIn("x-early", self.response.headers)

    def test_plain(self):
        cookie = {**GZIP, "Cookie": "a=1"}
        for path, headers, reason in (
            ("/page.html", GZIP, "off"),
            ("/on/500", GZIP, "status"),
            ("/up/encoded", GZIP, "header"),
            ("/up/digest", GZIP, "header"),
            ("/on/19.html", GZIP, "length"),
            ("/on/page.html", GZIP, None),
            ("/on/page.txt", GZIP, "type"),
            ("/on/page.html", {}, "client"),
            ("/on/page.html", {**GZIP, "Via": "1.1 proxy"}, "client"),
            ("/on/page.html?bypass=1", GZIP, "bypass"),
            ("/on/page.html", cookie, "guard"),
            ("/gzip/page.html", {}, "client"),
            ("/gzip/page.txt", GZIP, "type"),
        ):
            with self.subTest(path=path, headers=headers):
                facts = self.facts(path, headers)
                self.assertEqual(facts["reason"], reason or "-")
                if reason:
                    self.assertNotEqual(self.response.headers.get("content-encoding"), "gzip")
                    for name in ("coding", "level", "ratio", "bytes_in", "bytes_out"):
                        self.assertEqual(facts[name], "-", name)

    def test_head(self):
        """No body, so there is nothing to say about one."""
        facts = self.facts("/on/page.html", method="HEAD")
        self.assertEqual(self.response.headers["content-encoding"], "gzip")
        self.assertEqual({facts[name] for name in VARIABLES if name != "accept"}, {"-"})

    def test_accept(self):
        """In every location, and in one order."""
        for value, expected in (
            ("deflate, gzip;q=0.1, br, zstd", "zstd,br,gzip,deflate"),
            ("*;q=0.2, br;q=0", "zstd,gzip,deflate"),
            ("x-gzip", "gzip"),
            ("identity, compress", "-"),
        ):
            for path in ("/page.html", "/on/page.html"):
                with self.subTest(path=path, value=value):
                    facts = self.facts(path, {"Accept-Encoding": value})
                    self.assertEqual(facts["accept"], expected)
        self.assertEqual(self.facts("/on/page.html", {})["accept"], "-")


if __name__ == "__main__":
    unittest.main()
