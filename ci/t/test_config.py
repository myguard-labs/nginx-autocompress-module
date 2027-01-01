"""How nginx's gzip directives reach this module: defaults, inheritance, override. And what
AUTOCOMPRESS_REPORT=1 with "nginx -t" says of the result."""

import base64
import contextlib
import hashlib
import json
import os
import random
import re
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import (
    GZIP,
    NGINX_BIN,
    Nginx,
    Response,
    connect,
    fetch,
    gunzip,
    read_all,
    unpacks_in_window,
    wait_for,
    web_root,
)
from test_cdn_check import brotli
from test_dictionaries import named

WORDS = ["alpha", "beta", "gamma", "delta", "<div>", "</div>", "=", "item"]
PAGE = " ".join(random.Random(0).choices(WORDS, k=8000)).encode()
NOISE = random.Random(1).randbytes(300_000)
SIZES = (6, 7, 19, 20, 1023, 1024)
# What nginx allows for gzip_window, and the power of two.
WINDOWS = {"512": 9, "1k": 10, "2k": 11, "4k": 12, "8k": 13, "16k": 14, "32k": 15}
# For each window something that comes back just inside it.
FAR = b"".join(NOISE[: (1 << bits) - 300] * 2 for bits in WINDOWS.values())


class Config(unittest.TestCase):
    def setUp(self):
        pages = {f"page.{suffix}": PAGE for suffix in ("html", "txt", "bin")}
        pages |= {f"{size}.html": PAGE[:size] for size in SIZES}
        self.root = web_root(pages | {"noise.html": NOISE, "far.html": FAR}, self.addCleanup)

    def start(self, server, outer=""):
        refs = "".join(
            f"location /ref{n}/ {{ alias {self.root}/; gzip on; gzip_comp_level {n}; }}\n"
            for n in range(1, 10)
        )
        self.nginx = Nginx(
            refs + server,
            self.root,
            self.addCleanup,
            listen="sndbuf=4k",
            outer=f"output_buffers 1 1m; {outer}",
        )
        self.refs = {n: self.packed(f"/ref{n}/page.html") for n in (2, 3, 5, 9)}
        # The levels must be tellable apart, or the tests below prove nothing.
        self.assertEqual(len(set(self.refs.values())), len(self.refs))

    def packed(self, path, arguments=""):
        """The compressed body, or None if the response is plain."""
        response = fetch(self.nginx.port, path + arguments, GZIP)
        self.assertEqual(response.status, 200)
        if "content-encoding" not in response.headers:
            return None
        name = path.rsplit("/", 1)[1]
        self.assertTrue(gunzip(response.body) == (self.root / name).read_bytes())
        return response.body

    def check(self, location, level, shortest, types, buffers=()):
        if level is None:
            self.assertIsNone(self.packed(f"{location}/page.html"))
            return
        self.assertTrue(self.packed(f"{location}/page.html") == self.refs[level])
        self.assertIsNone(self.packed(f"{location}/{shortest - 1}.html"))
        self.assertIsNotNone(self.packed(f"{location}/{shortest}.html"))
        for suffix in ("txt", "bin"):
            packed = self.packed(f"{location}/page.{suffix}")
            self.assertEqual(packed is not None, suffix in types, suffix)
        # More than the sockets take. The client reads nothing yet, so no buffer is used twice.
        start = len(self.nginx.module_log())
        number, size = buffers
        sock = connect(self.nginx.port, f"{location}/noise.html", GZIP, receive_buffer=4096)
        self.addCleanup(sock.close)
        wait_for(lambda: len(self.nginx.output_buffers(start)) >= number, "every buffer")
        self.assertTrue(gunzip(Response(read_all(sock)).body) == NOISE)
        self.assertEqual(self.nginx.output_buffers(start), [size] * number)

    def test_defaults(self):
        root = self.root
        self.start(f"location /d/ {{ alias {root}/; }} location /on/ {{ alias {root}/; gzip on; }}")
        self.check("/d", None, 0, ())
        self.check("/on", 2, 20, (), (32, 4096))

    def test_levels(self):
        """Level 1, nginx's default, runs as level 2 for all but small bodies; the
        others as they are."""
        self.start("")
        for page, first in (("page", 2), ("1024", 1)):
            with self.subTest(page):
                start = len(self.nginx.module_log())
                for level in range(1, 10):
                    self.packed(f"/ref{level}/{page}.html")
                log = "\n".join(self.nginx.module_log(start))
                self.assertEqual(
                    [int(level) for level in re.findall(r"compressor \w+, level (\d)", log)],
                    [first, *range(2, 10)],
                )

    def check_window(self, location, bits):
        """The body needs a window of 2**bits bytes, no larger and no smaller one."""
        packed = self.packed(f"{location}/far.html")
        self.assertTrue(unpacks_in_window(packed, bits), location)
        if bits > 9:  # the smallest that zlib has
            self.assertFalse(unpacks_in_window(packed, bits - 1), location)
        return len(packed)

    def test_windows(self):
        root = self.root
        self.start(
            f"location /default/ {{ alias {root}/; }}"
            + "".join(
                f"location /{size}/ {{ alias {root}/; gzip_window {size}; }}" for size in WINDOWS
            ),
            outer="gzip on;",
        )
        default = self.check_window("/default", 15)
        sizes = [self.check_window(f"/{size}", bits) for size, bits in WINDOWS.items()]
        self.assertEqual(sizes[-1], default)
        # Each larger window finds what the smaller ones do not.
        self.assertEqual(sizes, sorted(set(sizes), reverse=True))

    def test_window_inheritance_and_override(self):
        root = self.root
        self.start(
            f"""
            location /inherit/ {{ alias {root}/; }}
            location /own/ {{
                alias {root}/;
                gzip_window 32k;
                location /own/nested/ {{ alias {root}/; }}
                location /own/other/ {{ alias {root}/; gzip_window 1k; }}
            }}
            """,
            outer="gzip on; gzip_window 4k;",
        )
        for location, bits in (("inherit", 12), ("own", 15), ("own/nested", 15), ("own/other", 10)):
            with self.subTest(location):
                self.check_window(f"/{location}", bits)

    def test_small_buffers_are_1k(self):
        self.start(f"gzip on; gzip_buffers 3 512; location /s/ {{ alias {self.root}/; }}")
        self.check("/s", 2, 20, (), (3, 1024))

    def test_inheritance_and_override(self):
        root = self.root
        self.start(
            f"""
            location /inherit/ {{ alias {root}/; }}
            location /override/ {{
                alias {root}/;
                gzip off;
                location /override/nested/ {{ alias {root}/; }}
                location /override/on/ {{ alias {root}/; gzip on; }}
                location /override/if/ {{ alias {root}/; if ($arg_gzip) {{ gzip on; }} }}
            }}
            location /own/ {{
                alias {root}/;
                gzip_comp_level 9;
                gzip_min_length 7;
                gzip_buffers 5 4k;
                gzip_types application/octet-stream;
                location /own/nested/ {{ alias {root}/; }}
            }}
            location /any/ {{
                alias {root}/;
                gzip_types *;
                location /any/nested/ {{ alias {root}/; }}
            }}
            """,
            outer="""
            gzip on;
            gzip_comp_level 5;
            gzip_min_length 1k;
            gzip_buffers 3 2k;
            gzip_types text/plain;
            """,
        )
        self.check("/inherit", 5, 1024, ("txt",), (3, 2048))
        self.check("/override", None, 0, ())
        self.check("/override/nested", None, 0, ())
        self.check("/override/on", 5, 1024, ("txt",), (3, 2048))
        self.check("/override/if", None, 0, ())
        self.assertTrue(self.packed("/override/if/page.html", "?gzip=1") == self.refs[5])
        self.check("/own", 9, 7, ("bin",), (5, 4096))
        self.check("/own/nested", 9, 7, ("bin",), (5, 4096))
        self.check("/any", 5, 1024, ("txt", "bin"), (3, 2048))
        self.check("/any/nested", 5, 1024, ("txt", "bin"), (3, 2048))

    def test_every_type_from_the_http_block(self):
        self.start(f"location /s/ {{ alias {self.root}/; }}", outer="gzip on; gzip_types *;")
        self.check("/s", 2, 20, ("txt", "bin"), (32, 4096))

    def test_server_overrides_http(self):
        self.start(
            f"gzip_comp_level 3; gzip_buffers 4 8k; location /s/ {{ alias {self.root}/; }}",
            outer="gzip on; gzip_comp_level 5; gzip_buffers 3 2k;",
        )
        self.check("/s", 3, 20, (), (4, 8192))


CODINGS = ["zstd", "br", "gzip", "deflate"]
SWITCHES = ("autocompress", "gzip", "brotli", "zstd")


@contextlib.contextmanager
def stdout_to(file):
    """Gives fd 1, which a server from harness.py inherits, to `file`."""
    sys.stdout.flush()
    saved = os.dup(1)
    os.dup2(file.fileno(), 1)
    try:
        yield
    finally:
        os.dup2(saved, 1)
        os.close(saved)


def static(gzip="off", br="off", zstd="off", bypass=False):
    """What a report must say of the static controls of a block."""
    return {"gzip": gzip, "br": br, "zstd": zstd, "dictionary_bypass": bypass}


# What a request can change in a block with `autocompress on`, in the order of the report.
AUTOMATIC = (
    "status type length headers accept-encoding breach-guard gzip-conditions memory load".split()
)


def depends(mode, codings, block):
    """The words for a block of records(), which have no bypass. Only "autocompress on" has the
    breach guard without a directive."""
    if mode == "off":
        words = []
    elif mode == "automatic":
        words = list(AUTOMATIC)
    else:
        words = ["status", "type", "length", "headers", "accept-encoding"]
        words += ["gzip-conditions"] if "gzip" in codings else []
        words += ["memory"] if {"br", "zstd"} & set(codings) else []
    return words + (["block"] if block in ("if", "limit_except") else [])


def records(table, replaced=()):
    """What a report must say, from one line for each block. A `*` is every coding, and
    a `-` nothing, or for a switch that there is no directive. No block has a static
    control. In those of `replaced`, gzip is on and this module does its work."""

    def record(location, block, mode, *rest):
        *switches, codings, codings_from, excluded = rest
        every = ",".join(CODINGS)
        reasons = excluded.replace("*", f"dcz,dcb,{every}")
        codings = [] if codings == "-" else codings.replace("*", every).split(",")
        return {
            "location": None if location == "-" else location,
            "match": None if location == "-" else "prefix",
            "block": block,
            "mode": mode,
            "switches": {
                name: ["off", "default"] if switch == "-" else switch.split(":")
                for name, switch in zip(SWITCHES, switches, strict=True)
            },
            "codings": codings,
            "codings_from": None if codings_from == "-" else codings_from,
            "excluded": {
                name: why
                for names, _, why in (group.partition("=") for group in reasons.split(";"))
                for name in names.split(",")
            },
            "static": static(),
            "filters": {
                "gzip": "replaced" if location in replaced else "off",
                "brotli": "absent",
                "zstd": "absent",
            },
            "decompress": ["off", "default"],
            "depends_on_request": depends(mode, codings, block),
        }

    return [record(*line.split()) for line in table.strip().splitlines()]


class Report(unittest.TestCase):
    """AUTOCOMPRESS_REPORT=1 nginx -t."""

    def setUp(self):
        self.root = web_root({"page.html": PAGE}, self.addCleanup)

    def start(self, server, outer=""):
        self.nginx = Nginx(server, self.root, self.addCleanup, outer=outer)
        self.config = self.nginx.work / "nginx.conf"

    def run_nginx(self, *arguments, report="1", stdout=subprocess.PIPE, command=()):
        """What nginx prints for the configuration of the running one. `command` starts it."""
        # What ci/run.sh knows as NGINX is a list of sockets for nginx.
        env = {
            name: value
            for name, value in os.environ.items()
            if name not in ("NGINX", "AUTOCOMPRESS_REPORT")
        }
        if report is not None:
            env["AUTOCOMPRESS_REPORT"] = report
        work = self.nginx.work
        return subprocess.run(
            [*command, NGINX_BIN, *arguments, "-p", work, "-c", self.config, "-e", "stderr"],
            env=env,
            stdout=stdout,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    def report(self):
        """The records, each without what is the same in all of them."""
        result = self.run_nginx("-t")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.run_nginx("-t").stdout, result.stdout)
        records = [json.loads(line) for line in result.stdout.splitlines()]
        lines = self.config.read_text().splitlines()
        for record in records:
            self.assertEqual(record.pop("report"), 1)
            file, _, line = record.pop("at").rpartition(":")
            self.assertEqual(file, str(self.config))
            self.assertIn("server {", lines[int(line) - 1])
        return records

    def check(self, table, arguments=None, replaced=()):
        """Compares the records with the literal ones, and each with real responses.
        `arguments` has what makes an "if" block hold, by location."""
        found, wanted = self.report(), records(table, replaced)
        for record in found:
            self.assertEqual(record.pop("server"), "tested")
        self.assertEqual([r["location"] for r in found], [r["location"] for r in wanted])
        for record, expected in zip(found, wanted, strict=True):
            location, block = expected["location"], expected["block"]
            with self.subTest(location=location, block=block):
                self.assertEqual(record, expected)
                path = f"{location or '/'}page.html"
                if block == "if":
                    path += arguments[location]
                for coding in CODINGS:
                    response = fetch(self.nginx.port, path, {"Accept-Encoding": coding})
                    self.assertEqual(response.status, 200)
                    self.assertEqual(
                        response.headers.get("content-encoding"),
                        coding if coding in record["codings"] else None,
                        coding,
                    )

    def test_automatic(self):
        """Every reason that a site can write, inherited, overridden and set back."""
        alias = f"alias {self.root}/;"
        self.start(
            f"""
            server_name tested other.example;
            autocompress on;
            location /gzip/ {{
                {alias} gzip off;
                location /gzip/in/ {{ {alias} }}
                location /gzip/on/ {{ {alias} autocompress on; }}
            }}
            location /br/ {{ {alias} brotli off; }}
            location /off/ {{ {alias} autocompress off; if ($arg_on) {{ autocompress on; }} }}
            location /some/ {{
                {alias} autocompress_codings all -zstd;
                location /some/in/ {{ {alias} zstd off; }}
            }}
            """
        )
        self.check(
            """
            -         server   automatic on:here  -         -        -        *                 default dcz,dcb=no-dictionary
            /gzip/    location off       on:above off:here  -        -        -                 -       *=gzip-off
            /gzip/in/ location off       on:above off:above -        -        -                 -       *=gzip-off
            /gzip/on/ location automatic on:here  off:above -        -        *                 default dcz,dcb=no-dictionary
            /br/      location automatic on:above -         off:here -        zstd,gzip,deflate default dcz=no-dictionary;br,dcb=brotli-off
            /off/     location off       off:here -         -        -        -                 -       *=not-enabled
            /off/     if       automatic on:here  -         -        -        *                 default dcz,dcb=no-dictionary
            /some/    location automatic on:above -         -        -        br,gzip,deflate   here    dcz,dcb=no-dictionary;zstd=not-listed
            /some/in/ location automatic on:above -         -        off:here br,gzip,deflate   above   dcz,zstd=zstd-off;dcb=no-dictionary
            """,
            {"/off/": "?on=1"},
        )

    def test_old_directives(self):
        alias = f"alias {self.root}/;"
        self.start(
            f"""
            server_name tested;
            brotli on;
            location /gzip/ {{ {alias} brotli off; }}
            location /both/ {{ {alias} gzip off; zstd on; }}
            location /none/ {{ {alias} gzip off; brotli off; }}
            """,
            outer="gzip on;",
        )
        self.check(
            """
            -      server   legacy - on:above on:here  -       br,gzip - dcz,dcb,zstd,deflate=not-enabled
            /gzip/ location gzip   - on:above off:here -       gzip    - dcz,dcb,zstd,br,deflate=not-enabled
            /both/ location legacy - off:here on:above on:here zstd,br - dcz,dcb=no-dictionary;gzip,deflate=not-enabled
            /none/ location off    - off:here off:here -       -       - *=not-enabled
            """,
            replaced=("-", "/gzip/"),
        )

    def test_depends_on_request(self):
        """Each word that one request can show: a request that gets the body packed, and
        one that differs in that respect and gets it as it is."""
        files = {"page.html": PAGE, "page.html.gz": b"gz", "tiny.html": b"<p>", "page.bin": PAGE}
        self.root = web_root(files, self.addCleanup)
        (self.root / "dir").mkdir()
        alias = f"alias {self.root}/;"
        self.start(
            f"""
            server_name tested;
            location /auto/ {{
                {alias} autocompress on; autocompress_bypass $arg_plain;
                add_header Cache-Control $arg_cc;
                if ($arg_if) {{ autocompress off; }}
            }}
            location /gzip/ {{ {alias} gzip on; }}
            location /br/ {{ {alias} brotli on; }}
            location /static/ {{ {alias} gzip_static on; }}
            location /off/ {{ {alias} }}
            """
        )
        words = {(r["location"], r["block"]): r["depends_on_request"] for r in self.report()}
        plain = ["status", "type", "length", "headers", "accept-encoding"]
        guarded = [*plain, "bypass", "breach-guard", "gzip-conditions", "memory", "load"]
        self.assertEqual(
            words,
            {
                (None, "server"): [],
                ("/auto/", "location"): guarded,
                ("/auto/", "if"): ["block"],
                ("/gzip/", "location"): [*plain, "gzip-conditions"],
                ("/br/", "location"): [*plain, "memory"],
                ("/static/", "location"): ["accept-encoding", "gzip-conditions"],
                ("/off/", "location"): [],
            },
        )

        def coding(path, headers=(), version="1.1"):
            headers = {"Accept-Encoding": "gzip", **dict(headers)}
            response = fetch(self.nginx.port, path, headers, version=version)
            return response.headers.get("content-encoding")

        page = "/auto/page.html"
        self.assertEqual(coding(page), "gzip")
        for word, path, headers, version in (
            # A redirect to the directory, with a page as its body.
            ("status", "/auto/dir", {}, "1.1"),
            ("type", "/auto/page.bin", {}, "1.1"),
            ("length", "/auto/tiny.html", {}, "1.1"),
            ("headers", page + "?cc=no-transform", {}, "1.1"),
            ("accept-encoding", page, {"Accept-Encoding": "identity"}, "1.1"),
            ("bypass", page + "?plain=1", {}, "1.1"),
            ("breach-guard", page, {"Cookie": "a=b"}, "1.1"),
            ("gzip-conditions", page, {}, "1.0"),
            ("block", page + "?if=1", {}, "1.1"),
        ):
            with self.subTest(word):
                self.assertIsNone(coding(path, headers, version))
        self.assertEqual(coding("/static/page.html"), "gzip")
        self.assertIsNone(coding("/static/page.html", {"Accept-Encoding": "identity"}))
        self.assertIsNone(coding("/static/page.html", version="1.0"))

    def test_static_controls(self):
        """What the static module serves, merged, against real responses. Nothing compresses
        here, so a coding comes from a sidecar or not at all."""
        frame = b"\x28\xb5\x2f\xfd\x20\x02\x11\x00\x00hi"
        sidecars = {"page.html": PAGE, "page.html.gz": b"gz", "page.html.br": b"br"}
        self.root = web_root({**sidecars, "page.html.zst": frame}, self.addCleanup)
        wanted = {
            None: static(),
            "/gzip/": static(gzip="on"),
            "/gzip/in/": static(gzip="on"),
            "/br/": static(gzip="on", br="on"),
            "/zstd/": static(zstd="on", bypass=True),
            "/zstd/in/": static(bypass=True),
            "/always/": static(br="always"),
        }
        alias = f"alias {self.root}/;"
        self.start(
            f"""
            server_name tested;
            location /gzip/ {{
                {alias} gzip_static on;
                location /gzip/in/ {{ {alias} }}
            }}
            location /br/ {{ {alias} gzip_static on; brotli_static on; }}
            location /zstd/ {{
                {alias} zstd_static on; zstd_static_dict_bypass on;
                location /zstd/in/ {{ {alias} zstd_static off; }}
            }}
            location /always/ {{ {alias} brotli_static always; }}
            """
        )
        found = self.report()
        self.assertEqual({r["location"]: r["static"] for r in found}, wanted)
        for location, controls in wanted.items():
            for coding in ("gzip", "br", "zstd"):
                with self.subTest(location=location, coding=coding):
                    path = f"{location or '/'}page.html"
                    response = fetch(self.nginx.port, path, {"Accept-Encoding": coding})
                    self.assertEqual(response.status, 200)
                    served = "br" if controls["br"] == "always" else None
                    if controls[coding] == "on":
                        served = coding
                    self.assertEqual(response.headers.get("content-encoding"), served)

    def dictionaries(self):
        """Blocks with and without a dictionary, and with every value that no report has: each
        has "hidden" in it."""
        self.dictionary = PAGE[:20_000] + b"the dictionary"
        self.root = web_root(
            {"page.html": PAGE, "hidden-dictionary.dict": self.dictionary}, self.addCleanup
        )
        alias = f"alias {self.root}/;"
        file = f"zstd_dcz_dict_file {self.root}/hidden-dictionary.dict;"
        self.start(
            f"""
            server_name tested;
            zstd_dcz_assume_secure_transport on;
            location /auto/ {{
                {alias} autocompress on; {file}
                autocompress_bypass $http_x_hidden_predicate;
                zstd_bypass_vary X-Hidden-Header;
                gzip_types application/x-hidden-type;
            }}
            location /old/ {{
                {alias} zstd on; {file}
                zstd_types application/x-hidden-zstd-type;
                zstd_bypass $cookie_hidden_bypass;
                zstd_bypass_vary X-Hidden-Old;
            }}
            location /out/ {{ {alias} autocompress on; {file} autocompress_codings all -dcz; }}
            """
        )

    def test_unpacking(self):
        """autocompress_decompress in each block, against what a client without br gets."""
        body = PAGE * 100
        root = web_root({"page.html.br": brotli(body)}, self.addCleanup)
        alias = f"alias {root}/;"
        words = "status length headers accept-encoding memory".split()
        on, off = "autocompress_decompress on;", "autocompress_decompress off;"
        for outer, server, inherited in (
            ("", "", ["off", "default"]),
            (on, "", ["on", "above"]),
            (on, off, ["off", "here"]),
            ("", on, ["on", "here"]),
        ):
            above = [inherited[0], "default" if inherited[1] == "default" else "above"]
            wanted = {
                None: inherited,
                "/none/": above,
                "/on/": ["on", "here"],
                "/on/in/": ["on", "above"],
                "/off/": ["off", "here"],
                "/off/in/": ["off", "above"],
            }
            self.start(
                f"""
                {server} brotli_static always;
                location /none/ {{ {alias} }}
                location /on/ {{ {alias} {on} location /on/in/ {{ {alias} }} }}
                location /off/ {{ {alias} {off} location /off/in/ {{ {alias} }} }}
                """,
                outer=outer,
            )
            records = self.report()
            found = {record["location"]: record["decompress"] for record in records}
            self.assertEqual(found, wanted)
            for record in records:
                location, unpacks = record["location"], record["decompress"][0] == "on"
                with self.subTest(outer=outer, server=server, location=location):
                    self.assertEqual(record["depends_on_request"], words if unpacks else [])
                    if location:
                        response = fetch(self.nginx.port, f"{location}page.html")
                        self.assertEqual(response.status, 200)
                        self.assertEqual(
                            response.headers.get("content-encoding"), None if unpacks else "br"
                        )
                        self.assertEqual(response.body, body if unpacks else brotli(body))

    def test_unpacking_beside_compression(self):
        """Where a location compresses as well, the report has the words of both; where it
        only unpacks, those of unpacking, whatever the hint and the CPU budget say."""
        root = web_root({"page.html": PAGE}, self.addCleanup)
        both = f"alias {root}/; autocompress_decompress on; autocompress_upstream_hint on;"
        self.start(
            f"""
            autocompress_cpu_budget 10%;
            location /on/ {{ {both} autocompress on; }}
            location /off/ {{ {both} autocompress off; }}
            """
        )
        found = {
            record["location"]: (record["decompress"], record["depends_on_request"])
            for record in self.report()
            if record["location"]
        }
        compressed = (
            "status type length headers accept-encoding breach-guard gzip-conditions memory "
            "load upstream-hint cpu-budget"
        )
        unpacked = "status length headers accept-encoding memory"
        self.assertEqual(
            found,
            {
                "/on/": (["on", "here"], compressed.split()),
                "/off/": (["on", "here"], unpacked.split()),
            },
        )

    def test_dictionaries(self):
        self.dictionaries()
        found = {r["location"]: r for r in self.report()}
        for location, codings, reason, dcb, word in (
            ("/auto/", ["dcz", "dcb", *CODINGS], None, None, True),
            ("/old/", ["dcz", "zstd"], None, "not-enabled", True),
            ("/out/", CODINGS, "not-listed", "not-listed", False),
        ):
            with self.subTest(location):
                record = found[location]
                self.assertEqual(record["codings"], codings)
                self.assertEqual(record["excluded"].get("dcz"), reason)
                self.assertEqual(record["excluded"].get("dcb"), dcb)
                self.assertEqual("dictionary" in record["depends_on_request"], word)
                for available, coding in ((named(self.dictionary), "dcz"), (None, "zstd")):
                    headers = {"Accept-Encoding": "zstd, dcz"}
                    if available:
                        headers["Available-Dictionary"] = available
                    response = fetch(self.nginx.port, f"{location}page.html", headers)
                    self.assertEqual(
                        response.headers.get("content-encoding"), coding if word else "zstd"
                    )

    def test_dcz_and_dcb(self):
        """Both codings with a dictionary, in the order that the location prefers, and why one
        is not there. A client that takes all of them gets the first one that is named."""
        small = PAGE[:20_000] + b"the dictionary"
        # The tables for dcb of all dictionaries have 64 MiB. That of the first of these two
        # takes more than half, so Brotli gets none for the second.
        filler, large = (random.Random(seed).randbytes(9 << 20) for seed in (2, 3))
        files = {"page.html": PAGE, "small.dict": small}
        self.root = web_root({**files, "filler.dict": filler, "large.dict": large}, self.addCleanup)
        alias = f"alias {self.root}/;"
        small_file = f"zstd_dcz_dict_file {self.root}/small.dict;"
        filler_file = f"zstd_dcz_dict_file {self.root}/filler.dict;"
        large_file = f"zstd_dcz_dict_file {self.root}/large.dict;"
        auto = f"autocompress on; {small_file}"
        old = f"brotli on; zstd on; {small_file}"
        both = {"dcz": None, "dcb": None}
        # For each location: its directives, its dictionary, the codings and the reasons.
        wanted = {
            "/filler/": (
                f"autocompress on; {filler_file}",
                filler,
                ["dcz", "dcb", *CODINGS],
                both,
            ),
            "/both/": (auto, small, ["dcz", "dcb", *CODINGS], both),
            "/dcb-first/": (
                f"{auto} autocompress_codings dcb dcz br gzip;",
                small,
                ["dcb", "dcz", "br", "gzip"],
                both,
            ),
            "/only-dcb/": (
                f"{auto} autocompress_codings dcb br gzip;",
                small,
                ["dcb", "br", "gzip"],
                {"dcz": "not-listed", "dcb": None},
            ),
            "/only-dcz/": (
                f"{auto} autocompress_codings all -dcb;",
                small,
                ["dcz", *CODINGS],
                {"dcz": None, "dcb": "not-listed"},
            ),
            "/zstd-off/in/": (
                f"zstd off; {small_file}",
                small,
                ["dcb", "br", "gzip", "deflate"],
                {"dcz": "zstd-off", "dcb": None},
            ),
            "/brotli-off/in/": (
                f"brotli off; {small_file}",
                small,
                ["dcz", "zstd", "gzip", "deflate"],
                {"dcz": None, "dcb": "brotli-off"},
            ),
            "/neither/": (
                "autocompress on;",
                small,
                CODINGS,
                {"dcz": "no-dictionary", "dcb": "no-dictionary"},
            ),
            "/large/": (
                f"autocompress on; {large_file}",
                large,
                ["dcz", *CODINGS],
                {"dcz": None, "dcb": "no-dictionary"},
            ),
            "/old/": (old, small, ["dcz", "dcb", "zstd", "br"], both),
            "/old-brotli/": (
                f"brotli on; {small_file}",
                small,
                ["br"],
                {"dcz": "not-enabled", "dcb": "not-enabled"},
            ),
            "/old-zstd/": (
                f"zstd on; {small_file}",
                small,
                ["dcz", "zstd"],
                {"dcz": None, "dcb": "not-enabled"},
            ),
            "/old-large/": (
                f"brotli on; zstd on; {large_file}",
                large,
                ["dcz", "zstd", "br"],
                {"dcz": None, "dcb": "no-dictionary"},
            ),
        }
        locations = ""
        for location, (directives, *_) in wanted.items():
            block = f"location {location} {{ {alias} {directives} }}"
            if location.endswith("/in/"):
                # An "off" beside "autocompress on" in one block does not count.
                outer = location.removesuffix("in/")
                block = f"location {outer} {{ autocompress on; {block} }}"
            locations += f"{block}\n"
        self.start(f"server_name tested; zstd_dcz_assume_secure_transport on;\n{locations}")
        found = {r["location"]: r for r in self.report()}
        for location, (_, dictionary, codings, reasons) in wanted.items():
            with self.subTest(location):
                record = found[location]
                self.assertEqual(record["codings"], codings)
                self.assertEqual({k: record["excluded"].get(k) for k in reasons}, reasons)
                first = codings[0] if codings[0] in ("dcz", "dcb") else None
                self.assertEqual("dictionary" in record["depends_on_request"], first is not None)
                headers = {
                    "Accept-Encoding": "dcb, dcz, br, zstd",
                    "Available-Dictionary": named(dictionary),
                }
                response = fetch(self.nginx.port, f"{location}page.html", headers)
                got = response.headers.get("content-encoding")
                if first is None:
                    self.assertNotIn(got, ("dcz", "dcb"))
                else:
                    self.assertEqual(got, first)

    def test_dictionary_and_sidecar(self):
        """The bypass of a sidecar for a dictionary needs a block that can send dcz: only
        there does the header change the answer."""
        frame = b"\x28\xb5\x2f\xfd\x20\x02\x11\x00\x00hi"
        dictionary = PAGE[:20_000] + b"the dictionary"
        self.root = web_root(
            {"page.html": PAGE, "page.html.zst": frame, "a.dict": dictionary}, self.addCleanup
        )
        alias = f"alias {self.root}/;"
        self.start(
            f"""
            server_name tested;
            zstd_dcz_assume_secure_transport on;
            zstd_dcz_dict_file {self.root}/a.dict;
            zstd_static on;
            zstd_static_dict_bypass on;
            location /zstd/ {{ {alias} zstd on; }}
            location /br/ {{ {alias} brotli on; }}
            location /gzip/ {{ {alias} gzip on; }}
            location /off/ {{ {alias} }}
            """
        )
        found = {r["location"]: r for r in self.report()}
        headers = {"Accept-Encoding": "zstd, dcz", "Available-Dictionary": named(dictionary)}
        for location, coding in (
            ("/zstd/", "dcz"),
            ("/br/", "zstd"),
            ("/gzip/", "zstd"),
            ("/off/", "zstd"),
        ):
            with self.subTest(location):
                record = found[location]
                self.assertEqual(record["static"], static(zstd="on", bypass=True))
                self.assertEqual("dictionary" in record["depends_on_request"], coding == "dcz")
                response = fetch(self.nginx.port, f"{location}page.html", headers)
                self.assertEqual(response.headers.get("content-encoding"), coding)

    def test_no_configured_values(self):
        """Not what a request is tested against, no dictionary, and no list of types."""
        self.dictionaries()
        result = self.run_nginx("-t")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"bypass"', result.stdout)
        self.assertIn('"dictionary"', result.stdout)
        digest = hashlib.sha256(self.dictionary)
        for value in ("hidden", digest.hexdigest(), base64.b64encode(digest.digest()).decode()):
            with self.subTest(value):
                self.assertNotIn(
                    value, result.stdout.lower() if value == "hidden" else result.stdout
                )

    @unittest.skipUnless(Path(NGINX_BIN).name == "angie", "only Angie has combined locations")
    def test_combined_locations(self):
        """One record for each name, with the same settings."""
        self.start("server_name tested; location =/one /two { autocompress on; }")
        found = self.report()
        self.assertEqual(
            [(r["match"], r["location"]) for r in found],
            [(None, None), ("exact", "/one"), ("prefix", "/two")],
        )
        for record in found[1:]:
            self.assertEqual((record["mode"], record["codings"]), ("automatic", CODINGS))

    def test_places(self):
        """Each kind of location and block, in the order of the file."""
        self.start(
            r"""
            if ($arg_x) { set $y 1; }
            location / {
                location /in { limit_except GET { deny all; } if ($arg_z) { gzip on; } }
            }
            location = /exact { }
            location ^~ /first { }
            location ~ \.php$ { }
            location ~* "a\"b|$" { }
            location @name { }
            """,
            outer=f"server {{ listen unix:{self.root}/socket; server_name one two; }}",
        )
        self.assertEqual(
            [
                tuple(r[key] for key in ("server", "block", "match", "location"))
                for r in self.report()
            ],
            [
                ("one", "server", None, None),
                ("", "server", None, None),
                ("", "if", None, None),
                ("", "location", "prefix", "/"),
                ("", "location", "prefix", "/in"),
                ("", "limit_except", "prefix", "/in"),
                ("", "if", "prefix", "/in"),
                ("", "location", "exact", "/exact"),
                ("", "location", "no-regex", "/first"),
                ("", "location", "regex", r"\.php$"),
                ("", "location", "regex", 'a"b|$'),
                ("", "location", "named", "@name"),
            ],
        )

    def test_names_that_begin_with_a_dollar(self):
        """A regular expression, and a variable where nginx has such locations: there, a
        request that sets it gets this location."""
        self.start("location ~ $arg_v { } location $arg_v { return 204; }")
        status = fetch(self.nginx.port, "/page.html?v=1").status
        self.assertIn(status, (200, 204))
        self.assertEqual(
            [(r["match"], r["location"]) for r in self.report()[1:]],
            [("regex", "$arg_v"), ("variable" if status == 204 else "prefix", "$arg_v")],
        )

    def test_only_when_asked(self):
        """Without the variable, nginx prints what it always did."""
        self.start("autocompress on;")
        asked = self.run_nginx("-t")
        self.assertEqual(len(asked.stdout.splitlines()), 1)
        for value in (None, "", "0"):
            with self.subTest(value):
                result = self.run_nginx("-t", report=value)
                self.assertEqual((result.returncode, result.stdout), (0, ""))
                self.assertEqual(result.stderr, asked.stderr)

    def test_start_and_reload(self):
        """Only a configuration test prints: not a start or a reload with the variable set."""
        with tempfile.TemporaryFile() as output:
            with mock.patch.dict(os.environ, {"AUTOCOMPRESS_REPORT": "1"}), stdout_to(output):
                self.start("autocompress on;")
            master = self.nginx.process.pid
            worker = self.nginx.worker()
            os.kill(master, signal.SIGHUP)
            wait_for(
                lambda: self.nginx.workers() and worker not in self.nginx.workers(),
                "the reload",
            )
            response = fetch(self.nginx.port, "/page.html", {"Accept-Encoding": "gzip"})
            self.assertEqual(response.headers.get("content-encoding"), "gzip")
            output.seek(0)
            self.assertEqual(output.read(), b"")

    def test_refused_configuration(self):
        """The report is of a configuration that nginx takes, or there is none. The errors are
        one of the parser, one of a merge and one after all merges."""
        self.start("autocompress on;")
        good = self.config.read_text()
        for wrong in (
            "server { listen 127.0.0.1:1; autocompress maybe; }",
            "server { listen 127.0.0.1:1; proxy_busy_buffers_size 1m; }",
            "server { listen 127.0.0.1:1; add_header X $autocompress_no_such; }",
        ):
            with self.subTest(wrong):
                self.config.write_text(good.rstrip().removesuffix("}") + wrong + "\n}\n")
                result = self.run_nginx("-t")
                self.assertEqual((result.returncode, result.stdout), (1, ""))
                self.assertIn("[emerg]", result.stderr)

    def test_failed_write(self):
        self.start("autocompress on;")
        with open("/dev/full", "w") as full:
            result = self.run_nginx("-t", stdout=full)
        self.assertEqual(result.returncode, 1)
        self.assertIn("autocompress: cannot write the report", result.stderr)

    def test_closed_stdout(self):
        """No file of this configuration gets the free descriptor."""
        self.start("autocompress on;")
        text, changed = re.subn(
            r"(?m)^(\s*)error_log [^;]*;", r"\1error_log stderr;", self.config.read_text()
        )
        self.assertEqual(changed, 1)
        self.config.write_text(text)
        self.assertEqual(self.run_nginx("-t").returncode, 0)
        result = self.run_nginx("-t", command=("sh", "-c", 'exec "$@" >&-', "sh"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("autocompress: cannot write the report", result.stderr)


if __name__ == "__main__":
    unittest.main()
