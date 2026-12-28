"""brotli_static and zstd_static: files that were compressed before, next to gzip_static."""

import os
import random
import re
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from harness import (
    MODULE_SO,
    NGINX_BIN,
    Nginx,
    Response,
    connect,
    fetch,
    gunzip,
    read_all,
    wait_for,
    web_root,
)
from test_coexist import unbrotli, unzstd
from test_header import DEGRADATION

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(4000))
# The suffix of a file, its name in HTTP, and what unpacks it.
KINDS = {"zst": ("zstd", unzstd), "br": ("br", unbrotli), "gz": ("gzip", gunzip)}
DIRECTIVES = {"zst": "zstd_static", "br": "brotli_static", "gz": "gzip_static"}


def tool(*command, data=PAGE):
    """Through a pipe, so the program does not know how much there is."""
    return subprocess.run(command, input=data, capture_output=True, check=True).stdout


PACKED = {
    "zst": tool("zstd", "-qc"),
    "br": tool("brotli", "-c"),
    "gz": tool("gzip", "-nc"),
}


def accept(value):
    return {} if value is None else {"Accept-Encoding": value}


def vary(response):
    head = response.raw.partition(b"\r\n\r\n")[0]
    return re.findall(rb"\r\nVary: *([^\r]*)", head)


class Case(unittest.TestCase):
    def check(self, response, kind, varies, page=PAGE):
        """The file of this kind, or the plain page for None, and Vary once or not at all."""
        self.assertEqual(response.status, 200)
        self.assertEqual(vary(response), [b"Accept-Encoding"] if varies else [])
        self.assertEqual(response.headers["content-type"], "text/html")
        if kind is None:
            self.assertNotIn("content-encoding", response.headers)
            self.assertTrue(response.body == page)
            return
        name, unpack = KINDS[kind]
        self.assertEqual(response.headers.get("content-encoding"), name)
        self.assertTrue(response.body == PACKED[kind])
        self.assertTrue(unpack(response.body) == PAGE)


class Choice(Case):
    """Which file a client gets, for every set of files that can be there."""

    SETS = [[kind for bit, kind in enumerate(KINDS) if number >> bit & 1] for number in range(8)]

    @classmethod
    def setUpClass(cls):
        files = {
            "empty.html": PAGE,
            "empty.html.gz": b"",
            "forced-error.html": PAGE,
            "forced-error.html.br": PACKED["br"],
            "locked.html": PAGE,
            "locked.html.zst": PACKED["zst"],
        }
        for present in cls.SETS:
            name = f"{'-'.join(['page', *present])}.html"
            files[name] = PAGE
            files |= {f"{name}.{kind}": PACKED[kind] for kind in present}
        root = web_root(files, cls.addClassCleanup)
        (root / "locked.html.br").symlink_to("page-br.html.br")
        os.mkfifo(root / "forced-error.html.zst")
        packed = web_root(
            {name: data for name, data in files.items() if not name.endswith(".html")},
            cls.addClassCleanup,
        )

        def location(name, zstd="off", brotli="off", gzip="off", more="", at=root):
            return (
                f"location /{name}/ {{ alias {at}/; zstd_static {zstd};"
                f" brotli_static {brotli}; gzip_static {gzip}; {more} }}\n"
            )

        degraded = location("degraded", "on", "on", "on", "gzip_disable degradation;")
        cls.nginx = Nginx(
            location(
                "all",
                "on",
                "on",
                "on",
                f"location /all/stock/ {{ alias {root}/; "
                "zstd_static off; brotli_static off; gzip_vary on; }",
            )
            + location("zst", zstd="on")
            + location("br", brotli="on")
            + location("two", "on", "on")
            + location("always-zst", zstd="always")
            + location("always-br", brotli="always")
            + location("always-two", "always", "always")
            + location("floor-zst", "always", "on", more="disable_symlinks on;")
            + location("floor-gz", "off", "on", "always", "gunzip on;", at=packed)
            + location("on-gunzip", "off", "on", "on", "gunzip on;", at=packed)
            + location("floor-zst-gunzip", "always", "off", "on", "gunzip on;")
            + location("none")
            + location("disable", "on", "on", "on", "gzip_disable Old;")
            + location("version", "on", "on", "on", "gzip_http_version 1.0;")
            + location("proxied", "on", "on", "on", "gzip_proxied any;")
            + (degraded if DEGRADATION else ""),
            root,
            cls.addClassCleanup,
            outer="degradation sbrk=1;" if DEGRADATION else "",
        )
        cls.nginx.expect_log('locked.html.br" failed')

    def each_set(self, location, value, order, varies, headers=(), plain=True, **options):
        """`order` is what the client gets, the first one that is there. `varies` are the
        files that make the answer depend on the client. Without `plain` there is no plain
        file, so a client that gets no other one gets 404, unless gunzip has a .gz file."""
        for present in self.SETS:
            path = f"/{location}/{'-'.join(['page', *present])}.html"
            with self.subTest(path, accept=value):
                kind = next((kind for kind in order if kind in present), None)
                response = fetch(
                    self.nginx.port, path, {**accept(value), **dict(headers)}, **options
                )
                if kind is None and not plain and "gz" not in present:
                    self.assertEqual(response.status, 404)
                    continue
                self.check(response, kind, bool({*varies} & {*present}))

    def test_weights(self):
        """Fails if a weight is not looked at, or if gzip_static has its turn first."""
        for value, order in {
            "zstd, br, gzip": ["zst", "br", "gz"],
            "gzip, deflate, br, zstd": ["zst", "br", "gz"],
            "gzip, br": ["br", "gz"],
            "gzip, zstd;q=0.9": ["gz", "zst"],
            "gzip, br;q=0.9, zstd;q=0.8": ["gz", "br", "zst"],
            "br, gzip;q=0.5, zstd;q=0.7": ["br", "zst", "gz"],
            "zstd;q=0.2, br;q=0.3, gzip;q=0.1": ["br", "zst", "gz"],
            "gzip;q=0.1": ["gz"],
            "gzip;q=0.1, identity;q=1": [],
            "gzip;q=0.9, identity;q=0.1": ["gz"],
            "br;q=0, gzip;q=0.001, zstd;q=0": ["gz"],
            "gzip;q=0, br;q=0.001": ["br"],
            "BR ;q=0.5 ,\tZstd;q=0.4": ["br", "zst"],
            "br;q=0, *": ["zst", "gz"],
            "*": ["zst", "br", "gz"],
            "x-gzip": ["gz"],
            "*;q=0": [],
            "identity, br;q=0.5, zstd;q=0.5": [],
            "identity;q=0.5, br;q=0.5": ["br"],
            "gzip": ["gz"],
            "brr, sbr, zst, deflate": [],
            "br;q=2, zstd;q=x": [],
            "": [],
            None: [],
        }.items():
            self.each_set("all", value, order, KINDS)

    def test_two_header_lines(self):
        """Fails if only the first line is read."""
        for path, kind in (("page-br.html", "br"), ("page-zst-br.html", "br")):
            lines = [("Accept-Encoding", "gzip"), ("Accept-Encoding", "br, zstd;q=0.1")]
            self.check(fetch(self.nginx.port, f"/two/{path}", lines), kind, True)
        lines = [("Accept-Encoding", "br"), ("Accept-Encoding", "gzip")]
        self.check(fetch(self.nginx.port, "/all/page-gz.html", lines), "gz", True)

    def test_inherited_stock_gzip(self):
        """A child with both module directives off still uses inherited stock gzip_static."""
        for value, kind in (("gzip;q=0.1, identity;q=1", "gz"), ("identity", None)):
            self.check(fetch(self.nginx.port, "/all/stock/page-gz.html", accept(value)), kind, True)

    def test_gunzip_keeps_negotiated_gzip(self):
        path = "/on-gunzip/page-gz.html"
        line = ("Accept-Encoding", "gzip, identity;q=0")
        for lines in ([line], [("Accept-Encoding", "br"), line]):
            with self.subTest(lines=lines):
                self.check(fetch(self.nginx.port, path, lines), "gz", True)
        lines = [
            ("Accept-Encoding", "identity, zstd;q=0"),
            ("Accept-Encoding", "x-gzip;q=0.5"),
        ]
        self.check(fetch(self.nginx.port, "/floor-zst-gunzip/page-zst-gz.html", lines), "gz", True)

    def test_empty_gzip(self):
        response = fetch(self.nginx.port, "/all/empty.html", accept("gzip"))
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        self.assertEqual(response.body, b"")
        self.assertEqual(vary(response), [b"Accept-Encoding"])
        self.check(
            fetch(self.nginx.port, "/all/empty.html", accept("gzip;q=0.1, identity")),
            None,
            True,
        )

    def test_one_directive(self):
        """Fails if a directive also turns another file on."""
        for kind in ("zst", "br"):
            self.each_set(kind, "zstd, br, gzip", [kind], [kind])
            self.each_set(kind, "gzip", [], [kind])
        self.each_set("none", "zstd, br, gzip", [], [])

    def test_always(self):
        """The file for every client, so no Vary, as in the two modules."""
        for value in (None, "gzip", "zstd;q=0, br;q=0", "identity", "zstd, br"):
            for kind in ("zst", "br"):
                self.each_set(f"always-{kind}", value, [kind], [])

    def test_always_with_another(self):
        """What the client takes goes first, then what it gets anyway."""
        both = ["zst", "br"]
        for value, order in {
            None: ["zst", "br"],
            "br": ["br", "zst"],
            "br;q=0.1": ["br", "zst"],
            "zstd": ["zst", "br"],
            "br, zstd": ["zst", "br"],
            # A client that would rather have no coding can still read the file it takes.
            "identity, br;q=0.5, zstd;q=0": ["br", "zst"],
            "identity, br;q=0.5, zstd;q=0.2": ["br", "zst"],
        }.items():
            self.each_set("always-two", value, order, both)
        self.each_set("floor-zst", "br", ["br", "zst"], both)
        self.each_set("floor-zst", "br, zstd", ["zst", "br"], both)
        self.each_set("floor-zst", None, ["zst"], both)
        value = "identity, br;q=0.5, zstd;q=0"
        # A readable Brotli file beats an unacceptable forced file. Without a usable
        # forced file, the client's preference for identity applies as usual.
        for path, kind in (
            ("page-zst-br.html", "br"),
            ("page-zst.html", "zst"),
            ("locked.html", "zst"),
            ("page-br.html", None),
        ):
            with self.subTest(path=path):
                self.check(fetch(self.nginx.port, f"/floor-zst/{path}", accept(value)), kind, True)

    def test_forced_file_error(self):
        value = "identity, br;q=0.5, zstd;q=0"
        response = fetch(self.nginx.port, "/floor-zst/forced-error.html", accept(value))
        self.assertEqual(response.status, 404)
        self.assertEqual(vary(response), [])

    def test_only_gz_files_with_gunzip(self):
        """gzip_static always with gunzip, for a site that has no plain files."""
        for value, order in (
            ("br, gzip", ["br", "gz"]),
            ("gzip, br;q=0.5", ["gz", "br"]),
            ("zstd", []),
        ):
            self.each_set("floor-gz", value, order, ["br", "gz"], plain=False)

    def test_gzip_rules_are_for_gz_only(self):
        """gzip_disable, gzip_http_version and gzip_proxied: the two modules never had them,
        and gzip_static does."""
        value = "gzip, br;q=0.5, zstd;q=0.7"
        every = ["gz", "zst", "br"]
        exempt = ["zst", "br"]
        old = {"User-Agent": "Old"}
        via = {"Via": "1.1 proxy"}
        self.each_set("disable", value, every, KINDS)
        self.each_set("disable", value, exempt, KINDS, old)
        self.check(
            fetch(self.nginx.port, "/disable/page-gz.html", {**accept("x-gzip"), **old}),
            None,
            True,
        )
        self.each_set("all", value, exempt, KINDS, version="1.0")
        self.each_set("version", value, every, KINDS, version="1.0")
        self.each_set("all", value, exempt, KINDS, via)
        self.each_set("proxied", value, every, KINDS, via)
        for kind in ("zst", "br"):
            self.each_set(f"always-{kind}", None, [kind], [], {**old, **via}, version="1.0")

    @unittest.skipUnless(DEGRADATION, "nginx is built without the degradation module")
    def test_static_gzip_under_degradation(self):
        """Like stock gzip_static, the static selector still serves the gzip file."""
        self.check(fetch(self.nginx.port, "/degraded/page-gz.html", accept("gzip")), "gz", True)


# The three modules must do the same here. All files have the same bytes and the same time, so
# the whole answers must be equal except for the coding name and its ETag suffix.
SAME = PACKED["zst"]
SAME_TIME = 1_700_000_000
SAME_ETAG = f'"{SAME_TIME:x}-{len(SAME):x}"'
SETTINGS = {
    "plain": "",
    "sendfile": "sendfile on; tcp_nopush on;",
    "cache": "open_file_cache max=100; open_file_cache_errors on;",
    "directio": "directio 512; output_buffers 1 16k;",
    "cached_directio": "directio 512; open_file_cache max=100;",
    "symlinks": "disable_symlinks on;",
    "symlinks_from": "disable_symlinks on from=ROOT;",
    "ranges": "max_ranges 1; etag off; if_modified_since before;",
}


class LikeGzipStatic(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.root = web_root(
            {name: PAGE for name in ("page.html", "a.txt", "none.html", "bare")}
            | {name: PAGE for name in ("directory.html", "locked.html", "link.html", "up.html")}
            | {"ssi.html": b'<!--# include virtual="part.html" -->after\n', "part.html": b"part\n"}
            | {"after.html": b'before<!--# include virtual="page.html" -->after\n'},
            cls.addClassCleanup,
        )
        (cls.root / "outside").mkdir()
        (cls.root / "outside/file").write_bytes(SAME)
        os.utime(cls.root / "outside/file", (SAME_TIME, SAME_TIME))
        for kind in KINDS:
            for name in ("page.html", "a.txt", "bare", "only.html", "locked.html", "up.html"):
                file = cls.root / f"{name}.{kind}"
                file.write_bytes(SAME)
                os.utime(file, (SAME_TIME, SAME_TIME))
            (cls.root / f"locked.html.{kind}").chmod(0)
            (cls.root / f"directory.html.{kind}").mkdir()
            (cls.root / f"link.html.{kind}").symlink_to("outside/file")
            os.mkfifo(cls.root / f"fifo.html.{kind}")
            # "outside/" with a suffix.
            (cls.root / f"outside/.{kind}").write_bytes(SAME)

    def start(self, setting, value):
        """The same settings with each of the three directives, below /zst/, /br/ and /gz/."""
        root = self.root
        common = f"gzip_vary on; {SETTINGS[setting].replace('ROOT', str(root))}"
        http = "".join(
            f"""
            location /{kind}/ {{ alias {root}/; {directive} {value};
                error_page 404 /{kind}/page.html; error_page 405 =200 /{kind}/a.txt; }}
            location = /{kind}/up.html {{ alias {root}/up.html; {directive} {value};
                add_header X-Own 1; expires max; }}
            location ~ ^/{kind}/(ssi|after).html {{ alias {root}/$1.html;
                {directive} {value}; ssi on; }}
            """
            for kind, directive in DIRECTIVES.items()
        )
        server = Nginx(common + http, root, self.addCleanup)
        worker = server.worker()
        notice = re.compile(
            rf"^\S+ \S+ \[notice\] {server.process.pid}#\d+: "
            rf"start worker process {worker}$",
            re.MULTILINE,
        )
        # The worker can answer before the master logs its creation.
        wait_for(lambda: notice.search(server.log_text()), "initial worker startup notice")
        return server

    def answer(self, server, kind, name, headers, method):
        """The answer and what it left in the error log, without what may differ."""
        start = len(server.log_text())
        coding = KINDS[kind][0]
        headers = {"Accept-Encoding": coding, **headers}
        if kind != "gz" and headers.get("If-None-Match") == SAME_ETAG:
            headers["If-None-Match"] = f'{SAME_ETAG[:-1]}-{coding}"'
        response = fetch(server.port, f"/{kind}/{name}", headers, method=method)
        raw = re.sub(rb"\r\nDate: [^\r]*", b"", response.raw)
        raw = re.sub(rb"(\r\nContent-Encoding: )(zstd|br|gzip)\r", rb"\1it\r", raw)
        if kind != "gz":
            raw = re.sub(
                rb'(\r\nETag: (?:W/)?"[0-9a-f]+-[0-9a-f]+)-' + coding.encode() + rb'("\r\n)',
                rb"\1\2",
                raw,
            )
        raw = re.sub(rb"(\r\nLocation: http://[^/]*)/(zst|br|gz)/", rb"\1/it/", raw)
        # The separator of the parts of a range is a counter.
        if found := re.search(rb"boundary=(\d+)", raw):
            raw = raw.replace(found[1], b"separator")
        lines = re.findall(r"^\S+ \S+ (\[.*)$", server.log_text()[start:], re.MULTILINE)
        errors = []
        for line in lines:
            level, _, text = line.partition(" ")
            text = re.sub(r"^\S+ (\*\d+ )?", "", text)
            if level != "[debug]":
                text = re.sub(rf"/{kind}/|\.{kind}\b", "/it", text)
                errors.append((level, re.sub(r"client: .*", "", text)))
        return raw, errors

    REQUESTS = (
        ({}, "GET"),
        ({}, "HEAD"),
        ({}, "POST"),
        ({}, "DELETE"),
        ({"Range": "bytes=0-9"}, "GET"),
        ({"Range": "bytes=10-19,30-39"}, "GET"),
        ({"Range": "bytes=-5"}, "HEAD"),
        ({"Range": "bytes=9999999-"}, "GET"),
        ({"Range": "bytes=0-9", "If-Range": '"other"'}, "GET"),
        ({"If-None-Match": SAME_ETAG}, "GET"),
        ({"If-None-Match": SAME_ETAG}, "HEAD"),
        ({"If-Match": '"other"'}, "GET"),
        ({"If-Modified-Since": "Tue, 14 Nov 2023 22:13:20 GMT"}, "GET"),
        ({"If-Unmodified-Since": "Tue, 14 Nov 2000 22:13:20 GMT"}, "GET"),
    )

    def compare(self, server, name, headers, method):
        """Twice, for the cache of open files."""
        for turn in range(2):
            wanted = self.answer(server, "gz", name, headers, method)
            if name == "directory.html" and b"\r\nContent-Encoding" not in wanted[0]:
                # gzip_static takes a directory for a file that another client could get.
                wanted = (wanted[0].replace(b"\r\nVary: Accept-Encoding", b""), *wanted[1:])
            for kind in ("zst", "br"):
                with self.subTest(name, kind=kind, headers=headers, method=method, turn=turn):
                    found = self.answer(server, kind, name, headers, method)
                    self.assertEqual(found[0], wanted[0])
                    self.assertEqual(found[1], wanted[1])

    def test_waits_for_exact_master_worker_notice(self):
        server = Mock()
        server.process.pid = 101
        server.worker.return_value = 202
        master = "2026/01/01 00:00:00 [notice] 101#101: start worker process "
        other = master.replace("101#101", "999#999")
        server.log_text.side_effect = [master + "2020\n", other + "202\n", master + "202\n"]
        with patch(__name__ + ".Nginx", return_value=server):
            self.assertIs(self.start("plain", "on"), server)
        self.assertEqual(server.log_text.call_count, 3)

    def test_what_is_compared(self):
        """That the answers of gzip_static are not all the same error."""

        def start(setting, value="on"):
            # One server at a time.
            self.doCleanups()
            server = self.start(setting, value)
            return lambda name, headers=(): self.answer(server, "gz", name, dict(headers), "GET")

        coded = b"\r\nContent-Encoding: it\r\n"
        part = {"Range": "bytes=0-1,4-5"}
        answer = start("plain")
        raw, errors = answer("page.html")
        self.assertIn(coded, raw)
        self.assertTrue(raw.endswith(b"\r\n\r\n" + SAME))
        self.assertEqual(errors, [])
        self.assertIn(b" 206 ", answer("page.html", part)[0])
        self.assertIn(coded, answer("link.html")[0])
        self.assertIn(PAGE[:9000], answer("after.html")[0])
        levels = {"none.html": [], "directory.html": [], "link.html": [], "fifo.html": ["[crit]"]}
        if os.geteuid():
            levels["locked.html"] = ["[error]"]
        for name, expected in levels.items():
            self.assertEqual([level for level, _ in answer(name)[1]], expected, name)
        self.assertIn(SAME, start("plain", "always")("after.html")[0])
        raw = start("ranges")("page.html", part)[0]
        self.assertTrue(raw.startswith(b"HTTP/1.1 200 "), raw[:100])
        self.assertIn(coded, raw)
        for setting in ("symlinks", "symlinks_from"):
            answer = start(setting)
            self.assertIn(coded, answer("page.html")[0])
            raw, errors = answer("link.html")
            self.assertNotIn(coded, raw)
            self.assertEqual([level for level, _ in errors], ["[error]"])

    def test_directio(self):
        """Fails if the file is not opened for it. The cache keeps the file open."""
        server = self.start("cached_directio", "on")
        for kind in KINDS:
            self.answer(server, kind, "page.html", {}, "GET")
            process = Path(f"/proc/{server.worker()}")
            path = str(self.root / f"page.html.{kind}")
            found = [link.name for link in (process / "fd").iterdir() if os.readlink(link) == path]
            self.assertEqual(len(found), 1, kind)
            flags = re.search(r"flags:\s*(\d+)", (process / "fdinfo" / found[0]).read_text())[1]
            self.assertTrue(int(flags, 8) & os.O_DIRECT, kind)

    def test_a_request_with_a_body(self):
        """Fails if the body stays in the connection, where nginx looks for a request."""
        server = self.start("plain", "on")
        for kind, (name, _) in KINDS.items():
            path = f"/{kind}/page.html"
            headers = {"Accept-Encoding": name, "Connection": "keep-alive", "Content-Length": "5"}
            with connect(server.port, path, headers) as sock:
                follow = f"HEAD {path} HTTP/1.1\r\nHost: test\r\nConnection: close\r\n\r\n"
                sock.sendall(b"hello" + follow.encode())
                raw = read_all(sock)
            self.assertEqual(re.findall(rb"HTTP/1\.1 (\d+)", raw), [b"200", b"200"], kind)

    def every_file(self, setting, value):
        server = self.start(setting, value)
        for name in (
            *("page.html", "a.txt", "bare", "only.html", "up.html", "none.html", "missing.html"),
            *("directory.html", "locked.html", "link.html", "fifo.html", "ssi.html", "after.html"),
            *("outside", "outside/", "page.html/more", "x" * 300),
        ):
            requests = self.REQUESTS if name in ("page.html", "only.html") else self.REQUESTS[:5]
            for headers, method in requests:
                self.compare(server, name, headers, method)


# One test for each setting and value, so that a failure names them.
for _setting in SETTINGS:
    for _value in ("on", "always"):

        def _test(self, setting=_setting, value=_value):
            self.every_file(setting, value)

        setattr(LikeGzipStatic, f"test_{_setting}_{_value}", _test)


class StaticValidators(unittest.TestCase):
    URI = "/validator.html"
    CONTENT = b"Static ETag conformance fixture. A small document shared across normal HTTP co"
    # Fixed codec output keeps length equality independent of the installed codec versions.
    SIDECARS = {
        "br": bytes.fromhex(
            "8f2680537461746963204554616720636f6e666f726d616e636520666978747572652e20"
            "4120736d616c6c20646f63756d656e7420736861726564206163726f7373206e6f726d61"
            "6c204854545020636f03"
        ),
        "zstd": bytes.fromhex(
            "28b52ffd04582d0200e244101690b56d00248689344e68b4eb81811465a0635fd71f736a"
            "2f08218e0a57f3ccba562fb705e0771e26d372840af9c283dbd481637e9685ab26d57e14"
            "196ea7ab8d00119cf0f2"
        ),
    }

    def start(self, etag):
        root = web_root(
            {
                "validator.html": self.CONTENT,
                "validator.html.br": self.SIDECARS["br"],
                "validator.html.zst": self.SIDECARS["zstd"],
            },
            self.addCleanup,
        )
        for suffix, coding in (("br", "br"), ("zst", "zstd")):
            sidecar = root / f"validator.html.{suffix}"
            os.utime(sidecar, (SAME_TIME, SAME_TIME))
            stat = sidecar.stat()
            self.assertEqual((stat.st_size, stat.st_mtime), (82, SAME_TIME))
            self.assertEqual(KINDS[suffix][1](self.SIDECARS[coding]), self.CONTENT)
        self.assertNotEqual(self.SIDECARS["br"], self.SIDECARS["zstd"])
        return Nginx(f"brotli_static on; zstd_static on; etag {etag};", root, self.addCleanup)

    def get(self, server, coding, headers=()):
        return fetch(server.port, self.URI, {**accept(coding), **dict(headers)})

    def check_full(self, response, coding):
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), coding)
        self.assertEqual(response.body, self.SIDECARS[coding])

    def test_validators_by_coding(self):
        server = self.start("on")
        tags = {}
        for coding in self.SIDECARS:
            response = self.get(server, coding)
            self.check_full(response, coding)
            tag = response.headers["etag"]
            self.assertRegex(tag, r'^"[^"]+"$')
            tags[coding] = tag

        for coding, tag in tags.items():
            for previous, validator in tags.items():
                with self.subTest(header="If-None-Match", coding=coding, previous=previous):
                    response = self.get(server, coding, {"If-None-Match": validator})
                    if previous == coding:
                        self.assertEqual(response.status, 304)
                        self.assertEqual(response.body, b"")
                    else:
                        self.check_full(response, coding)
                    self.assertEqual(response.headers.get("etag"), tag)

                with self.subTest(header="If-Range", coding=coding, previous=previous):
                    response = self.get(
                        server, coding, {"Range": "bytes=0-7", "If-Range": validator}
                    )
                    self.assertEqual(response.headers.get("etag"), tag)
                    if previous == coding:
                        self.assertEqual(response.status, 206)
                        self.assertEqual(response.headers.get("content-encoding"), coding)
                        self.assertEqual(response.headers.get("content-range"), "bytes 0-7/82")
                        self.assertEqual(response.body, self.SIDECARS[coding][:8])
                    else:
                        self.check_full(response, coding)
                        self.assertNotIn("content-range", response.headers)

        self.assertNotEqual(tags["br"], tags["zstd"])

    def test_etag_off(self):
        server = self.start("off")
        for coding in self.SIDECARS:
            with self.subTest(coding=coding):
                response = self.get(server, coding)
                self.check_full(response, coding)
                self.assertNotIn("etag", response.headers)


SKIPPED = struct.pack("<II", 0x184D2A5F, 32) + bytes(32)
NOT_ZSTD = "does not start with a complete zstd frame"
TOO_WIDE = "needs a window of 134217728 bytes, but browsers take at most 8 MB"


class ZstdFiles(Case):
    """A .zst file that no browser can unpack is not sent, and the error log says why."""

    BAD = {
        "empty": (b"", NOT_ZSTD),
        "short": (PACKED["zst"][:5], NOT_ZSTD),
        "text": (PAGE, NOT_ZSTD),
        "wide": (tool("zstd", "-qc", "--long=27"), TOO_WIDE),
        "wide-later": (SKIPPED + tool("zstd", "-qc", "--long=27"), TOO_WIDE),
        "skipped": (SKIPPED, NOT_ZSTD),
        "five": (SKIPPED * 5 + PACKED["zst"], NOT_ZSTD),
        # An empty frame with a window of 1 KiB and dictionary 258.
        "dictionary": (
            struct.pack("<IBBH", 0xFD2FB528, 2, 0, 258) + b"\1\0\0",
            "needs dictionary 258, which browsers do not have",
        ),
    }
    GOOD = {
        "one": SKIPPED + PACKED["zst"],
        "four": SKIPPED * 4 + PACKED["zst"],
        # The second frame starts a few bytes before the end of a block of the disk.
        "edge": struct.pack("<II", 0x184D2A50, 4080) + bytes(4080) + PACKED["zst"],
        "far": struct.pack("<II", 0x184D2A50, 99_990) + bytes(99_990) + PACKED["zst"],
    }

    @classmethod
    def setUpClass(cls):
        files = {f"{name}.html": PAGE for name in (*cls.BAD, *cls.GOOD)}
        files |= {f"{name}.html.zst": bad for name, (bad, _) in cls.BAD.items()}
        files |= {f"{name}.html.zst": good for name, good in cls.GOOD.items()}
        cls.root = web_root(files, cls.addClassCleanup)
        packed = web_root(files, cls.addClassCleanup)
        for name in cls.BAD:
            (packed / f"{name}.html.br").write_bytes(PACKED["br"])
        cls.settings = ("", "directio 1;", "open_file_cache max=99;")
        cls.servers = [
            Nginx(
                f"zstd_static on; {setting} location /two/ {{ alias {packed}/; brotli_static on; }}"
                f" location /always/ {{ alias {packed}/; zstd_static always; }}",
                cls.root,
                cls.addClassCleanup,
            )
            for setting in cls.settings
        ]

    def test_bad(self):
        for setting, server in zip(self.settings, self.servers, strict=True):
            for name, (_, reason) in self.BAD.items():
                with self.subTest(name, setting=setting):
                    start = len(server.log_text())
                    self.check(fetch(server.port, f"/{name}.html", accept("zstd")), None, False)
                    line = rf"\[error\] .*\"{self.root}/{name}\.html\.zst\" {reason}"
                    self.assertRegex(server.log_text()[start:], line)
                    self.check(fetch(server.port, f"/always/{name}.html"), None, False)
                    self.check(
                        fetch(server.port, f"/two/{name}.html", accept("zstd, br")), "br", True
                    )

    def test_good(self):
        for setting, server in zip(self.settings, self.servers, strict=True):
            for name, packed in self.GOOD.items():
                with self.subTest(name, setting=setting):
                    response = fetch(server.port, f"/{name}.html", accept("zstd"))
                    self.assertEqual(response.headers.get("content-encoding"), "zstd")
                    self.assertTrue(response.body == packed)
                    self.assertTrue(unzstd(response.body) == PAGE)


class Together(Case):
    """With the rest of nginx: the cache of open files, compressors, other locations."""

    def files(self, files):
        self.root = web_root(files, self.addCleanup)

    def start(self, http, **options):
        return Nginx(http, self.root, self.addCleanup, **options)

    def test_open_file_cache(self):
        """Fails if the file is opened without the cache, or an error is not kept in it."""
        cached = "open_file_cache max=9; open_file_cache_valid 1h; open_file_cache_errors on;"
        for setting, stays in ((cached, True), ("", False)):
            self.files({"a.html": PAGE, "b.html": PAGE, "a.html.br": PACKED["br"]})
            nginx = self.start(f"brotli_static on; {setting}")
            self.check(fetch(nginx.port, "/a.html", accept("br")), "br", True)
            self.check(fetch(nginx.port, "/b.html", accept("br")), None, False)
            (self.root / "a.html.br").rename(self.root / "b.html.br")
            first, second = ("br", None) if stays else (None, "br")
            self.check(fetch(nginx.port, "/a.html", accept("br")), first, stays)
            self.check(fetch(nginx.port, "/b.html", accept("br")), second, not stays)

    def test_compressors_leave_it_alone(self):
        """They do nothing for a ready-made file, and still do the page without one."""
        self.files({"page.html": PAGE, "page.html.br": PACKED["br"], "other.html": PAGE})
        for compressor, best in (("gzip on;", "gz"), ("gzip on; autocompress on;", "br")):
            nginx = self.start(f"brotli_static on; {compressor}")
            self.check(fetch(nginx.port, "/page.html", accept("br, gzip")), "br", True)
            self.assertNotIn("compressor", "\n".join(nginx.module_log()))
            for path, value, kind in (("other", "br, gzip", best), ("page", "gzip", "gz")):
                name, unpack = KINDS[kind]
                response = fetch(nginx.port, f"/{path}.html", accept(value))
                self.assertEqual(response.headers["content-encoding"], name)
                self.assertEqual(vary(response), [b"Accept-Encoding"])
                self.assertTrue(unpack(response.body) == PAGE)
            self.assertIn("compressor", "\n".join(nginx.module_log()))

    def test_what_is_for_compressing_only(self):
        """A ready-made file is there because the site made it, it costs nothing, and it is the
        same for everybody. So what keeps a page from being compressed does not count for it,
        as in gzip_static and the two modules. Each location shows with a page that has no
        files that its lines do something there, except "ignored": "autocompress on" takes no
        notice of levels, and there it is enough that the lines do no harm."""
        self.files(
            {"page.html": PAGE, "other.html": PAGE}
            | {f"page.html.{kind}": PACKED[kind] for kind in KINDS}
        )
        every = "zstd, br, gzip"
        elsewhere = {"Cookie": "a=b", "Sec-Fetch-Site": "cross-site"}
        locations = {
            "none": ("", every, {}, "zst", "zstd"),
            "codings": ("autocompress_codings gzip;", every, {}, "zst", "gzip"),
            # A busy machine must not change the choice.
            "order": (
                "autocompress_codings br zstd; autocompress_test step=0;",
                every,
                {},
                "zst",
                "br",
            ),
            "gzip": ("gzip off;", "gzip", {}, "gz", None),
            "brotli": ("brotli off;", "br", {}, "br", None),
            "zstd": ("zstd off;", "zstd", {}, "zst", None),
            "bypass": ("autocompress_bypass 1;", "br", {}, "br", None),
            "old-bypass": ("zstd_bypass 1;", "zstd", {}, "zst", None),
            "guard": ("", "br", elsewhere, "br", None),
            "via": ("", "gzip", {"Via": "1.1 proxy"}, "gz", "gzip"),
            "proxied": ("gzip_proxied off;", "gzip", {"Via": "1.1 proxy"}, None, None),
            "length": ("brotli_min_length 1m;", "br", {}, "br", None),
            "ignored": ("zstd_comp_level 22; brotli_comp_level 11;", "br", {}, "br", "br"),
        }
        # The other lines of the two modules stay in the configuration. This client's codings
        # have the same weight, so on a quiet server the automatic choice could be any of them.
        nginx = self.start(
            "".join(
                f"location /{name}/ {{ alias {self.root}/; {lines} }}\n"
                for name, (lines, *_) in locations.items()
            ),
            outer="autocompress on; zstd on; brotli on; zstd_window_log 24; brotli_window 16m;"
            "zstd_static on; brotli_static on; gzip_static on;",
        )
        for name, (_, value, headers, kind, coding) in locations.items():
            with self.subTest(name):
                headers = {**accept(value), **headers}
                self.check(fetch(nginx.port, f"/{name}/page.html", headers), kind, True)
                other = fetch(nginx.port, f"/{name}/other.html", headers)
                if name == "none":
                    self.assertIn("content-encoding", other.headers)
                else:
                    self.assertEqual(other.headers.get("content-encoding"), coding)

    def test_not_modified(self):
        """A 304 has the ETag and the Vary of the 200: the strong ETag of the file that was
        there, and the weak one of a page that a compressor makes."""
        files = {"page.html": PAGE, "other.html": PAGE, "page.txt": PAGE, "alone.txt": PAGE}
        files |= {f"page.{ext}.{kind}": PACKED[kind] for ext in ("html", "txt") for kind in KINDS}
        self.files(files)
        every = "brotli_static on; zstd_static on; gzip_static on;"
        automatic = f"{every} autocompress on;"
        requests = (("br, zstd;q=0.5", "br"), ("zstd", "zst"), ("gzip", "gz"), (None, None))
        for http in (every, f"{every} gzip on;", automatic, "gzip on;"):
            nginx = self.start(http)
            for name in files:
                for value, kind in requests:
                    if name.count(".") > 1:
                        continue
                    with self.subTest(http, name=name, accept=value):
                        full = fetch(nginx.port, f"/{name}", accept(value))
                        if name == "page.html" and http == every and kind is not None:
                            self.assertEqual(full.status, 200)
                            self.assertEqual(full.headers.get("content-encoding"), KINDS[kind][0])
                            self.assertEqual(full.body, PACKED[kind])
                            self.assertRegex(full.headers["etag"], r'^"[^"]+"$')
                        if name == "page.html" and http == "gzip on;":
                            if kind == "gz":
                                self.assertEqual(full.headers.get("content-encoding"), "gzip")
                                self.assertRegex(full.headers["etag"], r'^W/"[^"]+"$')
                            elif kind is None:
                                self.assertRegex(full.headers["etag"], r'^"[^"]+"$')
                        if name == "other.html" and http == automatic and kind is not None:
                            coding, unpack = KINDS[kind]
                            self.assertEqual(full.status, 200)
                            self.assertEqual(full.headers.get("content-encoding"), coding)
                            self.assertRegex(full.headers["etag"], r'^W/"[^"]+"$')
                            self.assertTrue(unpack(full.body) == PAGE)
                        again = {**accept(value), "If-None-Match": full.headers["etag"]}
                        response = fetch(nginx.port, f"/{name}", again)
                        self.assertEqual((response.status, response.wire), (304, b""))
                        self.assertEqual(response.headers["etag"], full.headers["etag"])
                        self.assertEqual(vary(response), vary(full))

    def test_where_the_directives_count(self):
        """The location that answers decides, also after a redirect inside nginx."""
        self.files(
            {"index.html": PAGE} | {f"index.html.{kind}": PACKED[kind] for kind in ("zst", "br")}
        )
        root = self.root
        nginx = self.start(
            f"""
            brotli_static on;
            location /off/ {{ alias {root}/; brotli_static off; zstd_static off; }}
            location /zst/ {{ alias {root}/; brotli_static off;
                location /zst/in/ {{ alias {root}/; }}
                location /zst/both/ {{ alias {root}/; brotli_static on; }} }}
            location /if/ {{ alias {root}/; if ($arg_x) {{ add_header X-If 1; }} }}
            location /try/ {{ try_files /none /zst/index.html; }}
            location = /error {{ error_page 404 =200 /off/index.html; }}
            location = /error-zst {{ zstd_static off; error_page 404 =200 /zst/index.html; }}
            """,
            outer="zstd_static on;",
        )
        for path, kind in {
            "/index.html": "br",
            "/": "br",
            "/off/index.html": None,
            "/zst/index.html": "zst",
            "/zst/in/index.html": "zst",
            "/zst/both/index.html": "br",
            "/if/index.html?x=1": "br",
            "/try/index.html": "zst",
            "/error": None,
            "/error-zst": "zst",
        }.items():
            with self.subTest(path):
                response = fetch(nginx.port, path, accept("br, zstd;q=0.5"))
                self.check(response, kind, kind is not None)


class ProbeLifetime(unittest.TestCase):
    """Sidecar probes release their references and respect open-file cache freshness."""

    def sidecar_fds(self, nginx, sidecar):
        links = Path(f"/proc/{nginx.worker()}/fd")
        found = set()
        for link in links.iterdir():
            try:
                if os.readlink(link) == str(sidecar):
                    found.add(link.name)
            except FileNotFoundError:
                continue
        return found

    def test_held_response(self):
        plain = random.Random(26).randbytes(768 * 1024)
        packed = tool("zstd", "-qc", data=plain)
        for cached in (False, True):
            for selected in (False, True):
                with self.subTest(cached=cached, selected=selected):
                    root = web_root(
                        {"page.html": plain, "page.html.zst": packed}
                        | {f"evict-{i}.html": PAGE for i in range(4)},
                        self.addCleanup,
                    )
                    sidecar = root / "page.html.zst"
                    cache = "max=2" if cached else "off"
                    nginx = Nginx(
                        f"zstd_static on; gzip_vary on; sendfile on; open_file_cache {cache};",
                        root,
                        self.addCleanup,
                        listen="sndbuf=8k",
                    )
                    if cached:
                        response = fetch(nginx.port, "/page.html", accept("zstd"), method="HEAD")
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.headers.get("content-encoding"), "zstd")
                        self.assertEqual(response.body, b"")
                        self.assertEqual(len(self.sidecar_fds(nginx, sidecar)), 1)

                    coding = "zstd" if selected else None
                    body = packed if selected else plain
                    headers = accept("zstd" if selected else "identity, zstd;q=0.5")
                    with connect(nginx.port, "/page.html", headers, receive_buffer=32768) as sock:
                        prefix = bytearray()
                        while b"\r\n\r\n" not in prefix:
                            part = sock.recv(4096)
                            self.assertTrue(part)
                            prefix.extend(part)
                        partial = Response(bytes(prefix))
                        self.assertEqual(int(partial.headers["content-length"]), len(body))
                        self.assertLess(len(partial.body), len(body))
                        active_file = sidecar if selected else root / "page.html"
                        self.assertEqual(len(self.sidecar_fds(nginx, active_file)), 1)
                        if cached:
                            # A cache-owned descriptor can stay open after the request
                            # releases it. Expel the entry while the response is held.
                            for index in range(4):
                                eviction = fetch(nginx.port, f"/evict-{index}.html")
                                self.assertEqual(eviction.status, 200)
                                self.assertEqual(eviction.body, PAGE)
                            self.assertEqual(len(self.sidecar_fds(nginx, active_file)), 1)
                        held = self.sidecar_fds(nginx, sidecar)
                        response = Response(bytes(prefix) + read_all(sock))

                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers.get("content-encoding"), coding)
                    self.assertEqual(vary(response), [b"Accept-Encoding"])
                    self.assertTrue(response.body == body)
                    wait_for(
                        lambda nginx=nginx, sidecar=sidecar: not self.sidecar_fds(nginx, sidecar),
                        "sidecar descriptor to close after the response",
                    )
                    nginx.stop()
                    self.assertEqual(len(held), int(selected))

    def test_replacement_at_same_uri(self):
        # Change the inode and content while holding the length and mtime equal.
        old_bytes = PACKED["zst"]
        new_bytes = b"uncompressed replacement".ljust(len(old_bytes), b" ")
        root = web_root({"page.html": PAGE, "page.html.zst": old_bytes}, self.addCleanup)
        nginx = Nginx(
            "zstd_static on; open_file_cache max=9; open_file_cache_valid 2s;",
            root,
            self.addCleanup,
        )
        uri = "/page.html"
        self.assertTrue(fetch(nginx.port, uri, accept("zstd")).body == old_bytes)
        sidecar = root / "page.html.zst"
        before = sidecar.stat()
        incoming = root / "replacement.zst"
        incoming.write_bytes(new_bytes)
        os.utime(incoming, ns=(before.st_atime_ns, before.st_mtime_ns))
        incoming.replace(sidecar)
        after = sidecar.stat()
        self.assertNotEqual(after.st_ino, before.st_ino)
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))

        def refreshed():
            response = fetch(nginx.port, uri, accept("zstd"))
            self.assertEqual(response.status, 200)
            if response.headers.get("content-encoding") == "zstd":
                self.assertTrue(response.body == old_bytes)
                return False
            self.assertNotIn("content-encoding", response.headers)
            self.assertTrue(response.body == PAGE)
            return True

        wait_for(refreshed, "open-file cache to revalidate the replacement")
        self.assertTrue(refreshed())


class Refused(unittest.TestCase):
    """What the two modules refuse too."""

    def message(self, http):
        with tempfile.TemporaryDirectory(prefix="autocompress-static-") as work:
            config = Path(work) / "nginx.conf"
            config.write_text(
                f"load_module {MODULE_SO}; pid {work}/pid; events {{}}\n"
                f"http {{ access_log off; server {{ listen unix:{work}/socket; {http} }} }}\n"
            )
            command = [NGINX_BIN, "-t", "-p", work, "-c", config, "-e", "stderr"]
            result = subprocess.run(command, capture_output=True, text=True, check=False)
        return result.returncode, result.stderr

    def test_values(self):
        for name in ("brotli_static", "zstd_static"):
            for http, reason in (
                (f"{name} sometimes;", 'invalid value "sometimes"'),
                (f"{name};", "invalid number of arguments"),
                (f"{name} on on;", "invalid number of arguments"),
                (f"{name} on; {name} off;", "directive is duplicate"),
                (f"location / {{ if ($arg_x) {{ {name} on; }} }}", "is not allowed here"),
            ):
                with self.subTest(http):
                    status, message = self.message(http)
                    self.assertEqual(status, 1)
                    self.assertIn(reason, message)
            for value in ("on", "OFF", "Always"):
                status, message = self.message(f"{name} {value};")
                self.assertEqual(status, 0, message)


if __name__ == "__main__":
    unittest.main()
