"""Next to stock gzip, the text filters, zstd and brotli, gunzip and the log."""

import gzip
import json
import os
import re
import signal
import subprocess
import unittest
from contextlib import contextmanager, suppress
from pathlib import Path
from unittest import mock

import harness
from harness import GZIP, Nginx, Upstream, fetch, gunzip, wait_for, web_root
from test_breach_guard import readme_example

BOTH = {"Accept-Encoding": "gzip, zstd"}
# Built by ci/tools/build-filter.sh zstd.
ZSTD_SO = os.environ.get("ZSTD_SO") or str(
    Path(__file__).resolve().parents[2] / ".build/zstd/ngx_http_zstd_filter_module.so"
)
LINES = b"".join(b"<p>line %d</p>\n" % n for n in range(4000))
SSI = b'<!--# echo var="arg_word" -->\n<!--# include virtual="/part.html" -->\n' + LINES
PART = b"<b>included</b>\n"
# Built by ci/tools/build-filter.sh brotli.
BROTLI_SO = os.environ.get("BROTLI_SO") or str(
    Path(__file__).resolve().parents[2] / ".build/brotli/ngx_http_brotli_filter_module.so"
)
# Built by ci/tools/build-filter.sh incompatible.
INCOMPATIBLE_SO = str(
    Path(__file__).resolve().parents[2] / ".build/incompatible/ngx_http_zstd_filter_module.so"
)
# The static modules that come with the two filters.
ZSTD_STATIC_SO, BROTLI_STATIC_SO = (
    str(Path(so).with_name(f"ngx_http_{name}_static_module.so"))
    for name, so in (("zstd", ZSTD_SO), ("brotli", BROTLI_SO))
)
MANY = 1 << 20


def encoded(request):
    request.reply(gzip.compress(LINES), {"Content-Encoding": "gzip"})


def encoded_other(request):
    """Like `encoded`, with a type that is not in gzip_types."""
    headers = {"Content-Encoding": "gzip", "Content-Type": "application/octet-stream"}
    request.reply(gzip.compress(LINES), headers)


def accel(request):
    request.reply(b"", {"X-Accel-Redirect": "/page.html"})


def unzstd(data):
    return subprocess.run(["zstd", "-dcq"], input=data, capture_output=True, check=True).stdout


def unbrotli(data):
    return subprocess.run(["brotli", "-dc"], input=data, capture_output=True, check=True).stdout


@contextmanager
def load_order(*modules):
    """The harness writes one load_module line; this makes it write several."""
    previous = harness.MODULE_SO
    harness.MODULE_SO = "; load_module ".join(modules)
    try:
        yield
    finally:
        harness.MODULE_SO = previous


def config_test(work, config, log, *, check=False):
    return subprocess.run(
        [harness.NGINX_BIN, "-t", "-p", work, "-c", config, "-e", log],
        env={name: value for name, value in os.environ.items() if name != "NGINX"},
        capture_output=True,
        text=True,
        timeout=10,
        check=check,
    )


class Case(unittest.TestCase):
    def once(self, response, encoding, status=200):
        """Exactly one Content-Encoding header, with this value."""
        self.assertEqual(response.status, status)
        head = response.raw.partition(b"\r\n\r\n")[0].lower()
        self.assertEqual(head.count(b"\r\ncontent-encoding:"), 1, head)
        self.assertEqual(response.headers["content-encoding"], encoding)

    def plain(self, response, body, varies, extra_vary=()):
        """Not compressed, with the expected Vary field lines."""
        self.assertEqual(response.status, 200)
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.body, body)
        # response.headers keeps only the last one.
        head = response.raw.partition(b"\r\n\r\n")[0].lower()
        lines = re.findall(rb"\r\nvary: *([^\r]*)", head)
        self.assertCountEqual(lines, [*extra_vary, *([b"accept-encoding"] if varies else [])], head)


class StockGzip(Case):
    """The same configuration with and without the module."""

    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": LINES}, cls.addClassCleanup)
        http = f"gzip on; location /off/ {{ alias {root}/; gzip off; }}"
        cls.module = Nginx(http, root, cls.addClassCleanup)
        cls.plain = Nginx(http, root, cls.addClassCleanup, module=False)

    def test_compressed_exactly_once_by_this_module(self):
        response = fetch(self.module.port, "/page.html", GZIP)
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), LINES)
        self.assertIn("compressor created, level 2", self.module.module_log())

    def test_without_the_module_nginx_compresses(self):
        response = fetch(self.plain.port, "/page.html", GZIP)
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), LINES)
        self.assertNotEqual(response.body, fetch(self.module.port, "/page.html", GZIP).body)

    def test_off(self):
        response = fetch(self.module.port, "/off/page.html", GZIP)
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.body, LINES)


class GzipStatic(Case):
    @classmethod
    def setUpClass(cls):
        packed = gzip.compress(PART)
        root = web_root(
            {
                "page.html": LINES,
                "packed.html": LINES,
                "packed.html.gz": packed,
                # Not a type of gzip_types.
                "packed.bin": LINES,
                "packed.bin.gz": packed,
            },
            cls.addClassCleanup,
        )
        cls.packed = packed
        http = f"""
            gzip on;
            location / {{ gzip_static on; }}
            location = /proxied.html {{ gzip_static on; gzip_proxied no_etag; alias {root}/page.html; }}
            location /off/ {{ gzip off; gzip_static on; alias {root}/; }}
        """
        cls.module = Nginx(http, root, cls.addClassCleanup)

    def test_packed_file_is_served_as_it_is(self):
        response = fetch(self.module.port, "/packed.html", GZIP)
        self.once(response, "gzip")
        self.assertEqual(response.body, self.packed)

    def test_client_without_gzip_is_told_that_it_depends(self):
        """gzip_static looks for the .gz file for this client too, for any type."""
        for name in ("packed.html", "packed.bin"):
            with self.subTest(name):
                self.plain(fetch(self.module.port, f"/{name}"), LINES, varies=True)

    def test_no_vary_without_gzip(self):
        for name in ("packed.html", "packed.bin"):
            with self.subTest(name):
                self.plain(fetch(self.module.port, f"/off/{name}"), LINES, varies=False)

    def test_without_packed_file_compressed_once(self):
        response = fetch(self.module.port, "/page.html", GZIP)
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), LINES)

    def test_keeps_the_decision_gzip_static_made(self):
        """gzip_static decides before there is an ETag; like stock gzip, do not ask again."""
        response = fetch(self.module.port, "/proxied.html", {**GZIP, "Via": "1.1 proxy"})
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), LINES)


class Redirects(Case):
    """The request starts over in another location, and is compressed there."""

    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": LINES}, cls.addClassCleanup)
        upstream = Upstream({"accel": accel}, cls.addClassCleanup)
        http = f"""
            gzip on;
            error_page 404 /page.html;
            location /up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}
        """
        cls.module = Nginx(http, root, cls.addClassCleanup)

    def compressed_once(self, path, status):
        start = len(self.module.module_log())
        response = fetch(self.module.port, path, GZIP)
        self.once(response, "gzip", status)
        self.assertEqual(gunzip(response.body), LINES)
        log = "\n".join(self.module.module_log(start))
        self.assertEqual(len(re.findall("compressor (?:created|reused)", log)), 1, log)

    def test_error_page(self):
        self.compressed_once("/missing", 404)

    def test_accel_redirect(self):
        self.compressed_once("/up/accel", 200)


class TextFilters(Case):
    """These rewrite the body, so they must get it before it is compressed."""

    @classmethod
    def setUpClass(cls):
        root = web_root(
            {
                "ssi.html": SSI,
                "part.html": PART,
                "sub.html": b"<i>NEEDLE</i>\n" + LINES + b"<i>NEEDLE</i>\n",
                "koi8.html": b"\xc1\xc2\n" * 4000,
            },
            cls.addClassCleanup,
        )
        http = """
            gzip on;
            location = /ssi.html { ssi on; }
            location = /sub.html { sub_filter NEEDLE thread; sub_filter_once off; }
            location = /koi8.html { source_charset koi8-r; charset utf-8; }
        """
        # charset_map belongs in the http block, outside the server block.
        table = "charset_map koi8-r utf-8 { C1 D0B0; C2 D0B1; }"
        cls.module = Nginx(http, root, cls.addClassCleanup, outer=table)

    def check(self, path, expected):
        response = fetch(self.module.port, path, GZIP)
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), expected)

    def test_ssi(self):
        self.check("/ssi.html?word=hello", b"hello\n" + PART + b"\n" + LINES)

    def test_sub_filter(self):
        self.check("/sub.html", b"<i>thread</i>\n" + LINES + b"<i>thread</i>\n")

    def test_charset(self):
        self.check("/koi8.html", "\u0430\u0431\n".encode() * 4000)


class Zstd(Case):
    """zstd wins for a client that takes both, whichever module loads first."""

    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": LINES}, cls.addClassCleanup)
        http = f"""
            zstd on;
            location /alone/ {{ alias {root}/; zstd off; }}
        """
        ours = harness.MODULE_SO
        cls.servers = {}
        for name, modules in (("zstd first", (ZSTD_SO, ours)), ("zstd last", (ours, ZSTD_SO))):
            with load_order(*modules):
                cls.servers[name] = Nginx(
                    http, root, cls.addClassCleanup, outer="gzip on; gzip_comp_level 3;"
                )

    def test_order_both_accepted(self):
        for name, server in self.servers.items():
            with self.subTest(name):
                response = fetch(server.port, "/page.html", BOTH)
                self.once(response, "zstd")
                self.assertEqual(unzstd(response.body), LINES)

    def test_order_gzip_only(self):
        for name, server in self.servers.items():
            with self.subTest(name):
                response = fetch(server.port, "/page.html", GZIP)
                self.once(response, "gzip")
                self.assertEqual(gunzip(response.body), LINES)
                alone = fetch(server.port, "/alone/page.html", GZIP)
                self.assertEqual(response.body, alone.body)
                self.assertIn("compressor created, level 3", server.module_log())


class Brotli(Case):
    """brotli wins for a client that takes both, whichever module loads first."""

    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": LINES}, cls.addClassCleanup)
        ours = harness.MODULE_SO
        orders = (("brotli first", (BROTLI_SO, ours)), ("brotli last", (ours, BROTLI_SO)))
        cls.servers = {}
        for name, modules in orders:
            with load_order(*modules):
                cls.servers[name] = Nginx("brotli on;", root, cls.addClassCleanup, outer="gzip on;")

    def test_compressed_once_by_the_client_s_choice(self):
        for name, server in self.servers.items():
            for accepted, encoding, unpack in (
                ("br", "br", unbrotli),
                ("gzip", "gzip", gunzip),
                ("br, gzip", "br", unbrotli),
                ("gzip, br", "br", unbrotli),
            ):
                with self.subTest(name, accepted=accepted):
                    response = fetch(server.port, "/page.html", {"Accept-Encoding": accepted})
                    self.once(response, encoding)
                    self.assertTrue(unpack(response.body) == LINES)


class DescriptorCompatibility(unittest.TestCase):
    def test_zstd_descriptor_compatibility(self):
        fixture = (
            Path(__file__).resolve().parents[2]
            / ".build/incompatible-order/ngx_http_zstd_filter_module.so"
        )
        work = web_root({}, self.addCleanup)
        config = work / "nginx.conf"
        temp = "".join(
            f"{name}_temp_path {name}; "
            for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
        )
        fixture_first = (fixture, harness.MODULE_SO)
        for modules, mode, status in (
            (fixture_first, "on", 0),
            (fixture_first[::-1], "on", 1),
            (fixture_first[::-1], "off", 0),
        ):
            with self.subTest(first=Path(modules[0]).name, mode=mode):
                load = "".join(f"load_module {module};\n" for module in modules)
                config.write_text(
                    f"{load} pid nginx.pid; events {{}}\n"
                    f"http {{ access_log off; {temp}\n"
                    f"server {{ autocompress {mode}; location / {{\n"
                    "zstd on; zstd_min_length; zstd_bypass_vary;\n"
                    "} } }\n"
                )
                check = config_test(work, config, "stderr")
                self.assertEqual(check.returncode, status, check.stderr)
                if status:
                    self.assertRegex(
                        check.stderr,
                        r"(?m)\[emerg\] (?:\d+#\d+: )?autocompress: cannot suppress "
                        r"ngx_http_zstd_filter_module in this configuration(?: in \S+:\d+)?$",
                    )


class TwoWorkerNginx(Nginx):
    def _config(self, *args):
        return super()._config(*args).replace("worker_processes 1;", "worker_processes 2;")


class ReportOwnership(unittest.TestCase):
    """What AUTOCOMPRESS_REPORT=1 nginx -t says of the standalone filters."""

    def report(self, modules, http, outer, files=None):
        """The server, and the records by location."""
        root = web_root(files or {"page.html": LINES}, self.addCleanup)
        with load_order(*modules):
            server = Nginx(http.format(root=root), root, self.addCleanup, outer=outer)
        with mock.patch.dict(os.environ, {"AUTOCOMPRESS_REPORT": "1"}):
            result = config_test(server.work, server.work / "nginx.conf", "stderr", check=True)
        return server, {r["location"]: r for r in map(json.loads, result.stdout.splitlines())}

    def test_owner_of_each_filter(self):
        http = """
            location /auto/ {{ autocompress on; alias {root}/; }}
            location /legacy/ {{ alias {root}/; }}
            location /off/ {{ gzip off; brotli off; zstd off; alias {root}/; }}
        """
        server, found = self.report(
            (ZSTD_SO, BROTLI_SO, harness.MODULE_SO), http, "gzip on; brotli on; zstd on;"
        )
        ours = {"gzip": "suppressed", "brotli": "suppressed", "zstd": "suppressed"}
        theirs = {"gzip": "replaced", "brotli": "active", "zstd": "active"}
        off = {"gzip": "off", "brotli": "off", "zstd": "off"}
        self.assertEqual(
            {location: r["filters"] for location, r in found.items()},
            {None: theirs, "/auto/": ours, "/legacy/": theirs, "/off/": off},
        )
        legacy = found["/legacy/"]
        self.assertEqual(legacy["codings"], ["gzip"])
        self.assertEqual(legacy["switches"]["brotli"], None)
        self.assertEqual(
            {name: legacy["excluded"][name] for name in ("dcz", "zstd", "br")},
            dict.fromkeys(("dcz", "zstd", "br"), "other-module"),
        )
        self.assertEqual(found["/auto/"]["codings"], ["zstd", "br", "gzip", "deflate"])
        for path, coding, served in (
            ("/legacy/", "br", "br"),
            ("/legacy/", "zstd", "zstd"),
            ("/off/", "br", None),
            ("/off/", "zstd", None),
        ):
            with self.subTest(path=path, coding=coding):
                response = fetch(server.port, f"{path}page.html", {"Accept-Encoding": coding})
                self.assertEqual(response.headers.get("content-encoding"), served)

    def test_filter_that_cannot_be_read(self):
        _, found = self.report((INCOMPATIBLE_SO, harness.MODULE_SO), "autocompress off;", "")
        self.assertEqual(
            found[None]["filters"], {"gzip": "off", "brotli": "absent", "zstd": "unrecognized"}
        )

    def test_owner_of_ready_made_files(self):
        """The first module with a static directive has it, and the report only knows ours."""
        frame = b"\x28\xb5\x2f\xfd\x20\x02\x11\x00\x00hi"
        files = {"page.html": LINES, "page.html.br": b"br", "page.html.zst": frame}
        http = """
            location / {{ root {root}; }}
            location /off/ {{ zstd_static off; brotli_static off; alias {root}/; }}
        """
        ours = harness.MODULE_SO
        theirs = (ZSTD_STATIC_SO, BROTLI_STATIC_SO)
        outer = "zstd_static on; zstd_static_dict_bypass on; brotli_static on;"
        on = {"gzip": "off", "br": "on", "zstd": "on", "dictionary_bypass": True}
        off = {**on, "br": "off", "zstd": "off"}
        other = {**on, "br": "other-module", "zstd": "other-module", "dictionary_bypass": None}
        for name, modules, wanted, words in (
            ("theirs first", (*theirs, ours), (other, other, other), []),
            ("ours first", (ours, *theirs), (on, on, off), ["accept-encoding"]),
            (
                "only zstd first",
                (ZSTD_STATIC_SO, ours, BROTLI_STATIC_SO),
                ({**other, "br": "on"}, {**other, "br": "on"}, {**other, "br": "off"}),
                ["accept-encoding"],
            ),
        ):
            with self.subTest(name):
                server, found = self.report(modules, http, outer, files)
                self.assertEqual(
                    {location: r["static"] for location, r in found.items()},
                    dict(zip((None, "/", "/off/"), wanted, strict=True)),
                )
                self.assertEqual(found["/"]["depends_on_request"], words)
                for path, served in (("/", True), ("/off/", False)):
                    for coding in ("br", "zstd"):
                        response = fetch(
                            server.port, f"{path}page.html", {"Accept-Encoding": coding}
                        )
                        self.assertEqual(
                            response.headers.get("content-encoding"), coding if served else None
                        )


class CompressionOwnership(Case):
    DECODERS = {"gzip": gunzip, "br": unbrotli, "zstd": unzstd}
    ENABLE = "gzip on; brotli on; zstd on;"
    CODECS = "gzip, br, zstd"
    FILTERS = (
        "ngx_http_gzip_filter_module",
        "ngx_http_brotli_filter_module",
        "ngx_http_zstd_filter_module",
    )
    SUPPRESSION_NOTICE = "dynamic compression is disabled where autocompress on applies"

    @classmethod
    def setUpClass(cls):
        cls.packed = gzip.compress(PART, mtime=0)
        root = web_root(
            {
                "page.html": LINES,
                "page.bin": LINES,
                "packed.html": LINES,
                "packed.html.gz": cls.packed,
            },
            cls.addClassCleanup,
        )
        cls.root = root
        upstream = Upstream({"encoded": encoded}, cls.addClassCleanup)
        http = f"""
            location /auto/ {{
                autocompress on;
                autocompress_bypass $arg_plain;
                alias {root}/;
                location /auto/inherited/ {{ alias {root}/; }}
                location /auto/legacy/ {{ autocompress off; alias {root}/; }}
                location /auto/gzip-off/ {{ gzip off; alias {root}/; }}
                location /auto/br-off/ {{ brotli off; alias {root}/; }}
                location /auto/zstd-off/ {{ zstd off; alias {root}/; }}
                location /auto/gzip-only/ {{
                    alias {root}/; autocompress_codings gzip;
                    location /auto/gzip-only/reset/ {{ alias {root}/; autocompress_codings all; }}
                }}
                location /auto/br-types/ {{ brotli_types application/octet-stream; alias {root}/; }}
                location /auto/zstd-limit/ {{ zstd_max_length 1k; alias {root}/; }}
                location /auto/zstd-bypass/ {{
                    zstd_bypass $http_x_skip;
                    zstd_bypass_vary X-Skip;
                    alias {root}/;
                }}
                location /auto/static/ {{ gzip_static on; alias {root}/; }}
                location /auto/up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}
                location /auto/gunzip/ {{
                    gunzip on;
                    proxy_pass http://127.0.0.1:{upstream.port}/;
                }}
            }}
            location /legacy/ {{ alias {root}/; }}
        """
        ours = harness.MODULE_SO
        cls.orders = ((ZSTD_SO, BROTLI_SO, ours), (ours, BROTLI_SO, ZSTD_SO))
        cls.servers = []
        for modules in cls.orders:
            with load_order(*modules):
                cls.servers.append(
                    TwoWorkerNginx(http, root, cls.addClassCleanup, outer=cls.ENABLE)
                )

    def compressed_by(self, server, path, accepted, expected, *, autocompress):
        start = len(server.module_log())
        response = fetch(server.port, path, {"Accept-Encoding": accepted})
        log = "\n".join(server.module_log(start))
        selected = len(re.findall(r"compressor (?:created|reused), level", log))
        self.assertEqual(selected, int(autocompress), f"unexpected filter owner for {expected}")
        self.once(response, expected)
        self.assertEqual(self.DECODERS[expected](response.body), LINES)

    def test_dynamic_filter_ownership(self):
        for modules, server in zip(self.orders, self.servers, strict=True):
            for scope in ("auto", "auto/inherited", "auto/legacy", "legacy"):
                adaptive = scope in ("auto", "auto/inherited")
                for coding in self.DECODERS:
                    with self.subTest(order=modules, scope=scope, coding=coding):
                        self.compressed_by(
                            server,
                            f"/{scope}/page.html",
                            coding,
                            coding,
                            autocompress=adaptive or coding == "gzip",
                        )

    def test_filters_stay_off_at_every_load(self):
        """Fails if a filter compresses at the lowest or the highest step of the load."""
        for step in (0, 5):
            # The build with autocompress_test must be the last module.
            with load_order(*self.orders[0]):
                nginx = Nginx(
                    f"autocompress on; autocompress_test step={step};",
                    self.root,
                    self.addCleanup,
                    outer=self.ENABLE,
                )
            for coding in self.DECODERS:
                with self.subTest(step=step, coding=coding):
                    self.compressed_by(nginx, "/page.html", coding, coding, autocompress=True)
            self.assert_suppression_notices(nginx, self.FILTERS)

    def test_suppression_in_special_locations(self):
        def plain(request):
            request.reply(LINES)

        upstream = Upstream({"named": plain, "limited": plain}, self.addCleanup)
        origin = f"http://127.0.0.1:{upstream.port}"
        with load_order(*self.orders[0]):
            nginx = Nginx(
                f"""
                autocompress_bypass $arg_plain;
                location = /page.html {{ if ($arg_auto) {{ autocompress on; }} }}
                location = /named/ {{ try_files /missing @automatic; }}
                location @automatic {{ autocompress on; proxy_pass {origin}; }}
                location = /limited/ {{
                    autocompress on;
                    deny all;
                    limit_except GET {{ allow all; }}
                    proxy_method GET;
                    proxy_pass {origin};
                }}
                """,
                self.root,
                self.addCleanup,
                outer=self.ENABLE,
            )
        self.assertEqual(fetch(nginx.port, "/limited/").status, 403)
        for coding in ("br", "zstd"):
            self.compressed_by(nginx, "/page.html", coding, coding, autocompress=False)
        for method, path in (
            ("GET", "/page.html?auto=1&plain=1"),
            ("GET", "/named/?plain=1"),
            ("POST", "/limited/?plain=1"),
        ):
            for coding in self.DECODERS:
                with self.subTest(method=method, path=path, coding=coding):
                    response = fetch(nginx.port, path, {"Accept-Encoding": coding}, method=method)
                    self.assertEqual(response.status, 200)
                    self.assertNotIn("content-encoding", response.headers)
                    self.assertEqual(response.body, LINES)

    def test_weights_bypasses_and_opt_outs(self):
        for modules, server in zip(self.orders, self.servers, strict=True):
            with self.subTest(order=modules):
                self.compressed_by(
                    server,
                    "/auto/page.html",
                    "br;q=0.1, zstd;q=0.2, gzip;q=1",
                    "gzip",
                    autocompress=True,
                )
                for path, accepted, varies in (
                    ("/auto/page.html?plain=1", self.CODECS, True),
                    ("/auto/page.html", "gzip;q=0, br;q=0, zstd;q=0", True),
                    ("/auto/gzip-off/page.html", self.CODECS, False),
                    ("/auto/br-off/page.html", "br", True),
                    ("/auto/zstd-off/page.html", "zstd", True),
                ):
                    with self.subTest(path=path, accepted=accepted):
                        start = len(server.module_log())
                        response = fetch(server.port, path, {"Accept-Encoding": accepted})
                        self.plain(response, LINES, varies)
                        self.assertNotRegex(
                            "\n".join(server.module_log(start)), r"compressor (?:created|reused)"
                        )

    def test_coding_switches_suppress_competing_filters(self):
        for modules, server in zip(self.orders, self.servers, strict=True):
            for coding in ("br", "zstd"):
                with self.subTest(order=modules, coding=coding):
                    path = "/auto/gzip-only/"
                    headers = {"Accept-Encoding": coding}
                    self.plain(fetch(server.port, f"{path}page.html", headers), LINES, varies=True)
                    self.compressed_by(
                        server, f"{path}reset/page.html", coding, coding, autocompress=True
                    )
            self.compressed_by(
                server, "/auto/gzip-only/page.html", "gzip", "gzip", autocompress=True
            )

    def test_static_and_upstream_encodings(self):
        for modules, server in zip(self.orders, self.servers, strict=True):
            with self.subTest(order=modules):
                start = len(server.module_log())
                response = fetch(server.port, "/auto/static/packed.html", GZIP)
                self.once(response, "gzip")
                self.assertEqual(response.body, self.packed)
                response = fetch(server.port, "/auto/up/encoded", {"Accept-Encoding": self.CODECS})
                self.once(response, "gzip")
                self.assertEqual(gunzip(response.body), LINES)
                self.plain(fetch(server.port, "/auto/gunzip/encoded"), LINES, varies=True)
                self.assertNotRegex(
                    "\n".join(server.module_log(start)), r"compressor (?:created|reused)"
                )

    def test_standalone_eligibility(self):
        for modules, server in zip(self.orders, self.servers, strict=True):
            with self.subTest(order=modules):
                self.compressed_by(server, "/auto/br-types/page.bin", "br", "br", autocompress=True)
                self.plain(
                    fetch(server.port, "/auto/zstd-limit/page.html", {"Accept-Encoding": "zstd"}),
                    LINES,
                    varies=True,
                )
                self.compressed_by(
                    server, "/auto/zstd-bypass/page.html", "zstd", "zstd", autocompress=True
                )
                self.plain(
                    fetch(
                        server.port,
                        "/auto/zstd-bypass/page.html",
                        {"Accept-Encoding": self.CODECS, "X-Skip": "1"},
                    ),
                    LINES,
                    varies=True,
                    extra_vary=(b"x-skip",),
                )

    def test_without_standalone_filters(self):
        nginx = Nginx("autocompress on;", self.root, self.addCleanup)
        for coding in self.DECODERS:
            with self.subTest(coding=coding):
                self.compressed_by(nginx, "/page.html", coding, coding, autocompress=True)
        self.assert_suppression_notices(nginx, ())

    def assert_suppression_notices(self, nginx, filters, *, start=0):
        log = nginx.log_text()[start:]
        # Match notice severity, master PID, module name and the exact message.
        notices = [line for line in log.splitlines() if self.SUPPRESSION_NOTICE in line]
        prefix = rf".* \[notice\] {nginx.process.pid}#\d+: autocompress: "
        pattern = re.compile(rf"{prefix}(\S+) {re.escape(self.SUPPRESSION_NOTICE)}$")
        self.assertCountEqual(
            [match[1] if (match := pattern.fullmatch(line)) else line for line in notices],
            filters,
            "unexpected suppression notices",
        )

    def test_suppression_notices_at_startup(self):
        for modules, nginx in zip(self.orders, self.servers, strict=True):
            with self.subTest(order=modules):
                wait_for(lambda nginx=nginx: len(nginx.workers()) == 2, "two startup workers")
                self.assert_suppression_notices(nginx, self.FILTERS)

    def test_only_suppressed_filters_are_logged(self):
        with load_order(*self.orders[0]):
            nginx = Nginx(
                f"""
                autocompress on;
                brotli off; zstd off;
                location /legacy/ {{
                    autocompress off;
                    brotli on; zstd on;
                    alias {self.root}/;
                }}
                """,
                self.root,
                self.addCleanup,
                outer="gzip on;",
            )
        for coding in ("br", "zstd"):
            with self.subTest(coding=coding):
                self.compressed_by(nginx, "/legacy/page.html", coding, coding, autocompress=False)
        self.assert_suppression_notices(nginx, (self.FILTERS[0],))

    def test_config_test_does_not_log_suppression(self):
        nginx = self.servers[0]
        config = nginx.work / "nginx.conf"
        test_config = nginx.work / "validate.conf"
        test_log = nginx.work / "validate.log"
        test_config.write_text(
            config.read_text()
            .replace(str(nginx.log), str(test_log))
            .replace("nginx.pid;", "validate.pid;")
        )
        result = config_test(nginx.work, test_config, test_log, check=True)
        self.assertNotIn(
            self.SUPPRESSION_NOTICE, result.stdout + result.stderr + test_log.read_text()
        )

    def test_no_http_block_is_silent(self):
        nginx = self.servers[0]
        config = nginx.work / "no-http.conf"
        pid = nginx.work / "no-http.pid"
        config.write_text(
            f"load_module {harness.MODULE_SO};\ndaemon off;\n"
            f"pid {pid};\nerror_log stderr notice;\nevents {{}}\n"
        )
        command = [harness.NGINX_BIN, "-p", nginx.work, "-c", config, "-e", "stderr"]
        log_path = nginx.work / "no-http.log"
        with (
            log_path.open("w") as stderr,
            subprocess.Popen(command, stderr=stderr, start_new_session=True) as process,
        ):
            try:
                wait_for(
                    lambda: pid.exists() and "start worker process " in log_path.read_text(),
                    "a worker in the process with no http block",
                )
            finally:
                # Not a SIGTERM: after that the master kills a worker which needs more than 1.5
                # seconds to end, as a leak check on a busy host can. This one has no
                # connections to wait for.
                process.send_signal(signal.SIGQUIT)
                try:
                    process.wait(timeout=harness.STOP_SECONDS)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    raise
        log = log_path.read_text()
        self.assertEqual(process.returncode, 0, log)
        self.assertRegex(log, r"worker process \d+ exited with code 0")
        self.assertNotIn(self.SUPPRESSION_NOTICE, log)

    def test_rejected_reload_keeps_legacy_owner(self):
        with load_order(*self.orders[0]):
            nginx = TwoWorkerNginx(
                "autocompress off;", self.root, self.addCleanup, outer=self.ENABLE
            )
        wait_for(lambda: len(nginx.workers()) == 2, "two startup workers")
        config = nginx.work / "nginx.conf"
        original = config.read_text()
        previous = set(nginx.workers())
        for coding in ("br", "zstd"):
            self.compressed_by(nginx, "/page.html", coding, coding, autocompress=False)
        weighted = "br;q=0.1, zstd;q=0.2, gzip;q=1"
        self.compressed_by(nginx, "/page.html", weighted, "br", autocompress=False)
        start = len(nginx.log_text())
        config.write_text(
            original.replace("autocompress off;", "autocompress on;")
            + "\ninvalid_reload_directive on;\n"
        )
        os.kill(nginx.process.pid, signal.SIGHUP)
        self.compressed_by(nginx, "/page.html", "br", "br", autocompress=False)
        wait_for(
            lambda: 'unknown directive "invalid_reload_directive"' in nginx.log_text()[start:],
            "master rejection of invalid reload",
        )
        self.assertEqual(set(nginx.workers()), previous)
        for coding in ("br", "zstd"):
            self.compressed_by(nginx, "/page.html", coding, coding, autocompress=False)
        self.compressed_by(nginx, "/page.html", weighted, "br", autocompress=False)
        self.assert_suppression_notices(nginx, (), start=start)

        config.write_text(original.replace("autocompress off;", "autocompress on;"))
        os.kill(nginx.process.pid, signal.SIGHUP)

        def reloaded():
            current = set(nginx.workers())
            return len(current) == 2 and previous.isdisjoint(current)

        wait_for(reloaded, "new workers after valid reload")
        for coding in ("br", "zstd"):
            self.compressed_by(nginx, "/page.html", coding, coding, autocompress=True)
        self.compressed_by(nginx, "/page.html", weighted, "gzip", autocompress=True)
        self.assert_suppression_notices(nginx, self.FILTERS, start=start)

    def start_with_disabled_incompatible_filter(self):
        with load_order(INCOMPATIBLE_SO, BROTLI_SO, harness.MODULE_SO):
            return TwoWorkerNginx(
                "autocompress off;", self.root, self.addCleanup, outer="brotli on;"
            )

    def test_incompatible_filter_config_test_when_disabled(self):
        nginx = self.start_with_disabled_incompatible_filter()
        check = config_test(nginx.work, nginx.work / "nginx.conf", "stderr")
        self.assertEqual(check.returncode, 0, check.stderr)

    def test_incompatible_filter_rejected_on_reload(self):
        # The live control also runs under the memory checker and frees its pool on shutdown.
        control = self.start_with_disabled_incompatible_filter()
        self.compressed_by(control, "/page.html", "br", "br", autocompress=False)
        self.assert_suppression_notices(control, ())
        with load_order(BROTLI_SO, harness.MODULE_SO):
            nginx = TwoWorkerNginx(
                "autocompress off;", self.root, self.addCleanup, outer="brotli on;"
            )
        wait_for(lambda: len(nginx.workers()) == 2, "two startup workers")
        self.compressed_by(nginx, "/page.html", "br", "br", autocompress=False)
        config = nginx.work / "nginx.conf"
        original = config.read_text()
        legacy = f"load_module {INCOMPATIBLE_SO};\n" + original
        previous = set(nginx.workers())
        start = len(nginx.log_text())
        config.write_text(legacy.replace("autocompress off;", "autocompress on;"))
        os.kill(nginx.process.pid, signal.SIGHUP)
        diagnostic = (
            "autocompress: cannot suppress ngx_http_zstd_filter_module in this configuration"
        )
        wait_for(lambda: diagnostic in nginx.log_text()[start:], "incompatible filter rejection")
        self.assertEqual(set(nginx.workers()), previous)
        self.compressed_by(nginx, "/page.html", "br", "br", autocompress=False)
        self.assert_suppression_notices(nginx, (), start=start)

    def test_suppression_notices_and_ownership_on_reload(self):
        with load_order(*self.orders[0]):
            nginx = TwoWorkerNginx(
                "autocompress off;", self.root, self.addCleanup, outer=self.ENABLE
            )
        wait_for(lambda: len(nginx.workers()) == 2, "two startup workers")
        config = nginx.work / "nginx.conf"
        original = config.read_text()
        for cycle, mode in enumerate(("off", "on", "on", "off")):
            with self.subTest(cycle=cycle, mode=mode):
                start = len(nginx.log_text()) if cycle else 0
                if cycle:
                    previous = set(nginx.workers())
                    config.write_text(
                        original.replace("autocompress off;", f"autocompress {mode};")
                    )
                    os.kill(nginx.process.pid, signal.SIGHUP)

                    def reloaded(previous=previous):
                        current = set(nginx.workers())
                        return len(current) == 2 and previous.isdisjoint(current)

                    wait_for(reloaded, f"new workers with autocompress {mode}")
                for coding in self.DECODERS:
                    self.compressed_by(
                        nginx,
                        "/page.html",
                        coding,
                        coding,
                        autocompress=mode == "on" or coding == "gzip",
                    )
                self.assert_suppression_notices(
                    nginx, self.FILTERS if mode == "on" else (), start=start
                )
        # Both adaptive worker generations have exited, so any late duplicate is visible.
        self.assert_suppression_notices(nginx, self.FILTERS * 2)


class Ratio(Case):
    """$gzip_ratio in the access log: plain size by compressed size, or "-"."""

    @classmethod
    def setUpClass(cls):
        root = web_root(
            {"page.html": LINES, "zero.html": bytes(MANY), "short.html": PART}, cls.addClassCleanup
        )
        cls.log = root / "ratio.log"
        http = f"gzip on; gzip_min_length 0; access_log {cls.log} ratio;"
        table = "log_format ratio '$args $gzip_ratio';"
        cls.servers = {
            "module": Nginx(http, root, cls.addClassCleanup, outer=table),
            # Shows that the test expects what nginx itself writes.
            "nginx": Nginx(http, root, cls.addClassCleanup, outer=table, module=False),
        }

    def test_ratio(self):
        for name, server in self.servers.items():
            for number, (path, headers, method) in enumerate(
                (
                    ("page.html", GZIP, "GET"),
                    ("zero.html", GZIP, "GET"),
                    ("short.html", GZIP, "GET"),
                    ("page.html", {}, "GET"),
                    ("page.html", GZIP, "HEAD"),
                )
            ):
                with self.subTest(server=name, path=path, headers=headers, method=method):
                    mark = f"{name}{number}"
                    response = fetch(server.port, f"/{path}?{mark}", headers, method=method)
                    expected = "-"
                    if headers and method == "GET":
                        plain, packed = len(gunzip(response.body)), len(response.body)
                        hundredths = (1000 * plain // packed + 5) // 10
                        expected = f"{hundredths // 100}.{hundredths % 100:02}"
                    wait_for(lambda m=mark: f"{m} " in self.log.read_text(), "the log line")
                    self.assertIn(f"{mark} {expected}\n", self.log.read_text())


class GunzipAndLog(Case):
    @classmethod
    def setUpClass(cls):
        cls.root = web_root({"page.html": LINES}, cls.addClassCleanup)
        upstream = Upstream({"encoded": encoded, "other": encoded_other}, cls.addClassCleanup)
        http = f"""
            gzip on;
            access_log {cls.root}/access.gz combined gzip flush=50ms;
            location /up/ {{ gunzip on; proxy_pass http://127.0.0.1:{upstream.port}/; }}
        """
        cls.module = Nginx(http, cls.root, cls.addClassCleanup)

    def test_gunzip_for_a_client_without_gzip(self):
        for path in ("/up/encoded", "/up/other"):
            with self.subTest(path):
                self.plain(fetch(self.module.port, path), LINES, varies=True)

    def test_gzipped_access_log(self):
        response = fetch(self.module.port, "/page.html?logged", GZIP)
        self.assertEqual(gunzip(response.body), LINES)
        log = self.root / "access.gz"
        line = b'"GET /page.html?logged HTTP/1.1" 200 '

        def logged():
            try:
                with gzip.open(log) as members:
                    return line in members.read(harness.MAX_RESPONSE)
            except (OSError, EOFError):
                return False

        wait_for(logged, "the request in the gzipped access log")


class BreachGuard(Case):
    """The README's two ways against BREACH, next to zstd and brotli."""

    def test_filters(self):
        root = web_root({"page.html": LINES}, self.addCleanup)
        headers = {"Cookie": "a=1", "Sec-Fetch-Site": "cross-site"}
        for way, server, outer, zstd in (
            ("directive", "autocompress_breach_guard on;", "", "zstd"),
            ("map", "", readme_example(1), None),
        ):
            with load_order(ZSTD_SO, BROTLI_SO, harness.MODULE_SO):
                nginx = Nginx(
                    "zstd on; brotli on; " + server,
                    root,
                    self.addCleanup,
                    outer="gzip on;\n" + outer,
                )
            for accept, expected in (("gzip, zstd", zstd), ("gzip, br", "br")):
                with self.subTest(way=way, accept=accept):
                    response = fetch(
                        nginx.port, "/page.html", {**headers, "Accept-Encoding": accept}
                    )
                    if expected:
                        self.once(response, expected)
                    else:
                        # The zstd filter sends Vary itself.
                        self.plain(response, LINES, varies=True)


if __name__ == "__main__":
    unittest.main()
