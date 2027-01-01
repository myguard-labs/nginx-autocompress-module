"""autocompress on: which client gets which coding, the directives, and the variables."""

import collections
import gzip
import itertools
import json
import os
import random
import re
import signal
import subprocess
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from unittest import mock

from codings import decoder, unpack
from harness import (
    GZIP,
    MODULE_SO,
    NGINX_BIN,
    Nginx,
    Response,
    Upstream,
    connect,
    fetch,
    free_port,
    module_for,
    read_all,
    wait_for,
    web_root,
)
from test_coexist import config_test, load_order
from test_header import DEGRADATION, VERSION

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))
PACKED = gzip.compress(PAGE)
NOISE = random.Random(1).randbytes(100_000)
# A client without gzip: nginx's function with its other rules always says no to this header.
DEFLATE = {"Accept-Encoding": "deflate"}
README = Path(__file__).resolve().parents[2] / "README.md"
# Built by ci/tools/build-filter.sh replaced-value.
REPLACED_VALUE_SO = str(
    README.with_name(".build") / "replaced-value/ngx_http_replaced_value_filter_module.so"
)
VARIABLES = (
    "coding",
    "level",
    "step",
    "ratio",
    "bytes_in",
    "bytes_out",
    "reason",
    "cpu_budget",
    "accept",
)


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
        return pages | {f"{size}.html": PAGE[:size] for size in (19, 20, 99, 100, 255, 256, 1024)}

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

    def given_back(self, start):
        """Waits for a release since then that leaves nothing counted."""

        def left():
            log = "\n".join(self.nginx.module_log(start))
            return re.findall(r"other responses take (\d+)", log)[-1:]

        wait_for(lambda: left() == ["0"], "the memory")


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
            location /via_off/ {{ ROOT gzip_proxied off; }}
            location /via_no_etag/ {{ ROOT gzip_proxied no_etag; }}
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
        """Any, unless the site sets gzip_proxied itself, also to nginx's default "off"."""
        via = {**DEFLATE, "Via": "1.1 proxy"}
        password = {**via, "Authorization": "Basic dTpw", "Sec-Fetch-Site": "none"}
        for path, headers, expected in (
            ("/on/page.html", via, "deflate"),
            ("/via_off/page.html", via, None),
            # The page has one.
            ("/via_no_etag/page.html", via, None),
            # These look at the response, which is private.
            ("/up/page", via, "deflate"),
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
    """All four codings. The client's weights go first, and between codings of the same weight
    the cheapest one wins, or the first one of the site if they cost about the same. But of
    gzip and deflate at the same weight it is gzip, whatever the order."""

    ALL = ("zstd", "br", "gzip", "deflate")

    @classmethod
    def files(cls):
        return super().files() | {"large.html": PAGE * 200}

    @classmethod
    def setUpClass(cls):
        cls.start(
            """
            location /default/ { ROOT }
            location /all/ { ROOT autocompress_codings all; }
            location /reverse/ { ROOT autocompress_codings deflate gzip br zstd; }
            location /two/ { ROOT autocompress_codings br gzip; }
            location /smaller/ { ROOT autocompress_prefer smaller; }
            location /faster/ { ROOT autocompress_prefer faster; }
            location /set/ { ROOT autocompress_test level=-5 window=10; }
            location /set_br/ { ROOT autocompress_test level=2 window=10; }
            """
            + "".join(
                f"location /no-{coding}/ {{ ROOT autocompress_codings all -{coding}; }}"
                for coding in cls.ALL
            ),
            # A busy machine must not change the choice.
            "autocompress on; autocompress_test step=0;",
        )

    def check(self, value, **expected):
        for location, coding in expected.items():
            with self.subTest(value=value, location=location):
                path = f"/{location}/page.html"
                self.assertEqual(self.get(path, {"Accept-Encoding": value}), coding)

    def test_same_weight(self):
        """What costs least for this page, see src/choose.rs. The order changes near-ties."""
        self.check("gzip, deflate, br, zstd", default="zstd", all="zstd", reverse="gzip", two="br")
        self.check("*", default="zstd", all="zstd", reverse="gzip", two="br")
        self.check("identity, br, zstd", default="zstd", reverse="br", two="br")
        self.check("zstd;q=0.7, br;q=0.7", default="zstd", smaller="br", faster="zstd")

    def test_prefer(self):
        """More CPU time for fewer bytes, or the other way round."""
        sizes, levels = [], []
        for location in ("smaller", "default", "faster"):
            facts = self.facts(f"/{location}/large.html", {"Accept-Encoding": "zstd"})
            levels.append(int(facts["level"]))
            sizes.append(int(facts["bytes_out"]))
        self.assertEqual(levels, sorted(levels, reverse=True))
        self.assertGreater(levels[0], levels[-1])
        self.assertLess(sizes[0], sizes[-1])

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
            for location in ("default", "reverse"):
                path = f"/{location}/page.html"
                self.assertIn(self.get(path, {"Accept-Encoding": left}), others)
                self.assertIn(self.get(path, {"Accept-Encoding": f"{coding};q=0, *;q=0.1"}), others)

    def test_site_does_not_offer_it(self):
        self.check("zstd", two=None)
        self.check("zstd, gzip;q=0.1", two="gzip")
        self.check("zstd, gzip;q=0.1, identity;q=0.2", two=None)

    def test_all_and_each_exclusion(self):
        for coding in self.ALL:
            expected = {"default": coding, "all": coding}
            expected.update({f"no-{name}": None if name == coding else coding for name in self.ALL})
            self.check(coding, **expected)
        self.check("br;q=1, gzip;q=0.8", **{"no-br": "gzip"})
        self.check("br;q=1, gzip;q=0.8, identity;q=0.9", **{"no-br": None})

    def test_settings_reach_the_compressor(self):
        """The level in the log, the window in the first bytes of the body."""
        body = PAGE * 200
        for path, coding, level, window in (
            ("/default/large.html", "zstd", None, 19),
            ("/set/large.html", "zstd", "-5", 10),
            ("/default/large.html", "br", None, 19),
            ("/set_br/large.html", "br", "2", 10),
        ):
            with self.subTest(path=path, coding=coding):
                facts = self.facts(path, {"Accept-Encoding": coding})
                self.assertEqual(facts["coding"], coding)
                if level:
                    self.assertEqual(facts["level"], level)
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
            location /on/ { ROOT autocompress on; autocompress_test level=3; }
            location /gzip/ { ROOT gzip on; }
            location /ssi/ { ROOT gzip on; ssi on; }
            location /quiet/ {
                ROOT autocompress on; autocompress_test level=3; error_log quiet.log error;
            }
            location /loud/ {
                ROOT autocompress on; autocompress_test level=3; error_log loud.log warn;
            }
            """,
            # With the default of 60 s nginx can close the held response on a slow host while a
            # test still needs it, and then there is room again.
            "autocompress_memory 4m; send_timeout 1h;",
        )

    def test_the_report_names_the_memory(self):
        config = self.nginx.work / "nginx.conf"
        with mock.patch.dict(os.environ, {"AUTOCOMPRESS_REPORT": "1"}):
            report = config_test(self.nginx.work, config, "stderr", check=True).stdout
        words = {
            r["location"]: r["depends_on_request"] for r in map(json.loads, report.splitlines())
        }
        self.assertIn("memory", words["/on/"])
        self.assertNotIn("memory", words["/gzip/"])

    def test_plain_while_others_hold_it(self):
        sock = self.hold("/on/large.html", self.ZSTD)
        for _ in range(3):
            # Vary as always, or a cache would give the plain body to everybody.
            self.assertIsNone(self.get("/on/large.html", self.ZSTD, body=self.LARGE))
        facts = self.facts("/on/large.html", self.ZSTD)
        self.assertEqual((facts["reason"], facts["coding"]), ("memory", "-"))
        self.assertEqual(int(self.response.headers["content-length"]), len(self.LARGE))
        plain = self.response
        # Not a line for each of them.
        self.assertEqual(self.nginx.log_text().count(self.WARNING), 1)
        # There is room for less, and for another coding if the client likes that as much.
        self.assertEqual(self.get("/on/page.html", self.ZSTD), "zstd")
        both = {"Accept-Encoding": "gzip, zstd"}
        self.assertEqual(self.get("/on/large.html", both, body=self.LARGE), "gzip")
        self.assertEqual(self.facts("/on/large.html", both)["step"], "5")
        rather = {"Accept-Encoding": "gzip;q=0.9, zstd"}
        self.assertIsNone(self.get("/on/large.html", rather, body=self.LARGE))
        # HEAD needs no compressor.
        head = fetch(self.nginx.port, "/on/large.html", self.ZSTD, method="HEAD")
        self.assertEqual(head.headers["content-encoding"], "zstd")

        for method, full in (("GET", plain), ("HEAD", head)):
            with self.subTest(method=method):
                conditional = {**self.ZSTD, "If-None-Match": full.headers["etag"]}
                again = fetch(self.nginx.port, "/on/large.html", conditional, method=method)
                self.assertEqual((again.status, again.wire), (304, b""))
                for field in ("etag", "vary"):
                    self.assertEqual(again.headers[field], full.headers[field])

        start = len(self.nginx.module_log())
        self.assertTrue(unpack(Response(read_all(sock)).body, "zstd") == self.LARGE)
        for headers in (self.ZSTD, both):
            self.assertEqual(self.get("/on/large.html", headers, body=self.LARGE), "zstd")
        self.given_back(start)

    def test_log_without_warnings_leaves_the_line_to_another(self):
        """error_log can differ per location, but the quiet minute is the worker's."""
        self.hold("/on/large.html", self.ZSTD)
        self.assertEqual(self.facts("/quiet/large.html", self.ZSTD)["reason"], "memory")
        self.assertNotIn(self.WARNING, (self.nginx.work / "quiet.log").read_text())
        for _ in range(2):
            self.assertIsNone(self.get("/loud/large.html", self.ZSTD, body=self.LARGE))
        self.assertEqual((self.nginx.work / "loud.log").read_text().count(self.WARNING), 1)

    def test_client_that_leaves_gives_it_back(self):
        sock = self.hold("/on/large.html", self.ZSTD)
        start = len(self.nginx.module_log())
        sock.close()
        self.given_back(start)
        self.assertEqual(self.get("/on/large.html", self.ZSTD, body=self.LARGE), "zstd")

    def test_gzip_of_a_body_that_is_all_here(self):
        # SSI takes the length away and passes a small file on in one call. The level for a
        # small body is chosen there; without the length it began at 2.
        facts = self.facts("/ssi/256.html")
        self.assertEqual((facts["coding"], facts["level"]), ("gzip", "1"))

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


class CpuBudget(Case):
    """autocompress_cpu_budget, with a clock and a cost of the test's own.

    The budget of 10% has room for 100 ms, and every response counts for 10 ms: 10% of that."""

    CLIENT = {"Accept-Encoding": "gzip, br, zstd"}
    LARGE = PAGE * (2**20 // len(PAGE) + 1)
    WORK = "autocompress_test step=0 cpu=10000 clock=1000;"

    @classmethod
    def files(cls):
        return super().files() | {"large.html": cls.LARGE, "noise.html": Memory.LARGE}

    def setUp(self):
        self.other, self.off = free_port(), free_port()
        locations = f"""
            autocompress on;
            add_header X-Pid $pid;
            location /a/ {{ ROOT {self.WORK} }}
            location /b/ {{ ROOT {self.WORK} autocompress_bypass $arg_bypass; }}
        """
        log = "access_log LOG facts;"
        self.start(
            f"""
            {locations}
            location /soon/ {{ ROOT autocompress_test step=0 cpu=0 clock=1300; }}
            location /later/ {{ ROOT autocompress_test step=0 cpu=0 clock=1650; }}
            location /load/ {{ ROOT autocompress_test step=3 cpu=0 clock=1000; }}
            location /real/ {{ ROOT autocompress_test step=0 clock=1000; }}
            location /gzip/ {{ ROOT autocompress off; gzip on; }}
            """,
            f"""
            autocompress_cpu_budget 10%;
            # So that a held response is not closed on a slow host.
            send_timeout 1h;
            server {{ listen 127.0.0.1:{self.other}; {log} {locations} }}
            server {{
                listen 127.0.0.1:{self.off}; {log} {locations}
                autocompress_cpu_budget off;
                {" ".join(f"location /{n}/ {{ ROOT autocompress_test step={n}; }}" for n in range(6))}
            }}
            """,
        )

    @classmethod
    def start(cls, http, outer=""):
        # The servers in `outer` need what Case puts into the first one.
        root = web_root(cls.files(), cls.addClassCleanup)
        outer = outer.replace("ROOT", f"alias {root}/;").replace("LOG", f"{root}/access.log")
        with mock.patch(f"{__name__}.web_root", return_value=root):
            super().start(http, outer)

    def on(self, port, path, headers=None, **options):
        with mock.patch.object(self.nginx, "port", port):
            return self.facts(path, headers or self.CLIENT, **options)

    def seen(self, path, headers=None, **options):
        facts = self.on(self.nginx.port, path, headers, **options)
        return facts["step"], facts["cpu_budget"], facts["reason"]

    def fill(self, count=10):
        for _ in range(count):
            self.seen("/a/page.html")

    def test_each_threshold_and_the_recovery(self):
        for used in range(10):
            # Both locations use the same budget.
            facts = self.on(self.nginx.port, f"/{'ab'[used % 2]}/page.html")
            step = max(0, used - 4)
            with self.subTest(used=used):
                self.assertEqual(facts["step"], str(step))
                self.assertEqual(facts["cpu_budget"], "cheaper" if step else "-")
                # What the load would give at that step.
                same = self.on(self.off, f"/{step}/page.html")
                self.assertEqual((facts["coding"], facts["level"]), (same["coding"], same["level"]))
        for path in ("/a/page.html", "/b/page.html"):
            self.assertEqual(self.seen(path), ("-", "plain", "cpu-budget"))
            # With Vary, and the whole body.
            self.assertIsNone(self.get(path, self.CLIENT))
        self.assertEqual(self.seen("/soon/page.html"), ("3", "cheaper", "-"))
        self.assertEqual(self.seen("/later/page.html"), ("0", "-", "-"))

    def test_the_client_decides_what_is_acceptable(self):
        self.fill()
        # Without the plain body there is only the cheapest coding, and that counts too.
        strict = {"Accept-Encoding": "gzip, identity;q=0"}
        for _ in range(3):
            self.assertEqual(self.get("/a/page.html", strict), "gzip")
        self.assertEqual(self.seen("/a/page.html", strict), ("5", "cheaper", "-"))
        # The weights come first.
        ordered = {"Accept-Encoding": "br, zstd;q=0.9, gzip;q=0.8, *;q=0"}
        self.assertEqual(self.get("/a/page.html", ordered), "br")
        rather_plain = {"Accept-Encoding": "gzip;q=0.5, identity"}
        self.assertEqual(self.seen("/a/page.html", rather_plain), ("-", "-", "client"))
        self.assertEqual(self.seen("/b/page.html?bypass=1"), ("-", "-", "bypass"))

    def test_servers_do_not_share(self):
        self.fill()
        self.assertEqual(self.seen("/a/page.html")[1], "plain")
        for used in range(10):
            facts = self.on(self.other, "/a/page.html")
            self.assertEqual(facts["step"], str(max(0, used - 4)), used)
        self.assertEqual(self.on(self.other, "/a/page.html")["cpu_budget"], "plain")
        for _ in range(15):
            facts = self.on(self.off, "/a/page.html")
            self.assertEqual((facts["step"], facts["cpu_budget"]), ("0", "-"))

    def test_the_higher_step_counts(self):
        self.fill(6)
        self.assertEqual(self.seen("/load/page.html"), ("3", "-", "-"))
        self.fill(2)
        self.assertEqual(self.seen("/load/page.html"), ("4", "cheaper", "-"))

    def test_a_response_in_progress_keeps_its_coding(self):
        before = self.on(self.off, "/0/noise.html")
        # Does not fit in the sockets, so it is still open until it is read.
        sock = self.hold("/a/noise.html", {**self.CLIENT, "X-Id": "held"})
        self.fill()
        self.assertEqual(self.seen("/a/page.html")[1], "plain")
        self.assertNotIn("id=held", self.log.read_text(), "the response has ended already")
        response = Response(read_all(sock))
        self.assertEqual(response.headers["content-encoding"], before["coding"])
        self.assertTrue(unpack(response.body, before["coding"]) == Memory.LARGE, "another body")
        wait_for(lambda: "id=held" in self.log.read_text(), "the log line")
        line = re.search(r"^id=held (.*)", self.log.read_text(), re.MULTILINE)[1]
        facts = dict(re.findall(r"(\w+)=(\S+)", line))
        self.assertEqual((facts["step"], facts["cpu_budget"]), ("0", "-"))
        self.assertEqual(facts["level"], before["level"])

    def test_the_compressors_count(self):
        # The real cost, by a clock that stands still. HEAD compresses nothing.
        for _ in range(200):
            head = self.seen("/real/large.html", method="HEAD")
            self.assertEqual(head[1:], ("-", "-"))
        for _ in range(500):
            if self.seen("/real/large.html")[1] == "plain":
                break
        self.assertEqual(self.seen("/real/large.html")[1], "plain")
        # And now HEAD has the headers of the plain body.
        self.assertEqual(self.seen("/real/large.html", method="HEAD")[1], "plain")
        self.assertEqual(int(self.response.headers["content-length"]), len(self.LARGE))

    def test_the_real_cost_and_the_real_clock(self):
        # In both builds: the first has no directive of the tests at all. 1% has room for 10 ms.
        for directive in ("", "autocompress_test step=0;"):
            with self.subTest(directive=directive):
                self.start(
                    f"location /a/ {{ ROOT autocompress on; {directive} }}",
                    "autocompress_cpu_budget 1%;",
                )
                # HEAD compresses nothing, so it shows the budget and does not use it.
                self.assertEqual(self.seen("/a/large.html", GZIP, method="HEAD")[1:], ("-", "-"))
                for _ in range(500):
                    if self.seen("/a/large.html", GZIP)[1] == "plain":
                        break
                else:
                    self.fail("the compressors did not fill the budget")
                # Only time empties it. Then a response is compressed again.
                wait_for(
                    lambda: self.seen("/a/large.html", GZIP, method="HEAD")[1] == "-",
                    "the budget to recover",
                )
                self.assertEqual(self.get("/a/page.html"), "gzip")

    def test_the_lightest_plan_counts(self):
        # As in Memory: beside the held response there is only room for gzip at step 5.
        self.start(
            "location /a/ { ROOT autocompress on;"
            " autocompress_test step=0 level=3 cpu=10000 clock=1000; }",
            "autocompress_memory 4m; send_timeout 1h; autocompress_cpu_budget 10%;",
        )
        self.hold("/a/noise.html", {"Accept-Encoding": "zstd"})
        for used in range(1, 10):
            facts = self.on(self.nginx.port, "/a/noise.html")
            with self.subTest(used=used):
                self.assertEqual((facts["coding"], facts["step"]), ("gzip", "5"))
                self.assertEqual(facts["cpu_budget"], "cheaper" if used > 4 else "-")
        self.assertEqual(self.seen("/a/noise.html"), ("-", "plain", "cpu-budget"))

    def test_each_worker_has_its_own_and_a_reload_starts_again(self):
        self.fill()
        self.assertEqual(self.seen("/a/page.html")[1], "plain")
        old = self.nginx.workers()
        config = self.nginx.work / "nginx.conf"
        text = config.read_text()
        for before, after in (
            ("worker_processes 1;", "worker_processes 2;"),
            (
                f"listen 127.0.0.1:{self.nginx.port} ;",
                f"listen 127.0.0.1:{self.nginx.port} reuseport;",
            ),
        ):
            self.assertIn(before, text)
            text = text.replace(before, after)
        config.write_text(text)
        self.nginx.process.send_signal(signal.SIGHUP)
        wait_for(
            lambda: len(new := self.nginx.workers()) == 2 and not set(new) & set(old),
            "the new workers",
        )
        used = collections.Counter()
        for _ in range(40):
            facts = self.on(self.nginx.port, "/a/page.html")
            pid = self.response.headers["x-pid"]
            expected = "-" if used[pid] >= 10 else str(max(0, used[pid] - 4))
            self.assertEqual(facts["step"], expected, used)
            used[pid] += 1
        self.assertEqual(len(used), 2, used)

    def test_the_report_says_where_it_holds(self):
        config = self.nginx.work / "nginx.conf"
        with mock.patch.dict(os.environ, {"AUTOCOMPRESS_REPORT": "1"}):
            report = config_test(self.nginx.work, config, "stderr", check=True).stdout
        found = [
            (r["location"], "cpu-budget" in r["depends_on_request"])
            for r in map(json.loads, report.splitlines())
            if r["location"] in ("/a/", "/gzip/")
        ]
        # The servers in the order of the file: that of the http block, off, and the first one.
        self.assertEqual(found, [("/a/", True), ("/a/", False), ("/a/", True), ("/gzip/", False)])


class UpstreamHint(Case):
    """autocompress_upstream_hint: what a trusted upstream asks for one response."""

    CLIENT = {"Accept-Encoding": "gzip, br, zstd"}
    NAME = "X-Autocompress-Hint"
    # What the upstream says on /<location>/<key>.
    SAYS = {
        "none": [],
        "low": [(NAME, "low-latency")],
        "bypass": [("x-AUTOCOMPRESS-hint", "ByPass")],
        "other": [(NAME, "bypass, low-latency")],
        "longer": [(NAME, "bypassed")],
        "empty": [(NAME, "")],
        "twice": [(NAME, "bypass"), (NAME, "bypass")],
        "both": [(NAME, "low-latency"), (NAME, "bypass")],
        "no-transform": [("Cache-Control", "no-transform"), (NAME, "bypass")],
        "old-name": [(NAME + "-Old", "bypass")],
    }
    MALFORMED = ("other", "longer", "empty", "twice", "both")
    LONG = PAGE * 4
    # A command of SSI that leaves nothing in the page: its filter passes an empty buffer on.
    SET = b'<!--# set var="a" value="b" -->'

    def say(self, request):
        headers = [
            ("Content-Type", "text/html"),
            ("Content-Length", str(len(PAGE))),
            ("ETag", '"v1"'),
            ("Cache-Control", "max-age=60"),
        ]
        if request.argument == "accel":
            headers.append(("X-Accel-Redirect", "/inside/page.html"))
            headers += self.SAYS["low"]
        else:
            headers += self.SAYS[request.argument.partition("?")[0]]
        request.send_response(200)
        for name, value in headers:
            request.send_header(name, value)
        request.end_headers()
        request.wfile.write(PAGE)

    def wait(self, request):
        """Sends a part of the body, and the end only when the client has seen some of it."""
        request.start(headers={"Transfer-Encoding": "chunked", **dict(self.SAYS["low"])})
        pieces = [self.LONG, self.SET] if request.argument == "set" else [self.LONG]
        # In one write, so nginx passes the end of the page and the command on together, in
        # two buffers.
        request.wfile.write(b"".join(b"%x\r\n%b\r\n" % (len(p), p) for p in pieces))
        self.waited.append(self.seen.wait(10))
        request.chunk(b"")

    def hints(self, request):
        """A 103 with the header, and then a page without it."""
        request.send_response_only(103)
        request.send_header("Link", "</style.css>; rel=preload")
        request.send_header(self.NAME, "bypass")
        request.end_headers()
        request.reply(PAGE)

    def setUp(self):
        self.seen, self.waited = threading.Event(), []
        self.upstream = Upstream(
            {"say": self.say, "wait": self.wait, "hints": self.hints}, self.addCleanup
        )
        up = f"proxy_pass http://127.0.0.1:{self.upstream.port}"
        cache = web_root({}, self.addCleanup)
        on = "autocompress_upstream_hint on;"
        self.start(
            f"""
            autocompress on;
            autocompress_test step=0;
            location /on/ {{ {on} {up}/say/; }}
            location /five/ {{ autocompress_test step=5; {up}/say/; }}
            location /off/ {{ {up}/say/; }}
            location /gzip/ {{ {on} autocompress off; gzip on; {up}/say/; }}
            location /none/ {{ {on} autocompress off; {up}/say/; }}
            location /guard/ {{ {on} autocompress_breach_guard on; {up}/say/; }}
            location /bypass/ {{ {on} autocompress_bypass $arg_plain; {up}/say/; }}
            location /head/ {{ {on} proxy_method GET; {up}/say/; }}
            location /cache/ {{
                {on}
                {up}/say/;
                proxy_cache pages;
                add_header X-Cache $upstream_cache_status;
            }}
            location /static/ {{ {on} ROOT add_header {self.NAME} bypass; }}
            location /added/ {{ {on} add_header {self.NAME} bypass; {up}/say/; }}
            location /inside/ {{ internal; {on} ROOT add_header {self.NAME} bypass; }}
            location /wait/ {{
                {on}
                gzip_http_version 1.0;
                proxy_buffer_size 4k;
                proxy_buffers 8 4k;
                {up}/wait/;
            }}
            location /ssi/ {{
                {on}
                ssi on;
                gzip_http_version 1.0;
                proxy_buffer_size 4k;
                proxy_buffers 8 4k;
                {up}/wait/;
            }}
            """,
            outer=f"proxy_cache_path {cache}/cache keys_zone=pages:1m;",
        )

    def ask(self, path, headers=None, hidden=True, **options):
        """The facts of the answer, whose body must be right. No header with a hint."""
        facts = self.facts(path, headers or self.CLIENT, **options)
        response = self.response
        self.assertEqual(response.status, 200)
        if options.get("method") != "HEAD":
            coding = response.headers.get("content-encoding")
            self.assertTrue(unpack(response.body, coding) == PAGE, "another body")
        if hidden:
            self.assertNotIn(self.NAME.lower(), response.headers)
        self.assertEqual(response.headers.get("vary"), "Accept-Encoding")
        return {name: facts[name] for name in ("coding", "level", "step", "reason")}

    def test_bypass(self):
        self.assertEqual(
            self.ask("/on/bypass"),
            {"coding": "-", "level": "-", "step": "-", "reason": "upstream-hint"},
        )
        self.assertNotIn("content-encoding", self.response.headers)

    def test_low_latency(self):
        ordinary = self.ask("/on/none")
        cheapest = self.ask("/five/none")
        self.assertEqual((ordinary["step"], cheapest["step"]), ("0", "5"))
        self.assertNotEqual(ordinary["level"], cheapest["level"])
        self.assertEqual(self.ask("/on/low"), cheapest)

    def test_low_latency_sends_what_it_has(self):
        up = f"proxy_pass http://127.0.0.1:{self.upstream.port}/wait/;"
        small = "proxy_buffer_size 4k; proxy_buffers 8 4k;"
        http = f"""
            autocompress on;
            gzip_http_version 1.0;
            location /wait/ {{ autocompress_upstream_hint on; {small} {up} }}
            location /ssi/ {{ ssi on; autocompress_upstream_hint on; {small} {up} }}
        """
        release = Nginx(http, self.root, self.addCleanup)
        for build, nginx in (("test-directive", self.nginx), ("release", release)):
            # With buffering on, nginx keeps the end of the page in a buffer that is not full.
            # The chunk after it, with the command, lets it go.
            for path, enough in (("/wait/", 4096), ("/ssi/set", len(self.LONG))):
                with self.subTest(build, path=path):
                    self.seen.clear()
                    self.waited.clear()
                    self.sends_what_it_has(nginx, path, enough)

    def sends_what_it_has(self, nginx, path, enough):
        with connect(nginx.port, path, GZIP, version="1.0") as sock:
            head = b""
            while b"\r\n\r\n" not in head:
                part = sock.recv(1)
                self.assertTrue(part, "the header ended before its blank line")
                head += part
            self.assertNotIn(self.NAME.lower().encode(), head.lower())
            stream, plain = decoder("gzip"), b""
            while len(plain) < enough:
                part = sock.recv(65536)
                self.assertTrue(part, "nothing before the end of the upstream")
                plain += stream.decompress(part)
            self.seen.set()
            plain += stream.decompress(read_all(sock))
        self.assertEqual(self.waited, [True], "the upstream gave up first")
        self.assertTrue(plain == self.LONG and stream.eof, "another body")

    def test_off_leaves_the_header(self):
        ordinary = self.ask("/on/none")
        for key, value in (("bypass", "ByPass"), ("low", "low-latency")):
            with self.subTest(key):
                self.assertEqual(self.ask(f"/off/{key}", hidden=False), ordinary)
                self.assertEqual(self.response.headers[self.NAME.lower()], value)

    def test_old_modes_only_take_the_header_out(self):
        ordinary = self.ask("/gzip/none")
        self.assertEqual(ordinary["coding"], "gzip")
        for key in ("bypass", "low"):
            with self.subTest(key):
                self.assertEqual(self.ask(f"/gzip/{key}"), ordinary)
        # And where nothing is compressed at all.
        response = fetch(self.nginx.port, "/none/bypass", self.CLIENT)
        self.assertEqual((response.status, response.body), (200, PAGE))
        self.assertNotIn("content-encoding", response.headers)
        self.assertNotIn(self.NAME.lower(), response.headers)

    def test_only_the_upstream_counts(self):
        ordinary = self.ask("/on/none")
        for path in ("/static/page.html", "/added/none", "/added/low", "/on/accel"):
            with self.subTest(path):
                self.assertEqual(self.ask(path), ordinary)

    def test_a_value_of_another_module(self):
        """The upstream has sent the header, but another module has changed its value or name."""
        up = f"proxy_pass http://127.0.0.1:{self.upstream.port}/say/;"
        on = "autocompress_upstream_hint on;"
        with load_order(REPLACED_VALUE_SO, MODULE_SO):
            self.start(
                f"""
                autocompress on;
                autocompress_test step=0;
                location /on/ {{ {on} {up} }}
                location /bypass/ {{ {on} replaced_value {self.NAME} bypass; {up} }}
                location /low/ {{ {on} replaced_value {self.NAME} low-latency; {up} }}
                location /off/ {{ replaced_value {self.NAME} bypass; {up} }}
                location /short/ {{ {on} shortened_value {self.NAME} bypass; {up} }}
                location /removed/ {{ {on} removed_value {self.NAME} low-latency; {up} }}
                location /short-off/ {{ shortened_value {self.NAME} bypass; {up} }}
                location /name/ {{ {on} shortened_name {self.NAME}-Old {self.NAME}; {up} }}
                location /name-off/ {{ shortened_name {self.NAME}-Old {self.NAME}; {up} }}
                """
            )
        ordinary = self.ask("/on/none")
        self.assertEqual(ordinary["reason"], "-")
        # With the filter loaded, the upstream's own value still counts.
        self.assertEqual(self.ask("/on/bypass")["reason"], "upstream-hint")
        self.assertNotEqual(self.ask("/on/low"), ordinary)
        # The filter does replace the value.
        self.assertEqual(self.ask("/off/low", hidden=False), ordinary)
        self.assertEqual(self.response.headers[self.NAME.lower()], "bypass")
        # Also if the new value reads the same as the upstream's.
        for path in ("/bypass/low", "/bypass/other", "/bypass/bypass", "/low/bypass", "/low/low"):
            with self.subTest(path):
                self.assertEqual(self.ask(path), ordinary)
        # A header that another module has taken out is no second one, and no hint itself.
        self.assertEqual(self.ask("/removed/both")["reason"], "upstream-hint")
        self.assertEqual(self.ask("/removed/low"), ordinary)
        # A hint that is only the beginning of what the upstream has sent does not count.
        for key in ("longer", "other"):
            with self.subTest(shortened=key):
                self.ask(f"/short-off/{key}", hidden=False)
                self.assertEqual(self.response.headers[self.NAME.lower()], "bypass")
                self.assertEqual(self.ask(f"/short/{key}"), ordinary)
        # Nor does another header of the upstream whose name was cut off to that of the hint.
        self.ask("/name-off/old-name", hidden=False)
        self.assertEqual(self.response.headers[self.NAME.lower()], "bypass")
        self.assertEqual(self.ask("/name/old-name"), ordinary)

    def test_malformed_and_doubled(self):
        ordinary = self.ask("/on/none")
        for key in self.MALFORMED:
            with self.subTest(key):
                self.assertEqual(self.ask(f"/on/{key}"), ordinary)

    def test_a_client_that_refuses_the_plain_body(self):
        strict = {"Accept-Encoding": "gzip, identity;q=0"}
        self.assertEqual(self.ask("/on/bypass", strict), self.ask("/on/none", strict))
        self.assertEqual(self.response.headers["content-encoding"], "gzip")

    def test_the_reasons_before_the_hint(self):
        for path, headers, reason in (
            ("/on/no-transform", {}, "header"),
            ("/guard/bypass", {"Cookie": "a=1", "Sec-Fetch-Site": "cross-site"}, "guard"),
            ("/bypass/bypass?plain=1", {}, "bypass"),
        ):
            with self.subTest(reason):
                facts = self.facts(path, {**self.CLIENT, **headers})
                self.assertEqual(facts["reason"], reason)
                self.assertNotIn(self.NAME.lower(), self.response.headers)

    def test_a_cache_of_nginx_answers_as_the_upstream(self):
        for key, reason in (("bypass", "upstream-hint"), ("low", "-")):
            with self.subTest(key):
                miss = self.ask(f"/cache/{key}")
                self.assertEqual(self.response.headers["x-cache"], "MISS")
                self.assertEqual(miss["reason"], reason)
                self.assertEqual(self.ask(f"/cache/{key}"), miss)
                self.assertEqual(self.response.headers["x-cache"], "HIT")

    def test_304_as_its_200(self):
        for key, etag in (("bypass", '"v1"'), ("none", 'W/"v1"')):
            with self.subTest(key):
                self.ask(f"/cache/{key}")
                self.assertEqual(self.response.headers["etag"], etag)
                headers = {**self.CLIENT, "If-None-Match": etag}
                response = fetch(self.nginx.port, f"/cache/{key}", headers)
                self.assertEqual(response.status, 304)
                self.assertEqual(response.headers["etag"], etag)
                self.assertEqual(response.headers["vary"], "Accept-Encoding")
                self.assertNotIn(self.NAME.lower(), response.headers)

    def test_head_as_get(self):
        for key in ("bypass", "low"):
            with self.subTest(key):
                get = self.ask(f"/head/{key}")
                coding = self.response.headers.get("content-encoding")
                head = self.ask(f"/head/{key}", method="HEAD")
                # nginx keeps no facts of a HEAD that would be compressed.
                if key == "bypass":
                    self.assertEqual(head, get)
                self.assertEqual(self.response.headers.get("content-encoding"), coding)
                self.assertEqual(self.response.wire, b"")

    def test_early_hints(self):
        up = f"proxy_pass http://127.0.0.1:{self.upstream.port}/hints/;"
        http = f"""
            autocompress on;
            early_hints 1;
            location / {{ autocompress_upstream_hint on; {up} }}
            location /off/ {{ {up} }}
        """
        # Angie names the nginx that it is made from too.
        if int(re.search(rb"nginx version: nginx/1\.(\d+)\.", VERSION)[1]) < 29:
            self.skipTest("this server has no early_hints")
        nginx = Nginx(http, self.root, self.addCleanup)
        response = fetch(nginx.port, "/", self.CLIENT)
        self.assertTrue(response.raw.startswith(b"HTTP/1.1 103 "), response.raw[:100])
        self.assertIn(b"</style.css>; rel=preload", response.raw)
        self.assertNotIn(self.NAME.lower().encode(), response.raw.lower())
        # Its "bypass" is no hint for the page after it.
        page = Response(response.wire)
        self.assertEqual(page.status, 200)
        coding = page.headers.get("content-encoding")
        self.assertIsNotNone(coding)
        self.assertTrue(unpack(page.body, coding) == PAGE, "another body")
        # Without the directive a 103 keeps the header.
        response = fetch(nginx.port, "/off/", self.CLIENT)
        early = response.raw.partition(b"\r\n\r\n")[0]
        self.assertTrue(early.startswith(b"HTTP/1.1 103 "), early[:100])
        self.assertIn(self.NAME.lower().encode() + b": bypass", early.lower())

    def test_the_report_names_the_hint(self):
        config = self.nginx.work / "nginx.conf"
        with mock.patch.dict(os.environ, {"AUTOCOMPRESS_REPORT": "1"}):
            report = config_test(self.nginx.work, config, "stderr", check=True).stdout
        words = {
            r["location"]: "upstream-hint" in r["depends_on_request"]
            for r in map(json.loads, report.splitlines())
        }
        self.assertEqual((words["/on/"], words["/off/"], words["/gzip/"]), (True, False, False))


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
            f"location /level{n}/ {{ ROOT autocompress_test level={n}; }}" for n in range(1, 10)
        )
        cls.start(
            f"""
            autocompress on;
            gzip_min_length 0;
            {levels}
            location /default/ {{ ROOT }}
            location /deflate_first/ {{ ROOT autocompress_codings deflate gzip; }}
            location /only_deflate/ {{ ROOT autocompress_codings deflate; }}
            location /only_gzip/ {{ ROOT autocompress_codings gzip; }}
            location /gzip_on/ {{ ROOT autocompress off; gzip on; }}
            location /small_window/ {{ ROOT autocompress_test window=10; }}
            location /small_buffers/ {{ ROOT autocompress_test gzip_buffers; gzip_buffers 2 1k; }}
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
    """What the gzip directives of the site do with "autocompress on", defaults and
    inheritance."""

    @classmethod
    def files(cls):
        return super().files() | {"large.html": PAGE * 40}

    def check_lengths(self, location, shortest):
        for size in (19, 20, 99, 100, 255, 256, 1024):
            with self.subTest(location=location, size=size):
                wanted = size >= shortest
                coding = self.get(f"{location}/{size}.html", body=PAGE[:size], vary=wanted)
                self.assertEqual(coding, "gzip" if wanted else None)

    def check_types(self, location, *types):
        for suffix in ("html", "txt", "bin"):
            with self.subTest(location=location, type=suffix):
                wanted = suffix in types
                coding = self.get(f"{location}/page.{suffix}", vary=wanted)
                self.assertEqual(coding, "gzip" if wanted else None)

    def test_gzip_directives_that_count(self):
        """Those that say which responses, also with a value that is nginx's default."""
        self.start(
            """
            location /default/ { ROOT }
            location /same/ { ROOT gzip_min_length 20; gzip_types text/html; }
            location /longer/ { ROOT gzip_min_length 1000; }
            location /shorter/ { ROOT gzip_min_length 100; }
            location /all/ { ROOT gzip_min_length 0; gzip_types *; }
            location /added/ {
                ROOT
                gzip_types application/octet-stream;
                location /added/inner/ { ROOT }
            }
            location /gzip/ { ROOT autocompress off; gzip on; }
            """,
            "autocompress on;",
        )
        for location, shortest, types in (
            ("/default", 256, ("html", "txt")),
            ("/same", 20, ("html", "txt")),
            ("/longer", 1000, ("html", "txt")),
            ("/shorter", 100, ("html", "txt")),
            ("/all", 0, ("html", "txt", "bin")),
            ("/added", 256, ("html", "txt", "bin")),
            ("/added/inner", 256, ("html", "txt", "bin")),
            # None of ours for "gzip on".
            ("/gzip", 20, ("html",)),
        ):
            self.check_lengths(location, shortest)
            self.check_types(location, *types)

    def test_the_level_stays_within_the_reservation(self):
        """A body of which the length comes only with its end gets the level for that length,
        unless this takes more memory than the response counts for: zstd's level 5 for a body
        of this size takes twice as much as level 3, which any length gets."""
        self.start(
            """
            location /known/ { ROOT }
            location /late/ { ROOT ssi on; output_buffers 1 512k; }
            """,
            "autocompress on; autocompress_test step=1;",
        )
        for path, level in (
            ("/known/large.html", 5),
            ("/late/large.html", 3),
            ("/known/page.html", 5),
            ("/late/page.html", 5),
        ):
            with self.subTest(path):
                facts = self.facts(path, {"Accept-Encoding": "zstd"})
                self.assertEqual((facts["coding"], facts["level"]), ("zstd", str(level)))

    def test_the_level_stays_if_the_one_for_a_late_length_takes_more(self):
        """As above without a load: "zstd on" asks for level 19, and the worker has little
        room. A body of which the length is known from the start gets the highest level that
        fits for it. One of which the length comes with its end began with the level that fits
        any length, and keeps it: level 19 takes more for this body than it counts for."""
        self.start(
            """
            location /known/ { ROOT }
            location /late/ { ROOT ssi on; output_buffers 1 512k; }
            """,
            "zstd on; zstd_comp_level 19; autocompress_memory 4m;",
        )
        for path, level in (
            ("/known/large.html", 10),
            ("/late/large.html", 4),
            ("/known/page.html", 19),
            ("/late/page.html", 19),
        ):
            with self.subTest(path):
                facts = self.facts(path, {"Accept-Encoding": "zstd"})
                self.assertEqual((facts["coding"], facts["level"]), ("zstd", str(level)))

    def test_gzip_directives_that_tune(self):
        """They change nothing: neither the bytes nor the compressor."""
        self.start(
            """
            location /default/ { ROOT }
            location /tuned/ {
                ROOT
                gzip on;
                gzip_comp_level 9;
                gzip_window 1k;
                gzip_hash 1k;
                gzip_buffers 2 1k;
                gzip_no_buffer on;
                postpone_gzipping 1000;
                gzip_vary off;
            }
            """,
            "autocompress on; autocompress_test step=0;",
        )
        for value in ("gzip", "deflate", "br", "zstd", "gzip, br, zstd"):
            headers = {"Accept-Encoding": value}
            bodies, levels, buffers = [], [], []
            for location in ("default", "tuned"):
                start = len(self.nginx.module_log())
                self.assertIsNotNone(self.get(f"/{location}/page.html", headers))
                bodies.append(self.response.body)
                buffers.append(self.nginx.output_buffers(start))
                levels.append(self.facts(f"/{location}/page.html", headers)["level"])
            with self.subTest(value):
                self.assertEqual(levels[0], levels[1])
                self.assertEqual(buffers[0], buffers[1])
                self.assertTrue(bodies[0] == bodies[1])

    def test_inheritance(self):
        """Every directive from the http block, the server, a location and one in it."""
        self.start(
            """
            autocompress_codings br gzip;
            location /server/ { ROOT }
            location /outer/ {
                ROOT
                autocompress_codings gzip;
                autocompress_bypass $arg_outer;
                autocompress_breach_guard on;
                location /outer/inner/ { ROOT }
                location /outer/own/ {
                    ROOT
                    autocompress_codings br;
                    autocompress_bypass $arg_own;
                    autocompress_prefer faster;
                    autocompress_breach_guard off;
                }
                location /outer/smaller/ {
                    ROOT
                    autocompress_codings br;
                    autocompress_prefer smaller;
                }
                location /outer/default/ {
                    ROOT
                    autocompress_codings br;
                    autocompress_prefer balanced;
                }
                location /outer/off/ {
                    ROOT
                    autocompress off;
                    location /outer/off/on/ { ROOT autocompress on; }
                }
            }
            """,
            """
            autocompress on;
            autocompress_codings zstd;
            autocompress_bypass $arg_http;
            autocompress_prefer smaller;
            autocompress_test step=0;
            autocompress_breach_guard off;
            """,
        )
        everything = {"Accept-Encoding": "zstd, br, gzip"}
        cookie = {**everything, "Cookie": "a=1"}
        for location, codings, bypass, guarded in (
            ("/server", ("br", "gzip"), "http", False),
            ("/outer", ("gzip",), "outer", True),
            ("/outer/inner", ("gzip",), "outer", True),
            ("/outer/own", ("br",), "own", False),
            ("/outer/off/on", ("gzip",), "outer", True),
        ):
            with self.subTest(location):
                self.assertIn(self.get(f"{location}/page.html", everything), codings)
                for name in ("http", "outer", "own"):
                    coding = self.get(f"{location}/page.html?{name}=1", everything)
                    self.assertEqual(coding is None, name == bypass)
                coding = self.get(f"{location}/page.html", cookie)
                self.assertEqual(coding is None, guarded)
        self.assertIsNone(self.get("/outer/off/page.html", vary=False))
        br = {"Accept-Encoding": "br"}
        above, smaller, default, faster = (
            int(self.facts(f"{location}/page.html", br)["level"])
            for location in ("/server", "/outer/smaller", "/outer/default", "/outer/own")
        )
        self.assertEqual(above, smaller)
        self.assertGreater(smaller, default)
        self.assertGreater(default, faster)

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

    def test_off(self):
        """The README's advice for secret pages: "gzip off" is enough, "autocompress off" is
        not, because it only hands the page back to "gzip on"."""
        self.start(
            """
            gzip on;
            autocompress on;
            location /gzip/ { ROOT gzip off; }
            location /autocompress/ { ROOT autocompress off; }
            """
        )
        self.assertIsNone(self.get("/gzip/page.html", vary=False))
        self.assertEqual(self.facts("/gzip/page.html")["reason"], "off")
        self.assertEqual(self.get("/autocompress/page.html"), "gzip")
        self.assertEqual(self.facts("/autocompress/page.html")["step"], "-")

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
        """It covers every coding, and it is on without a directive."""
        self.start(
            """
            autocompress on;
            location /on/ { ROOT }
            location /gzip/ { ROOT gzip on; }
            location /off/ { ROOT autocompress_breach_guard off; }
            location /only_gzip/ { ROOT autocompress off; gzip on; }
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
        self.assertEqual(self.get("/only_gzip/page.html", cookie), "gzip")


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
                f"load_module {module_for(directives)}; pid nginx.pid; events {{}}\n"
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
            "autocompress_codings ALL -br -DCZ;",
            "autocompress_codings all -zstd -br -gzip -deflate -dcz;",
            "autocompress_codings zstd -dcz;",
            "autocompress_codings -dcz ZsTd;",
            "autocompress_codings dcz;",
            "autocompress_codings zstd dcz;",
            "autocompress_codings dcb;",
            "autocompress_codings DCB br;",
            "autocompress_codings all -DCB;",
            "autocompress_codings zstd dcb -dcz;",
            "autocompress_codings all -zstd -br -gzip -deflate -dcz -dcb;",
            "autocompress_prefer smaller;",
            "autocompress_prefer Balanced;",
            "autocompress_prefer faster;",
            "autocompress_bypass $arg_a $http_x 1;",
            "autocompress_test step=5 level=-7 window=10 gzip_buffers;",
            "autocompress_memory 1m;",
            "autocompress_upstream_hint ON;",
            "server { autocompress_upstream_hint off; location / { autocompress_upstream_hint on; } }",
        ):
            with self.subTest(directives):
                self.assertIsNone(self.message(directives))

    def test_where_and_how_often(self):
        """The blocks that take a directive, and how often one of them does."""
        here = "directive is not allowed here"
        for directives, expected in (
            *(
                (
                    f"server {{ location / {{ if ($arg_x) {{ {line} }} }} }}",
                    f'"{line.split()[0]}" {here}',
                )
                for line in (
                    "autocompress_codings gzip;",
                    "autocompress_prefer faster;",
                    "autocompress_bypass $arg_a;",
                    "autocompress_memory 1m;",
                )
            ),
            ("server { autocompress_memory 1m; }", f'"autocompress_memory" {here}'),
            (
                "autocompress_memory 1m; autocompress_memory 2m;",
                '"autocompress_memory" directive is duplicate',
            ),
            (
                "autocompress_bypass;",
                'invalid number of arguments in "autocompress_bypass" directive',
            ),
            (
                "autocompress_breach_guard yes;",
                'invalid value "yes" in "autocompress_breach_guard" directive, '
                'it must be "on" or "off"',
            ),
            (
                "autocompress_breach_guard on; autocompress_breach_guard off;",
                '"autocompress_breach_guard" directive is duplicate',
            ),
            # The name that it had before.
            ("gzip_breach_guard on;", 'unknown directive "gzip_breach_guard"'),
        ):
            with self.subTest(directives):
                self.assertEqual(self.message(directives), expected)
        # The two that a location's "if" does take, asked in the same way.
        for directive in ("autocompress on;", "autocompress_breach_guard off;"):
            with self.subTest(directive):
                self.assertIsNone(
                    self.message(f"server {{ location / {{ if ($arg_x) {{ {directive} }} }} }}")
                )

    def test_readme(self):
        """Check the published gzip recipe, its adaptive settings, and logging."""
        blocks = re.findall(r"^```nginx\n(.*?)^```$", README.read_text(), re.MULTILINE | re.DOTALL)
        (gzip,) = [block for block in blocks if "load_module" in block and "gzip on;" in block]
        (adaptive,) = [
            block for block in blocks if block.startswith("http {") and "autocompress on;" in block
        ]
        (logging,) = [block for block in blocks if "log_format compression" in block]
        gzip = gzip.split("http {", 1)[1].rsplit("}", 1)[0]
        adaptive = adaptive.split("http {", 1)[1].rsplit("}", 1)[0]

        # The guide tells readers to configure gzip_proxied just once when merging the settings.
        self.assertEqual(gzip.count("gzip_proxied any;"), 1)
        self.assertEqual(adaptive.count("gzip_proxied any;"), 1)
        merged = gzip + adaptive.replace("gzip_proxied any;", "")
        for name, example in (("gzip", gzip), ("adaptive", merged), ("log", logging)):
            with self.subTest(name):
                self.assertIsNone(self.message(example))
        self.assertIn(
            'invalid value "onn"',
            self.message(merged.replace("autocompress on;", "autocompress onn;")),
        )

    def test_refused(self):
        codings = 'in "autocompress_codings"'
        for directives, expected in (
            (
                "autocompress auto;",
                'invalid value "auto" in "autocompress", it must be "on" or "off"',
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
            (
                "autocompress_prefer small;",
                'invalid value "small" in "autocompress_prefer", '
                'it must be "smaller", "balanced" or "faster"',
            ),
            (
                "autocompress_prefer faster; autocompress_prefer faster;",
                '"autocompress_prefer" directive is duplicate',
            ),
            ("autocompress_test step=6;", '"autocompress_test" knows no "step=6"'),
            (
                "autocompress_memory 1023k;",
                'invalid size "1023k" in "autocompress_memory", it must be 1m or more',
            ),
            *(
                (
                    f"autocompress_cpu_budget {value};",
                    f'invalid value "{value}" in "autocompress_cpu_budget", it must be "off" or '
                    "1% to 100% of a CPU, without a fraction",
                )
                for value in ("0%", "101%", "10", "1.5%", "+5%", "%", "4294967297%")
            ),
            (
                "autocompress_cpu_budget off; autocompress_cpu_budget 5%;",
                '"autocompress_cpu_budget" directive is duplicate',
            ),
            (
                "server { location / { autocompress_cpu_budget 5%; } }",
                '"autocompress_cpu_budget" directive is not allowed here',
            ),
            (
                "autocompress_upstream_hint maybe;",
                'invalid value "maybe" in "autocompress_upstream_hint" directive, it must be '
                '"on" or "off"',
            ),
            (
                "autocompress_upstream_hint on; autocompress_upstream_hint off;",
                '"autocompress_upstream_hint" directive is duplicate',
            ),
            ("autocompress_bypass $nope;", 'unknown "nope" variable'),
        ):
            with self.subTest(directives):
                self.assertEqual(self.message(directives), expected)

    def test_coding_switch_errors(self):
        for arguments, token, reason in (
            ("all -lz4", "-lz4", "is unknown"),
            ("all -", "-", "is unknown"),
            ("all -all", "-all", "is unknown"),
            ("all -br -BR", "-BR", "is there twice"),
            ("all -dcz -DCZ", "-DCZ", "is there twice"),
            ("dcz DCZ", "DCZ", "is there twice"),
            ("zstd -dcz -DCZ", "-DCZ", "is there twice"),
            ("all gzip", "gzip", 'must be an exclusion after "all"'),
            ("all -zstd zstd", "zstd", 'must be an exclusion after "all"'),
            ("all dcz", "dcz", 'must be an exclusion after "all"'),
            ("zstd all", "all", "must appear first and only once"),
            ("all all", "all", "must appear first and only once"),
            ("gzip -br", "-br", 'may be excluded only after "all"'),
            ("gzip -dcz", "-dcz", 'requires "zstd" in an allowlist'),
            ("-dcz", "-dcz", 'requires "zstd" in an allowlist'),
            ("zstd dcz -dcz", "-dcz", 'conflicts with "dcz"'),
            ("dcb DCB", "DCB", "is there twice"),
            ("all -dcb -DCB", "-DCB", "is there twice"),
            ("all dcb", "dcb", 'must be an exclusion after "all"'),
            ("gzip -dcb", "-dcb", 'may be excluded only after "all"'),
            ("-dcb", "-dcb", 'may be excluded only after "all"'),
        ):
            with self.subTest(arguments):
                self.assertEqual(
                    self.message(f"autocompress_codings {arguments};"),
                    f'coding "{token}" in "autocompress_codings" {reason}',
                )
        for arguments in ("all", "dcz", "dcb", "all -zstd -br -gzip -deflate -dcz -dcb"):
            with self.subTest(arguments):
                self.assertEqual(
                    self.message(f"autocompress_codings {arguments}; autocompress_codings gzip;"),
                    '"autocompress_codings" directive is duplicate',
                )

    def test_the_directive_of_the_tests_is_not_for_users(self):
        """Fails if the module that people build has it."""
        name = "autocompress_test"
        # A control: the same way of asking, with a directive that everybody has.
        self.assertIsNone(self.message('server { set $x ""; }'))
        # In a file of its own, or module_for() would see it and take the other module.
        with tempfile.NamedTemporaryFile("w", suffix=".conf") as file:
            file.write(f"{name} step=1;")
            file.flush()
            message = self.message(f"include {file.name};")
        self.assertRegex(message, f'^unknown directive "{name}"')

    def test_test_module_selection(self):
        release = Path(MODULE_SO)
        testing = release.parent / "testing" / release.name
        for config in (
            "# autocompress_test step=1;\ngzip on;",
            'set $value "text; autocompress_test step=1;";',
            "set $value ${arg_name}-autocompress_test;",
            "server { location / { set $value marker}autocompress_test; } }",
        ):
            with self.subTest(config):
                self.assertEqual(Path(module_for(config)), release)
        for config in (
            "gzip on; autocompress_test step=1;",
            "location / { # A test fixture\n autocompress_test step=1; }",
            "server {} autocompress_test step=1;",
            "add_header X-A don't; autocompress_test step=1; add_header X-B won't;",
            '"autocompress_test" step=1;',
        ):
            with self.subTest(config):
                self.assertEqual(Path(module_for(config)), testing)


class CacheVariants(unittest.TestCase):
    """One object in a proxy_cache serves clients of every kind, on the miss and on each hit."""

    CODINGS = ("gzip", "br", "zstd", "deflate", None)

    @classmethod
    def setUpClass(cls):
        cls.asked = []
        cls.stored = gzip.compress(PAGE, mtime=0)

        def page(request):
            cls.asked.append(request.path)
            # nginx gives a hit its ranges only where the upstream offered them.
            headers = {"ETag": '"v1"', "Cache-Control": "max-age=600", "Accept-Ranges": "bytes"}
            if request.argument.startswith("encoded"):
                request.reply(cls.stored, headers | {"Content-Encoding": "gzip"})
            else:
                request.reply(PAGE, headers)

        root = web_root({}, cls.addClassCleanup)
        upstream = Upstream({"page": page}, cls.addClassCleanup)
        cls.nginx = Nginx(
            f"""
            autocompress on;
            location / {{
                proxy_pass http://127.0.0.1:{upstream.port};
                proxy_cache pages;
                proxy_cache_key $uri;
                autocompress_bypass $arg_plain;
                add_header X-Cache $upstream_cache_status;
            }}
            """,
            root,
            cls.addClassCleanup,
            outer=f"proxy_cache_path {root}/cache keys_zone=pages:1m;",
        )

    def fetch(self, path, coding, **more):
        headers = {"Accept-Encoding": coding} if coding else {}
        return fetch(self.nginx.port, path, headers | more.pop("headers", {}), **more)

    def test_every_coding_and_range_from_one_object(self):
        """A compressed answer has no ranges, a plain one from the same object has."""
        before = len(self.asked)
        first = True
        for coding in (*self.CODINGS, *reversed(self.CODINGS)):
            with self.subTest(coding=coding, first=first):
                response = self.fetch("/page/plain", coding, headers={"Range": "bytes=5-14"})
                self.assertEqual(response.headers["x-cache"], "MISS" if first else "HIT")
                self.assertEqual(response.headers.get("content-encoding"), coding)
                self.assertIn("Accept-Encoding", response.headers["vary"])
                if coding:
                    self.assertEqual(response.status, 200)
                    self.assertNotIn("content-range", response.headers)
                    self.assertNotIn("accept-ranges", response.headers)
                    self.assertEqual(response.headers["etag"], 'W/"v1"')
                    self.assertEqual(unpack(response.body, coding), PAGE)
                    head = self.fetch("/page/plain", coding, method="HEAD")
                    self.assertEqual(head.wire, b"")
                    self.assertEqual(head.headers["content-encoding"], coding)
                    self.assertEqual(head.headers["etag"], 'W/"v1"')
                    # The bypass is for this request, not for the object.
                    skipped = self.fetch("/page/plain?plain=1", coding)
                    self.assertEqual(skipped.headers["x-cache"], "HIT")
                    self.assertNotIn("content-encoding", skipped.headers)
                    self.assertEqual(skipped.body, PAGE)
                else:
                    self.assertEqual(response.status, 206)
                    self.assertEqual(response.headers["content-range"], f"bytes 5-14/{len(PAGE)}")
                    self.assertEqual(response.headers["etag"], '"v1"')
                    self.assertEqual(response.body, PAGE[5:15])
            first = False
        self.assertEqual(self.asked[before:], ["/page/plain"])

    def test_a_stored_coding_is_never_changed(self):
        """What the upstream encoded goes on as it is, also to a client of another coding."""
        before = len(self.asked)
        for number, coding in enumerate(("br", "zstd", "deflate", "gzip", None, "br")):
            with self.subTest(number=number, coding=coding):
                response = self.fetch("/page/encoded", coding)
                self.assertEqual(response.headers["x-cache"], "HIT" if number else "MISS")
                self.assertEqual(response.headers["content-encoding"], "gzip")
                self.assertEqual(response.headers["etag"], '"v1"')
                self.assertEqual(response.body, self.stored)
                self.assertEqual(unpack(response.body, "gzip"), PAGE)
        self.assertEqual(self.asked[before:], ["/page/encoded"])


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
                gzip_disable Old;
            }}
            location /up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; autocompress on; }}
            location = /on/500 {{ autocompress on; return 500; }}
            location /early/ {{ ROOT autocompress on; add_header X-Early $autocompress_coding; }}
            """
        )

    def compressed(self, path, coding, automatic=True, **options):
        start = len(self.nginx.module_log())
        facts = self.facts(path, **options)
        body = self.response.body
        self.assertEqual(self.response.headers["content-encoding"], coding)
        plain, packed = len(unpack(body, coding)), len(body)
        ratio = float(facts["ratio"])
        self.assertAlmostEqual(ratio, plain / packed, delta=0.011)
        self.assertEqual(facts["gzip_ratio"], facts["ratio"] if coding == "gzip" else "-")
        # What the compressor says about itself.
        log = "\n".join(self.nginx.module_log(start))
        levels = re.findall(r"compressor \w+, level (\S+)", log)
        self.assertTrue(levels, log)
        level = levels[-1]
        self.assertRegex(facts["step"], "^[0-5]$" if automatic else "^-$")
        self.assertEqual(
            {name: facts[name] for name in ("coding", "level", "bytes_in", "bytes_out", "reason")},
            {
                "coding": coding,
                "level": level,
                "bytes_in": str(plain),
                "bytes_out": str(packed),
                "reason": "-",
            },
        )

    def test_compressed(self):
        for path in ("/on/page.html", "/up/chunked"):
            with self.subTest(path):
                self.compressed(path, "gzip")
        self.compressed("/gzip/page.html", "gzip", automatic=False)
        for coding in ("deflate", "zstd", "br"):
            self.compressed("/on/page.html", coding, headers={"Accept-Encoding": coding})
        # Asked for before there is an answer, and right in the log all the same.
        self.compressed("/early/page.html", "gzip")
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
            ("/on/page.bin", GZIP, "type"),
            ("/on/page.html", {}, "client"),
            ("/on/page.html", {**GZIP, "User-Agent": "Old"}, "client"),
            ("/gzip/page.html", {**GZIP, "Via": "1.1 proxy"}, "client"),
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
                    for name in ("coding", "level", "step", "ratio", "bytes_in", "bytes_out"):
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
