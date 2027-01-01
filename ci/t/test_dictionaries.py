"""The dictionaries of zstd_dcz_dict_file (RFC 9842) and zstd_dict_file: which request gets a
body with one, and that a client with that dictionary can read it."""

import base64
import ctypes
import ctypes.util
import gzip
import hashlib
import os
import random
import signal
import socket
import ssl
import subprocess
import threading
import unittest
from pathlib import Path

from codings import Brotli, function
from harness import (
    Nginx,
    Response,
    Upstream,
    connect,
    fetch,
    free_port,
    gunzip,
    read_all,
    wait_for,
    web_root,
)

NOISE = random.Random(1).randbytes(2400).hex()
WORDS = [NOISE[at : at + 12] for at in range(0, len(NOISE), 12)]


def text(seed, words):
    return " ".join(random.Random(seed).choices(WORDS, k=words)).encode()


DICTIONARY = text(2, 6000)
OTHER = text(3, 6000)
# Mostly what is in the dictionary, as the next version of a file is.
PAGE = DICTIONARY[:20_000] + text(4, 100) + DICTIONARY[30_000:50_000]
MAGIC = bytes.fromhex("5e2a4d1820000000")
# What goes before a dcb body (RFC 9842, section 4).
DCB_MAGIC = b"\xffDCB"
VARY = "Available-Dictionary, Sec-Fetch-Site"


def named(content):
    return f":{base64.b64encode(hashlib.sha256(content).digest()).decode()}:"


# The Available-Dictionary of a client that has DICTIONARY.
HAS = named(DICTIONARY)


def compress(plain):
    """A zstd frame made without a dictionary."""
    return subprocess.run(["zstd", "-qc"], input=plain, capture_output=True, check=True).stdout


def unzstd(packed, dictionary=b""):
    """Unpacks a body with libzstd, which skips what goes before a dcz body."""
    library = ctypes.CDLL(ctypes.util.find_library("zstd"))
    size = ctypes.c_size_t
    library.ZSTD_createDCtx.restype = ctypes.c_void_p
    library.ZSTD_decompress_usingDict.restype = size
    context = ctypes.c_void_p(library.ZSTD_createDCtx())
    out = ctypes.create_string_buffer(1 << 20)
    length = library.ZSTD_decompress_usingDict(
        context, out, size(len(out)), packed, size(len(packed)), dictionary, size(len(dictionary))
    )
    library.ZSTD_freeDCtx(context)
    if library.ZSTD_isError(size(length)):
        raise ValueError("libzstd cannot unpack it")
    return out.raw[:length]


def unbrotli(packed, dictionary=b""):
    """Unpacks a whole Brotli stream with the libbrotlidec of the system, which is not the copy
    in the module."""
    stream = Brotli()
    if dictionary:
        # 0 is a raw dictionary. The library keeps the pointer, so the bytes have to stay.
        attach = function(
            "brotlidec",
            "BrotliDecoderAttachDictionary",
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_size_t,
            ctypes.c_char_p,
        )
        if not attach(stream.state, 0, len(dictionary), dictionary):
            raise RuntimeError("libbrotlidec does not take the dictionary")
    plain = stream.decompress(packed, 1 << 20)
    if not stream.eof or stream.unused_data:
        raise ValueError("not exactly one complete stream")
    return plain


def announces_length(frame):
    """Whether the header of a zstd frame has the length of the body."""
    return frame[4] >> 5 != 0


def vary_of(response):
    """The values of all lines, sorted."""
    lines = response.raw.partition(b"\r\n\r\n")[0].decode().split("\r\n")
    return sorted(line[6:] for line in lines if line.startswith("Vary: "))


def headers_of(accept, available=(), site=None):
    pairs = [("Accept-Encoding", accept)] if accept is not None else []
    pairs += [("Available-Dictionary", value) for value in available]
    return pairs + ([("Sec-Fetch-Site", site)] if site else [])


LISTS = (
    ("all", "all"),
    ("no-dcb", "all -dcb"),
    ("no-br", "all -br"),
    ("no-dcz", "all -dcz"),
    ("no-zstd", "all -zstd"),
    ("older", "br zstd"),
    ("dcb", "dcb"),
    ("dcb-first", "dcb dcz"),
    ("dcz-first", "dcz dcb"),
    ("zstd-no-dcz", "zstd dcb -dcz"),
)
OFFERED = {
    "all": ("dcz", "dcb", "dcz"),
    "no-dcb": ("dcz", None, "dcz"),
    "no-br": ("dcz", None, "dcz"),
    "no-dcz": (None, None, None),
    "no-zstd": ("dcz", "dcb", "dcz"),
    "older": ("dcz", None, "dcz"),
    "dcb": (None, "dcb", "dcb"),
    "dcb-first": ("dcz", "dcb", "dcb"),
    "dcz-first": ("dcz", "dcb", "dcz"),
    "zstd-no-dcz": (None, "dcb", "dcb"),
}


class Case(unittest.TestCase):
    def dcz(self, response, dictionary=DICTIONARY, name=None):
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), "dcz")
        body = response.body
        self.assertEqual(body[:40], MAGIC + (name or hashlib.sha256(dictionary).digest()))
        self.assertTrue(unzstd(body, dictionary) == PAGE)
        # A raw dictionary can decode to different bytes without a decoder error.
        wrong = DICTIONARY if dictionary == OTHER else OTHER
        try:
            decoded = unzstd(body, wrong)
        except ValueError:
            return
        self.assertNotEqual(decoded, PAGE)

    def dcb(self, response, dictionary=DICTIONARY):
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), "dcb")
        body = response.body
        self.assertEqual(body[:36], DCB_MAGIC + hashlib.sha256(dictionary).digest())
        self.assertTrue(unbrotli(body[36:], dictionary) == PAGE)
        wrong = DICTIONARY if dictionary == OTHER else OTHER
        try:
            decoded = unbrotli(body[36:], wrong)
        except ValueError:
            return
        self.assertFalse(decoded == PAGE, "made without the dictionary")

    def coded(self, response, coding):
        """The page in this coding, a dictionary coding too. None is no coding."""
        if coding in ("dcz", "dcb"):
            getattr(self, coding)(response)
        else:
            self.ordinary(response, coding)

    def only_with(self, dictionary, body, page):
        """The body is the page for a client that has the dictionary, and for no other. A frame
        that was made without one unpacks with any."""
        self.assertTrue(unzstd(body, dictionary) == page)
        try:
            decoded = unzstd(body)
        except ValueError:
            return
        self.assertFalse(decoded == page, "made without the dictionary")

    def ordinary(self, response, coding="zstd"):
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), coding)
        body = response.body
        if coding == "zstd":
            body = unzstd(body)
        elif coding == "gzip":
            body = gunzip(body)
        elif coding == "br":
            body = subprocess.run(
                ["brotli", "-d", "-c"], input=body, capture_output=True, check=True
            ).stdout
        self.assertEqual(body, PAGE)

    def like_its_304(self, port, path, headers, coding, weak):
        """The page has this coding and this kind of ETag, and a 304 for it has the same ETag
        and Vary."""
        page = fetch(port, path, headers)
        self.assertEqual(page.status, 200)
        self.assertEqual(page.headers.get("content-encoding"), coding)
        self.assertEqual(page.headers["etag"].startswith("W/"), weak)
        self.assertEqual(vary_of(page), ["Accept-Encoding", VARY])
        same = fetch(port, path, [*headers, ("If-None-Match", page.headers["etag"])])
        self.assertEqual(same.status, 304)
        self.assertEqual(same.headers["etag"], page.headers["etag"])
        self.assertEqual(vary_of(same), vary_of(page))


class Dcz(Case):
    @classmethod
    def setUpClass(cls):
        root = web_root(
            {"a.dict": DICTIONARY, "b.dict": OTHER, "page.html": PAGE}, cls.addClassCleanup
        )
        files = f"zstd_dcz_dict_file {root}/b.dict; zstd_dcz_dict_file {root}/a.dict;"
        secure = "zstd_dcz_assume_secure_transport on;"
        cls.nginx = Nginx(
            f"""
            add_header X-Hit "[$zstd_dcz_dict_hit]";
            add_header X-Hashed $zstd_dcz_dicts_hashed;
            location /auto/ {{ alias {root}/; autocompress on; {files} {secure} }}
            location /old/ {{ alias {root}/; zstd on; brotli on; gzip on; {files} {secure} }}
            location /tls/ {{ alias {root}/; autocompress on; {files} }}
            location /none/ {{ alias {root}/; autocompress on; }}
            """,
            root,
            cls.addClassCleanup,
        )

    def fetch(self, path, accept="gzip, br, zstd, dcz", available=(HAS,), **more):
        headers = [("Accept-Encoding", accept)]
        headers += [("Available-Dictionary", value) for value in available]
        headers += [(name.replace("_", "-"), value) for name, value in more.items()]
        return fetch(self.nginx.port, f"/{path}/page.html", headers)

    def vary(self, path, accept):
        return vary_of(self.fetch(path, accept))

    def test_the_right_hash(self):
        for path in ("auto", "old"):
            for site in ({}, {"Sec_Fetch_Site": "same-origin"}, {"Sec_Fetch_Site": "none"}):
                with self.subTest(path, site=site):
                    response = self.fetch(path, **site)
                    self.dcz(response)
                    self.assertEqual(response.headers["x-hit"], "[1]")
                    self.assertEqual(response.headers["x-hashed"], "6")
                    without = self.fetch(path, "zstd")
                    self.ordinary(without)
                    self.assertLess(2 * len(response.body), len(without.body))

    def test_any_other_header_gives_the_ordinary_answer(self):
        right = named(DICTIONARY)
        for path in ("auto", "old"):
            for available in (
                (),
                ("",),
                (named(b"another"),),
                (right[:-1],),
                (right[1:],),
                (right[:-3] + ":",),
                (f"{right}, {right}",),
                (right, right),
                (right, named(OTHER)),
                (":" + "A" * 4000 + ":",),
                (hashlib.sha256(DICTIONARY).hexdigest(),),
                (":!!!!:",),
            ):
                with self.subTest(path, available=available):
                    response = self.fetch(path, "zstd, dcz", available)
                    self.ordinary(response)
                    self.assertEqual(response.headers["x-hit"], "[]")

    def test_who_may_not_have_it(self):
        for path, more in (
            ("auto", {"Sec_Fetch_Site": "cross-site"}),
            ("old", {"Sec_Fetch_Site": "same-site"}),
            ("tls", {}),
        ):
            with self.subTest(path, **more):
                self.ordinary(self.fetch(path, "zstd, dcz", **more))

    def test_the_weights_go_first(self):
        for path in ("auto", "old"):
            for accept, coding in (
                ("zstd, dcz;q=0.9", "zstd"),
                ("zstd", "zstd"),
                ("*", None),
                ("zstd, dcz;q=0", "zstd"),
                ("gzip, dcz;q=0.5", "gzip"),
                ("br, zstd;q=0.5, dcz;q=0.9", "br"),
            ):
                with self.subTest(path, accept=accept):
                    response = self.fetch(path, accept)
                    if coding is None:
                        self.assertNotEqual(response.headers.get("content-encoding"), "dcz")
                    else:
                        self.ordinary(response, coding)
            for accept in ("dcz", "zstd;q=0.5, dcz;q=0.6"):
                with self.subTest(path, accept=accept):
                    self.dcz(self.fetch(path, accept))

    def test_every_answer_names_the_headers_for_caches(self):
        for path in ("auto", "old", "tls"):
            for accept in ("", "gzip", "zstd", "zstd, dcz"):
                with self.subTest(path, accept=accept):
                    self.assertEqual(self.vary(path, accept), ["Accept-Encoding", VARY])
        self.assertEqual(self.vary("none", "zstd, dcz"), ["Accept-Encoding"])

    def test_a_304_is_like_the_page(self):
        """With "dcz" alone only the dictionary decides whether the page is compressed."""
        for path in ("auto", "old"):
            for accept, available, coding in (
                ("dcz", (HAS,), "dcz"),
                ("dcz", (named(OTHER), HAS), None),
                ("dcz", (named(b"another"),), None),
                ("zstd, dcz", (HAS,), "dcz"),
                ("zstd, dcz", (named(b"another"),), "zstd"),
            ):
                with self.subTest(path, accept=accept, available=available):
                    self.like_its_304(
                        self.nginx.port,
                        f"/{path}/page.html",
                        headers_of(accept, available),
                        coding,
                        coding is not None,
                    )


class Dcb(Case):
    """dcb is what dcz is, with Brotli. Without "autocompress on" it needs "zstd on" too, which
    the dictionaries are for, and "brotli on"."""

    @classmethod
    def setUpClass(cls):
        root = web_root(
            {"a.dict": DICTIONARY, "b.dict": OTHER, "page.html": PAGE}, cls.addClassCleanup
        )
        files = f"zstd_dcz_dict_file {root}/b.dict; zstd_dcz_dict_file {root}/a.dict;"
        secure = "zstd_dcz_assume_secure_transport on;"
        old = "zstd on; brotli on;"

        def place(name, directives, more=secure):
            return f"location /{name}/ {{ alias {root}/; {directives} {files} {more} }}"

        cls.nginx = Nginx(
            "\n".join(
                [
                    'add_header X-Hit "[$zstd_dcz_dict_hit]";',
                    place("auto", "autocompress on;"),
                    place("old", f"{old} gzip on;"),
                    place("brotli-only", "brotli on;"),
                    place("zstd-only", "zstd on;"),
                    place("tls", "autocompress on;", ""),
                    f"location /none/ {{ alias {root}/; autocompress on; }}",
                    place("bypass", f"{old} zstd_bypass $arg_plain;"),
                    place("long", f"{old} zstd_max_length 100;"),
                    place("auto-bypass", "autocompress on; zstd_bypass $arg_plain;"),
                    place("auto-long", "autocompress on; zstd_max_length 100;"),
                    # An "off" below "autocompress on" counts, one in its own block does not.
                    *(
                        place(
                            f"auto-{module}-off",
                            f"autocompress on; location = /auto-{module}-off/page.html "
                            f"{{ alias {root}/page.html; {module} off; }}",
                        )
                        for module in ("zstd", "brotli")
                    ),
                    *(
                        place(name, f"autocompress on; autocompress_codings {codings};")
                        for name, codings in LISTS
                    ),
                ]
            ),
            root,
            cls.addClassCleanup,
        )

    def fetch(self, path, accept="gzip, br, zstd, dcb", available=(HAS,), site=None, query=""):
        headers = headers_of(accept, available, site)
        return fetch(self.nginx.port, f"/{path}/page.html{query}", headers)

    def test_the_right_hash(self):
        for path in ("auto", "old"):
            for site in (None, "same-origin", "none"):
                with self.subTest(path, site=site):
                    response = self.fetch(path, site=site)
                    self.dcb(response)
                    # The variable is about dcz alone.
                    self.assertEqual(response.headers["x-hit"], "[]")
                    self.assertEqual(self.fetch(path, "dcz").headers["x-hit"], "[1]")
                    without = self.fetch(path, "br")
                    self.ordinary(without, "br")
                    self.assertLess(2 * len(response.body), len(without.body))

    def test_any_other_header_gives_the_ordinary_answer(self):
        right = named(DICTIONARY)
        for path in ("auto", "old"):
            for available in (
                (),
                ("",),
                (named(b"another"),),
                (right[:-1],),
                (f"{right}, {right}",),
                (right, right),
                (right, named(OTHER)),
                (hashlib.sha256(DICTIONARY).hexdigest(),),
            ):
                with self.subTest(path, available=available):
                    response = self.fetch(path, "br, dcb", available)
                    self.ordinary(response, "br")
                    self.assertEqual(response.headers["x-hit"], "[]")

    def test_who_may_not_have_it(self):
        for path, site in (("auto", "cross-site"), ("old", "same-site"), ("tls", None)):
            with self.subTest(path, site=site):
                self.ordinary(self.fetch(path, "br, dcb", site=site), "br")

    def test_without_autocompress_both_have_to_be_on(self):
        for path, coding in (("brotli-only", "br"), ("zstd-only", "zstd")):
            with self.subTest(path):
                self.ordinary(self.fetch(path, f"{coding}, dcb"), coding)
                response = self.fetch(path, "dcb")
                self.ordinary(response, None)
                self.assertEqual(response.headers["x-hit"], "[]")
        self.dcb(self.fetch("old", "dcb"))
        # dcz does not ask for "brotli on".
        self.dcz(self.fetch("zstd-only", "dcz"))
        self.ordinary(self.fetch("brotli-only", "dcz"), None)

    def test_the_weights_go_first(self):
        for path in ("auto", "old"):
            for accept, coding in (
                ("br, dcb;q=0.9", "br"),
                ("br", "br"),
                ("br, dcb;q=0", "br"),
                ("gzip, dcb;q=0.5", "gzip"),
                ("br, dcb", "dcb"),
                ("br;q=0.5, dcb;q=0.6", "dcb"),
                ("dcb", "dcb"),
                ("dcz, dcb", "dcz"),
                ("dcb, dcz", "dcz"),
                ("dcz;q=0.5, dcb;q=0.6", "dcb"),
                ("dcz;q=0.6, dcb;q=0.5", "dcz"),
            ):
                with self.subTest(path, accept=accept):
                    self.coded(self.fetch(path, accept), coding)
            # "*" is not for a dictionary coding.
            for accept in ("*", "br;q=0.5, *"):
                with self.subTest(path, accept=accept):
                    response = self.fetch(path, accept)
                    self.assertNotIn(response.headers.get("content-encoding"), ("dcz", "dcb"))
                    self.assertEqual(response.headers["x-hit"], "[]")

    def test_the_lists(self):
        for name, _ in LISTS:
            dcz, dcb, both = OFFERED[name]
            for accept, coding in (("dcz", dcz), ("dcb", dcb), ("dcz, dcb", both)):
                with self.subTest(name, accept=accept):
                    response = self.fetch(name, accept)
                    self.coded(response, coding)
            with self.subTest(name):
                expected = ["Accept-Encoding", VARY] if dcz or dcb else ["Accept-Encoding"]
                self.assertEqual(vary_of(self.fetch(name, "br, dcz, dcb")), expected)

    def test_what_is_for_zstd_alone(self):
        """zstd_bypass, zstd_max_length and "zstd off" are about zstd and dcz, "brotli off" is
        about br and dcb."""
        both = "br, zstd, dcz, dcb"
        self.dcz(self.fetch("bypass", both))
        self.dcb(self.fetch("bypass", both, query="?plain=1"))
        self.dcb(self.fetch("long", both))
        self.ordinary(self.fetch("long", "zstd, dcz"), None)
        self.dcb(self.fetch("auto-long", both))
        self.ordinary(self.fetch("auto-long", "zstd, dcz"), None)
        self.dcb(self.fetch("auto-zstd-off", both))
        self.ordinary(self.fetch("auto-zstd-off", "zstd, dcz"), None)
        self.dcz(self.fetch("auto-brotli-off", both))
        self.ordinary(self.fetch("auto-brotli-off", "br, dcb"), None)
        # With "autocompress on" zstd_bypass is for every coding.
        self.dcz(self.fetch("auto-bypass", both))
        self.ordinary(self.fetch("auto-bypass", both, query="?plain=1"), None)

    def test_level_11_is_level_10(self):
        """Only with enough autocompress_memory. For a moment level 10 takes 1700 bytes for each
        byte of the page. For this page that is more than the default, so both become 9."""

        def bodies(memory, used):
            root = web_root({"a.dict": DICTIONARY, "page.html": PAGE}, self.addCleanup)
            log = root / "access.log"
            files = f"zstd_dcz_dict_file {root}/a.dict; zstd_dcz_assume_secure_transport on;"
            nginx = Nginx(
                f"access_log {log} level;\n"
                + "\n".join(
                    f"location /{level}/ {{ alias {root}/; zstd on; brotli on; "
                    f"brotli_comp_level {level}; {files} }}"
                    for level in (5, 10, 11)
                ),
                root,
                self.addCleanup,
                outer=f"log_format level '$autocompress_coding $autocompress_level'; {memory}",
            )
            found = []
            for level in (5, 10, 11):
                response = fetch(nginx.port, f"/{level}/page.html", headers_of("dcb", [HAS]))
                self.dcb(response)
                found.append(response.body)
                # One line at a time, so that they are in this order.
                wait_for(lambda: log.read_text().count("\n") == len(found), "the log line")
            self.assertEqual(log.read_text().splitlines(), [f"dcb {level}" for level in used])
            return found

        at_5, at_10, at_11 = bodies("autocompress_memory 128m;", (5, 10, 10))
        self.assertEqual(at_11, at_10)
        self.assertNotEqual(at_5, at_10)
        bodies("", (5, 9, 9))

    def test_every_answer_names_the_headers_for_caches(self):
        for path in ("auto", "old", "tls"):
            for accept in ("", "gzip", "br", "br, dcb"):
                with self.subTest(path, accept=accept):
                    self.assertEqual(vary_of(self.fetch(path, accept)), ["Accept-Encoding", VARY])
        for path in ("none", "brotli-only"):
            with self.subTest(path):
                self.assertEqual(vary_of(self.fetch(path, "br, dcb")), ["Accept-Encoding"])

    def test_a_304_is_like_the_page(self):
        for path in ("auto", "old"):
            for accept, available, coding in (
                ("dcb", (HAS,), "dcb"),
                ("dcb", (named(OTHER), HAS), None),
                ("dcb", (named(b"another"),), None),
                ("br, dcb", (HAS,), "dcb"),
                ("br, dcb", (named(b"another"),), "br"),
            ):
                with self.subTest(path, accept=accept, available=available):
                    self.like_its_304(
                        self.nginx.port,
                        f"/{path}/page.html",
                        headers_of(accept, available),
                        coding,
                        coding is not None,
                    )


class CodingVhosts(Nginx):
    def _config(self, *args):
        self.second_port = free_port()
        return super()._config(*args).replace("SECOND_PORT", str(self.second_port))


class CodingSwitches(Case):
    @classmethod
    def setUpClass(cls):
        root = web_root({"a.dict": DICTIONARY, "page.html": PAGE}, cls.addClassCleanup)
        dictionary = f"zstd_dcz_dict_file {root}/a.dict; zstd_dcz_assume_secure_transport on;"
        cls.nginx = CodingVhosts(
            f"""
            {dictionary}
            location /reset/ {{ alias {root}/; autocompress_codings all; }}
            location /old-list/ {{ alias {root}/; autocompress_codings zstd; }}
            location /no-both/ {{ alias {root}/; autocompress_codings all -zstd -dcz; }}
            location /no-zstd/ {{ alias {root}/; autocompress_codings all -zstd; }}
            location /legacy-off/ {{
                alias {root}/; zstd off; autocompress_codings all;
            }}
            location /legacy-off-no-dcb/ {{
                alias {root}/; zstd off; autocompress_codings all -dcb;
            }}
            location /legacy-mode/ {{
                alias {root}/; zstd on; autocompress off; autocompress_codings gzip;
            }}
            """,
            root,
            cls.addClassCleanup,
            outer=f"""
            autocompress on;
            autocompress_codings zstd -dcz;
            server {{
                listen 127.0.0.1:SECOND_PORT;
                autocompress_codings dcz;
                location /dictionary/ {{ alias {root}/; {dictionary} }}
                location /empty/ {{
                    alias {root}/; {dictionary} autocompress_codings all -zstd -br -gzip -deflate -dcz;
                }}
            }}
            """,
        )

    def request(self, path, accept, available=(HAS,), second=False):
        port = self.nginx.second_port if second else self.nginx.port
        return fetch(port, path, headers_of(accept, available))

    def test_inheritance_reset_and_legacy(self):
        for path, coding in (
            ("/page.html", None),
            ("/reset/page.html", "dcz"),
            ("/old-list/page.html", "dcz"),
            ("/no-both/page.html", None),
            ("/legacy-off-no-dcb/page.html", None),
            ("/legacy-mode/page.html", "dcz"),
        ):
            with self.subTest(path):
                response = self.request(path, "dcz")
                if coding == "dcz":
                    self.dcz(response)
                    self.assertIn(VARY, vary_of(response))
                else:
                    self.ordinary(response, None)
                    self.assertNotIn(VARY, vary_of(response))
        self.ordinary(self.request("/page.html", "zstd, dcz"), "zstd")
        self.ordinary(self.request("/no-both/page.html", "zstd, dcz"), None)
        self.ordinary(self.request("/legacy-off-no-dcb/page.html", "zstd, dcz, dcb"), None)
        # "zstd off" takes out zstd and dcz and leaves dcb, so the answer still varies.
        response = self.request("/legacy-off/page.html", "zstd, dcz")
        self.ordinary(response, None)
        self.assertIn(VARY, vary_of(response))
        self.dcb(self.request("/legacy-off/page.html", "zstd, dcz, dcb"))

    def test_dcz_without_plain_zstd(self):
        path = "/dictionary/page.html"
        self.dcz(self.request(path, "dcz", second=True))
        self.dcz(self.request(path, "zstd, dcz;q=0.1", second=True))
        for accept, available in (
            ("zstd", (HAS,)),
            ("dcz;q=0", (HAS,)),
            ("dcz;q=0.5, identity;q=0.6", (HAS,)),
            ("dcz", ()),
            ("dcz", (named(OTHER),)),
        ):
            with self.subTest(accept=accept, available=available):
                response = self.request(path, accept, available, second=True)
                self.ordinary(response, None)
                self.assertIn(VARY, vary_of(response))
        for path in ("/page.html", "/empty/page.html"):
            with self.subTest(path):
                response = self.request(path, "dcz", second=True)
                self.ordinary(response, None)
                self.assertNotIn(VARY, vary_of(response))
        self.like_its_304(
            self.nginx.second_port, "/dictionary/page.html", headers_of("dcz", [HAS]), "dcz", True
        )

    def test_dcz_competes_with_enabled_weights(self):
        path = "/no-zstd/page.html"
        self.dcz(self.request(path, "zstd, dcz;q=0.7, gzip;q=0.7"))
        self.ordinary(self.request(path, "dcz;q=0.7, gzip;q=0.8"), "gzip")
        self.ordinary(self.request(path, "dcz, gzip;q=0.1", (named(OTHER),)), "gzip")


class Plain(Case):
    def test_only_where_zstd_is_on(self):
        """Fails if a page gets the dictionary where "zstd on" does not ask for it, or not where
        it does: most clients do not have it."""
        root = web_root({"a.dict": DICTIONARY, "page.html": PAGE}, self.addCleanup)
        nginx = Nginx(
            f"""
            location /old/ {{ alias {root}/; zstd on; }}
            location /both/ {{ alias {root}/; zstd on; autocompress on; }}
            location /auto/ {{ alias {root}/; autocompress on; }}
            """,
            root,
            self.addCleanup,
            outer=f"zstd_dict_file {root}/a.dict; zstd_dict_file_unsafe on;",
        )
        for path in ("old", "both"):
            with self.subTest(path):
                response = fetch(nginx.port, f"/{path}/page.html", {"Accept-Encoding": "zstd"})
                self.assertEqual(response.headers["content-encoding"], "zstd")
                self.assertTrue(unzstd(response.body, DICTIONARY) == PAGE)
                with self.assertRaises(ValueError):
                    unzstd(response.body)
        response = fetch(nginx.port, "/auto/page.html", {"Accept-Encoding": "zstd"})
        self.ordinary(response)


class ProxyCache(Case):
    """nginx in front, which caches the answers of an nginx with this module: no client gets a
    body with a dictionary that it does not have."""

    # Who asks, and the coding that it must get, None for the plain page.
    CLIENTS = {
        "has it": (headers_of("gzip, br, zstd, dcz", [named(DICTIONARY)]), "dcz"),
        "has none": (headers_of("gzip, br, zstd, dcz"), "zstd"),
        "has another": (headers_of("gzip, br, zstd, dcz", [named(b"another")]), "zstd"),
        "another site": (
            headers_of("gzip, br, zstd, dcz", [named(DICTIONARY)], "cross-site"),
            "zstd",
        ),
        "takes no dcz": (headers_of("zstd", [named(DICTIONARY)]), "zstd"),
        "takes nothing": (headers_of(None, [named(DICTIONARY)]), None),
    }

    @classmethod
    def setUpClass(cls):
        root = web_root({"a.dict": DICTIONARY, "page.html": PAGE}, cls.addClassCleanup)
        files = f"zstd_dcz_dict_file {root}/a.dict; zstd_dcz_assume_secure_transport on;"
        origin = Nginx(
            f"""
            expires 10m;
            location /auto/ {{ alias {root}/; autocompress on; {files} }}
            location /old/ {{ alias {root}/; zstd on; {files} }}
            location /dcz-only/ {{ alias {root}/; autocompress on; autocompress_codings dcz; {files} }}
            location /zstd-only/ {{
                alias {root}/; autocompress on; autocompress_codings zstd -dcz; {files}
            }}
            """,
            root,
            cls.addClassCleanup,
        )
        cache = web_root({}, cls.addClassCleanup)
        cls.nginx = Nginx(
            f"""
            location / {{
                proxy_pass http://127.0.0.1:{origin.port};
                proxy_http_version 1.1;
                proxy_cache pages;
                add_header X-Cache $upstream_cache_status;
            }}
            """,
            cache,
            cls.addClassCleanup,
            module=False,
            outer=f"proxy_cache_path {cache}/cache keys_zone=pages:1m;",
        )

    def check(self, path, client, cache):
        headers, coding = self.CLIENTS[client]
        response = fetch(self.nginx.port, f"/{path}/page.html", headers)
        self.assertEqual(response.headers["x-cache"], cache)
        if coding == "dcz":
            self.dcz(response)
        else:
            self.ordinary(response, coding)

    def run_order(self, path, order):
        """A miss for each client, then hits for all, in turn."""
        for client in order:
            with self.subTest(path, client=client, turn="first"):
                self.check(path, client, "MISS")
        for client in (*order, *reversed(order)):
            with self.subTest(path, client=client, turn="later"):
                self.check(path, client, "HIT")

    def test_the_client_with_the_dictionary_first(self):
        self.run_order("auto", list(self.CLIENTS))

    def test_the_client_with_the_dictionary_last(self):
        self.run_order("old", list(reversed(self.CLIENTS)))

    def test_cache_with_either_zstd_coding_disabled(self):
        for path, current, stale, stale_first in (
            ("dcz-only", "dcz", None, "MISS"),
            ("zstd-only", "zstd", "zstd", "HIT"),
        ):
            for available, coding, status in (
                (HAS, current, "MISS"),
                (named(OTHER), stale, stale_first),
                (HAS, current, "HIT"),
                (named(OTHER), stale, "HIT"),
            ):
                with self.subTest(path=path, available=available, status=status):
                    headers = headers_of("zstd, dcz", [available])
                    response = fetch(self.nginx.port, f"/{path}/page.html", headers)
                    self.assertEqual(response.headers["x-cache"], status)
                    if coding == "dcz":
                        self.dcz(response)
                    else:
                        self.ordinary(response, coding)


def reload(nginx):
    """Has nginx read its configuration again, and waits until only new workers are left."""
    before = set(nginx.workers())
    os.kill(nginx.process.pid, signal.SIGHUP)
    wait_for(lambda: nginx.workers() and not before & set(nginx.workers()), "the new worker", 120)


def listens(pid, port):
    """Whether the process still has the listening socket of this port."""
    wanted = f":{port:04X}"
    lines = [line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:]]
    # 0A is a socket that listens.
    inodes = {
        f"socket:[{line[9]}]" for line in lines if line[3] == "0A" and line[1].endswith(wanted)
    }
    try:
        entries = list(Path(f"/proc/{pid}/fd").iterdir())
    except FileNotFoundError:
        return False
    for fd in entries:
        try:
            if os.readlink(fd) in inodes:
                return True
        except FileNotFoundError:
            continue
    return False


class Reload(Case):
    """A reload reads the files again; a response under way keeps the old ones."""

    NEW = text(5, 6000)

    def setUp(self):
        self.go_on = threading.Event()
        self.addCleanup(self.go_on.set)
        origin = Upstream({"held": self.held}, self.addCleanup)
        self.root = web_root({"a.dict": DICTIONARY, "page.html": PAGE}, self.addCleanup)
        self.nginx = Nginx(
            f"""
            autocompress on;
            zstd_dcz_dict_file {self.root}/a.dict;
            zstd_dcz_assume_secure_transport on;
            location /held {{
                proxy_pass http://127.0.0.1:{origin.port};
                proxy_buffering off;
                proxy_read_timeout 610s;
            }}
            """,
            self.root,
            self.addCleanup,
        )

    def held(self, request):
        """The page in two halves, the second once the test says so. That takes no longer than
        all that the test waits for before it, together."""
        request.start_chunked()
        request.chunk(PAGE[:20_000])
        if self.go_on.wait(600):
            request.chunk(PAGE[20_000:])
            request.chunk(b"")
        else:
            request.close_connection = True

    def fetch(self, dictionary, path="/page.html"):
        headers = headers_of("zstd, dcz", [named(dictionary)])
        return fetch(self.nginx.port, path, headers)

    def test_a_changed_file(self):
        self.dcz(self.fetch(DICTIONARY))
        sock = connect(self.nginx.port, "/held", headers_of("zstd, dcz", [named(DICTIONARY)]))
        self.addCleanup(sock.close)
        # The head is out: the old worker has the dictionary for this response.
        start = b""
        while b"\r\n\r\n" not in start:
            part = sock.recv(4096)
            self.assertTrue(part, "the response ended early")
            start += part

        (self.root / "a.new").write_bytes(self.NEW)
        (self.root / "a.new").rename(self.root / "a.dict")
        self.ordinary(self.fetch(self.NEW))
        self.dcz(self.fetch(DICTIONARY))
        (old,) = self.nginx.workers()
        os.kill(self.nginx.process.pid, signal.SIGHUP)
        # The old worker stays for the response, but takes no new connections.
        wait_for(
            lambda: len(self.nginx.workers()) == 2 and not listens(old, self.nginx.port),
            "the new worker",
            120,
        )
        self.dcz(self.fetch(self.NEW), self.NEW)
        self.ordinary(self.fetch(DICTIONARY))

        self.go_on.set()
        response = Response(start + read_all(sock))
        self.dcz(response)


class Reloads(Case):
    """Many reloads. Under Valgrind (ci/tools/memcheck.py) no dictionary may be left."""

    def test_each_reload_has_its_dictionaries(self):
        root = web_root({"a.dict": DICTIONARY, "b.dict": OTHER, "page.html": PAGE}, self.addCleanup)
        nginx = Nginx(
            f"""
            zstd_dcz_assume_secure_transport on;
            zstd_dcz_dict_file {root}/a.dict;
            location /auto/ {{ alias {root}/; autocompress on; }}
            location /old/ {{ alias {root}/; zstd on; zstd_dcz_dict_file {root}/b.dict; }}
            location /plain/ {{ alias {root}/; zstd on; }}
            """,
            root,
            self.addCleanup,
            outer=f"zstd_dict_file {root}/a.dict; zstd_dict_file_unsafe on;",
        )
        for number in range(20):
            with self.subTest(reload=number):
                reload(nginx)
                headers = headers_of("zstd, dcz", [named(DICTIONARY)])
                self.dcz(fetch(nginx.port, "/auto/page.html", headers))
                legacy = headers_of("zstd, dcz", [named(OTHER)])
                self.dcz(fetch(nginx.port, "/old/page.html", legacy), OTHER)
                inherited = fetch(nginx.port, "/old/page.html", headers)
                self.assertEqual(inherited.headers.get("content-encoding"), "zstd")
                self.only_with(DICTIONARY, inherited.body, PAGE)
                response = fetch(nginx.port, "/plain/page.html", headers_of("zstd"))
                self.only_with(DICTIONARY, response.body, PAGE)

    def test_a_body_without_the_dictionary_is_refused(self):
        """A control of only_with(), also for a dcz body that names the dictionary."""
        frame = compress(PAGE)
        self.assertTrue(unzstd(frame, DICTIONARY) == PAGE)
        for start in (b"", MAGIC + hashlib.sha256(DICTIONARY).digest()):
            with (
                self.subTest(start=start),
                self.assertRaisesRegex(AssertionError, "made without the dictionary"),
            ):
                self.only_with(DICTIONARY, start + frame, PAGE)


class Requests(Case):
    """The kinds of request and of configuration that the other classes leave out."""

    @classmethod
    def setUpClass(cls):
        origin = Upstream({"page": lambda request: request.chunks([PAGE])}, cls.addClassCleanup)
        root = web_root(
            {
                "a.dict": DICTIONARY,
                "page.html": PAGE,
                "ssi.html": b'<!--# include virtual="/auto/page.html" -->',
            },
            cls.addClassCleanup,
        )
        files = f"zstd_dcz_dict_file {root}/a.dict;"
        cls.nginx = Nginx(
            f"""
            zstd_dcz_assume_secure_transport on;
            add_header X-Hit "[$zstd_dcz_dict_hit]";
            location /auto/ {{ alias {root}/; autocompress on; {files} }}
            location /ssi.html {{ ssi on; autocompress on; {files} }}
            location /page {{ proxy_pass http://127.0.0.1:{origin.port}; autocompress on; {files} }}
            location /bypass/ {{
                alias {root}/; zstd on; zstd_bypass $arg_plain; {files}
            }}
            location /long/ {{ alias {root}/; zstd on; zstd_max_length 100; {files} }}
            """,
            root,
            cls.addClassCleanup,
        )

    def fetch(self, path, accept="zstd, dcz", **options):
        headers = headers_of(accept, [named(DICTIONARY)])
        return fetch(self.nginx.port, path, headers, **options)

    def test_head(self):
        response = self.fetch("/auto/page.html", method="HEAD")
        self.assertEqual(response.headers["content-encoding"], "dcz")
        self.assertEqual(response.wire, b"")

    def test_unknown_length(self):
        self.dcz(self.fetch("/page"))

    def test_an_included_page_is_in_the_one_body(self):
        self.dcz(self.fetch("/ssi.html"))

    def test_dcb_head_unknown_length_and_include(self):
        response = self.fetch("/auto/page.html", "dcb", method="HEAD")
        self.assertEqual(response.headers["content-encoding"], "dcb")
        self.assertEqual(response.wire, b"")
        self.dcb(self.fetch("/page", "dcb"))
        self.dcb(self.fetch("/ssi.html", "dcb"))

    def test_bypass_and_length(self):
        self.dcz(self.fetch("/bypass/page.html"))
        self.ordinary(self.fetch("/bypass/page.html?plain=1"), None)
        self.ordinary(self.fetch("/long/page.html"), None)


class Budget(Case):
    def test_no_room_for_a_dictionary(self):
        """A compressor with a dictionary at level 19 takes more than autocompress_memory has."""
        root = web_root({"a.dict": DICTIONARY, "page.html": PAGE}, self.addCleanup)
        files = f"zstd_dcz_dict_file {root}/a.dict; zstd_dcz_assume_secure_transport on;"
        nginx = Nginx(
            f"""
            zstd_comp_level 19;
            location /old/ {{ alias {root}/; zstd on; {files} }}
            location /auto/ {{ alias {root}/; autocompress on; {files} }}
            """,
            root,
            self.addCleanup,
            outer="autocompress_memory 1m;",
        )
        headers = headers_of("gzip, zstd, dcz", [named(DICTIONARY)])
        self.ordinary(fetch(nginx.port, "/old/page.html", headers))
        response = fetch(nginx.port, "/auto/page.html", headers)
        self.assertEqual(response.status, 200)
        coding = response.headers.get("content-encoding")
        self.assertIn(coding, ("gzip", "zstd"))
        unpack = gunzip if coding == "gzip" else unzstd
        self.assertTrue(unpack(response.body) == PAGE)

    def test_no_room_for_a_dictionary_with_brotli(self):
        """As above, for Brotli at level 10."""
        root = web_root({"a.dict": DICTIONARY, "page.html": PAGE}, self.addCleanup)
        files = f"zstd_dcz_dict_file {root}/a.dict; zstd_dcz_assume_secure_transport on;"
        headers = headers_of("gzip, br, dcb", [named(DICTIONARY)])

        def get(memory):
            nginx = Nginx(
                f"""
                brotli_comp_level 10;
                location /old/ {{ alias {root}/; zstd on; brotli on; gzip on; {files} }}
                """,
                root,
                self.addCleanup,
                outer=f"autocompress_memory {memory};",
            )
            return fetch(nginx.port, "/old/page.html", headers)

        self.dcb(get("64m"))
        response = get("1m")
        self.assertEqual(response.status, 200)
        coding = response.headers.get("content-encoding")
        self.assertIn(coding, ("br", "gzip"))
        self.coded(response, coding)

    def test_a_part_of_a_page_takes_no_memory(self):
        """nginx hands on the body of a part as that of the page, so a coding for the part would
        only take memory until the page ends. There is too little here, which the log would say."""
        page = b'before<!--# include virtual="/old/page.html" -->after'
        root = web_root(
            {"a.dict": DICTIONARY, "page.html": PAGE, "ssi.html": page}, self.addCleanup
        )
        files = f"zstd_dcz_dict_file {root}/a.dict; zstd_dcz_assume_secure_transport on;"
        for coding in ("dcz", "dcb"):
            with self.subTest(coding=coding):
                nginx = Nginx(
                    f"""
                    zstd_comp_level 19;
                    brotli_comp_level 10;
                    location /old/ {{ alias {root}/; zstd on; brotli on; {files} }}
                    location = /ssi.html {{ ssi on; }}
                    """,
                    root,
                    self.addCleanup,
                    outer="autocompress_memory 1m;",
                )
                headers = headers_of(coding, [named(DICTIONARY)])
                response = fetch(nginx.port, "/ssi.html", headers)
                self.assertEqual(response.status, 200)
                self.assertIsNone(response.headers.get("content-encoding"))
                self.assertEqual(response.body, b"before" + PAGE + b"after")
                self.assertNotIn('"autocompress_memory" is used up', nginx.log_text())
                # The same page alone asks for that memory.
                self.ordinary(fetch(nginx.port, "/old/page.html", headers), None)
                self.assertIn('"autocompress_memory" is used up', nginx.log_text())

    def test_a_cpu_budget(self):
        """It lowers the level of a dcz body too, and in the end there is a plain one."""
        root = web_root({"a.dict": DICTIONARY, "page.html": PAGE}, self.addCleanup)
        log = root / "access.log"
        # Room for 100 ms, and every response counts for 50 ms.
        nginx = Nginx(
            f"""
            autocompress_cpu_budget 10%;
            access_log {log} facts;
            location / {{
                alias {root}/;
                autocompress on;
                autocompress_test step=0 cpu=50000 clock=1000;
                zstd_dcz_dict_file {root}/a.dict;
                zstd_dcz_assume_secure_transport on;
            }}
            """,
            root,
            self.addCleanup,
            outer="log_format facts '$autocompress_coding $autocompress_step"
            " $autocompress_cpu_budget $autocompress_reason';",
        )
        headers = headers_of("zstd, dcz", [HAS])
        for _ in range(2):
            self.dcz(fetch(nginx.port, "/page.html", headers))
        self.ordinary(fetch(nginx.port, "/page.html", headers), None)
        wait_for(lambda: log.read_text().count("\n") == 3, "the log lines")
        self.assertEqual(
            log.read_text().splitlines(),
            ["dcz 0 - -", "dcz 1 cheaper -", "- - plain cpu-budget"],
        )


class WholeAtOnce(Case):
    """A page of unknown length that is all there at the first step. The frame can announce its
    length then, for which libzstd takes more memory: only if that was reserved, before the
    first byte. SSI takes the length out of the header, and output_buffers gives the file as
    one piece.

    "autocompress on" takes its level from the load, so each step has a location of its own."""

    # A small dictionary, with which that is a quarter more for the long page at level 5.
    SMALL = text(7, 150)
    PAGES = {"short": text(8, 1600), "long": text(8, 16_000)}
    # Whether each step of the load announces the length, with enough memory and with little.
    # Step 1 reserves for the lower level of a body of unknown length. The page gets level 5
    # then, which goes before the length: there is no room for both. From step 2 on the page
    # has level 1, where the length takes no more than was reserved.
    ENOUGH = (True, False, True, True, True, True)
    LITTLE = (False, False, True, True, True, True)

    def server(self, memory):
        root = web_root(
            {"a.dict": self.SMALL} | {f"{name}.html": page for name, page in self.PAGES.items()},
            self.addCleanup,
        )
        page = f"alias {root}/; ssi on; output_buffers 1 512k; zstd_dcz_dict_file {root}/a.dict;"
        steps = "\n".join(
            f"location /step{step}/ {{ {page} autocompress on; autocompress_test step={step}; }}"
            for step in range(len(self.ENOUGH))
        )
        return Nginx(
            f"""
            zstd_dcz_assume_secure_transport on;
            zstd_comp_level 5;
            location /old/ {{ {page} zstd on; }}
            location /limit/ {{ {page} zstd on; zstd_max_cctx_memory 4m; }}
            location /high/ {{ {page} zstd on; zstd_comp_level 9; }}
            {steps}
            """,
            root,
            self.addCleanup,
            outer=f"""
            autocompress_memory {memory};
            zstd_dict_file {root}/a.dict;
            zstd_dict_file_unsafe on;
            """,
        )

    def check(self, nginx, path, coding, announced, page="long"):
        """The page is compressed with the dictionary, and its frame has the length or not."""
        headers = headers_of(coding, [named(self.SMALL)])
        response = fetch(nginx.port, f"/{path}/{page}.html", headers)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), coding)
        self.only_with(self.SMALL, response.body, self.PAGES[page])
        frame = response.body[40:] if coding == "dcz" else response.body
        self.assertEqual(announces_length(frame), announced)

    def test_with_enough_memory(self):
        nginx = self.server("64m")
        for coding in ("dcz", "zstd"):
            with self.subTest(coding=coding):
                self.check(nginx, "old", coding, True)
        for step, announced in enumerate(self.ENOUGH):
            with self.subTest(step=step):
                self.check(nginx, f"step{step}", "dcz", announced)

    def test_at_a_high_level(self):
        """There the length of a long page takes more than anything is reserved for."""
        nginx = self.server("64m")
        for page, announced in (("short", True), ("long", False)):
            with self.subTest(page):
                self.check(nginx, "high", "dcz", announced, page)

    def test_with_little_memory_left(self):
        """The room for the length would take more than three quarters of autocompress_memory."""
        nginx = self.server("5m")
        for coding in ("dcz", "zstd"):
            with self.subTest(coding=coding):
                self.check(nginx, "old", coding, False)
        for step, announced in enumerate(self.LITTLE):
            with self.subTest(step=step):
                self.check(nginx, f"step{step}", "dcz", announced)

    def test_within_the_limit_of_zstd(self):
        """That is enough at level 5 without the length, but not with it."""
        nginx = self.server("64m")
        for coding in ("dcz", "zstd"):
            with self.subTest(coding=coding):
                self.check(nginx, "limit", coding, False)


class TrustedAndStrict(Case):
    def test_a_trusted_hash_is_the_name(self):
        """With "zstd_dcz_dict_trust_hashes on" the configuration's hash is not compared."""
        root = web_root({"a.dict": DICTIONARY, "page.html": PAGE}, self.addCleanup)
        given = hashlib.sha256(b"the name in the configuration").digest()
        nginx = Nginx(
            f"""
            zstd_dcz_assume_secure_transport on;
            add_header X-Hashed $zstd_dcz_dicts_hashed;
            location /old/ {{ alias {root}/; zstd on; zstd_dcz_dict_file {root}/a.dict {given.hex()}; }}
            """,
            root,
            self.addCleanup,
            outer="zstd_dcz_dict_trust_hashes on;",
        )
        headers = headers_of("zstd, dcz", [f":{base64.b64encode(given).decode()}:"])
        response = fetch(nginx.port, "/old/page.html", headers)
        self.dcz(response, name=given)
        self.assertEqual(response.headers["x-hashed"], "0")
        headers = headers_of("zstd, dcz", [named(DICTIONARY)])
        self.ordinary(fetch(nginx.port, "/old/page.html", headers))

    def strict(self, root, file):
        return Nginx(
            f"""
            zstd_dcz_assume_secure_transport on;
            location /old/ {{ alias {root}/; zstd on; zstd_dcz_dict_file {file}; }}
            """,
            root,
            self.addCleanup,
            outer="zstd_dict_strict_path on;",
        )

    def test_strict_path_refuses_a_file_that_others_can_change(self):
        root = web_root({"a.dict": DICTIONARY}, self.addCleanup)
        # Others can write to /tmp, so they could put another file there.
        with self.assertRaisesRegex(RuntimeError, "is refused by"):
            self.strict(root, f"{root}/a.dict")

    def test_strict_path_takes_a_file_of_root(self):
        root = web_root({"page.html": PAGE}, self.addCleanup)
        # OpenSSL is already required by the TLS fixture and fits in the dictionary limit.
        path = Path("/usr/bin/openssl").resolve(strict=True)
        content = path.read_bytes()
        headers = headers_of("zstd, dcz", [named(content)])
        response = fetch(self.strict(root, path).port, "/old/page.html", headers)
        self.assertEqual(response.headers["content-encoding"], "dcz")
        self.assertEqual(response.body[:40], MAGIC + hashlib.sha256(content).digest())
        self.assertTrue(unzstd(response.body, content) == PAGE)


class Tls(Case):
    """Over real TLS dcz needs no "zstd_dcz_assume_secure_transport"."""

    def test_dcz_over_tls_only(self):
        root = web_root({"a.dict": DICTIONARY, "page.html": PAGE}, self.addCleanup)
        key, certificate = root / "key.pem", root / "certificate.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"]
            + ["-nodes", "-subj", "/CN=test", "-keyout", key, "-out", certificate],
            capture_output=True,
            check=True,
        )
        config = (
            f"location /a/ {{ alias {root}/; autocompress on; zstd_dcz_dict_file {root}/a.dict; }}"
        )
        tls = Nginx(
            f"ssl_certificate {certificate}; ssl_certificate_key {key}; {config}",
            root,
            self.addCleanup,
            listen="ssl",
        )
        context = ssl.create_default_context(cafile=certificate)
        context.check_hostname = False
        headers = headers_of("zstd, dcz", [named(DICTIONARY)])
        sock = context.wrap_socket(socket.create_connection(("127.0.0.1", tls.port), 30))
        sock.sendall(
            "".join(
                [
                    "GET /a/page.html HTTP/1.1\r\nHost: test\r\nConnection: close\r\n",
                    *(f"{name}: {value}\r\n" for name, value in headers),
                    "\r\n",
                ]
            ).encode()
        )
        self.dcz(Response(read_all(sock)))
        plain = Nginx(config, root, self.addCleanup)
        self.ordinary(fetch(plain.port, "/a/page.html", headers))


class StaticDictionaryBypass(Case):
    ACCEPT = "dcz, zstd;q=0.9, br;q=0.8, gzip;q=0.7"

    @classmethod
    def setUpClass(cls):
        cls.zst = compress(PAGE)
        br = subprocess.run(["brotli", "-c"], input=PAGE, capture_output=True, check=True).stdout
        cls.gz = gzip.compress(PAGE, mtime=0)
        root = web_root(
            {
                "page.html": PAGE,
                "page.html.zst": cls.zst,
                "page.html.br": br,
                "page.html.gz": cls.gz,
                "missing-gzip.html": PAGE,
                "missing-gzip.html.zst": cls.zst,
                "ssi.html": b'<!--# include virtual="/on/page.html" -->after',
                "a.dict": DICTIONARY,
            },
            cls.addClassCleanup,
        )
        sidecars = f"alias {root}/; zstd_static on; brotli_static on;"
        dictionary = f"zstd_dcz_dict_file {root}/a.dict; zstd_dcz_assume_secure_transport on;"
        cls.nginx = Nginx(
            f"""
            autocompress on;
            gzip_vary on;
            zstd_static_dict_bypass on;
            location /off/ {{ {sidecars} {dictionary} zstd_static_dict_bypass off; }}
            location /on/ {{ {sidecars} {dictionary} autocompress_bypass $arg_plain; }}
            location /no-dcz/ {{ {sidecars} {dictionary} autocompress_codings all -zstd -dcz; }}
            location /dcz-only/ {{ {sidecars} {dictionary} autocompress_codings dcz; }}
            location /on-gzip/ {{ {sidecars} {dictionary} gzip_static on; }}
            location /always/ {{ {sidecars} {dictionary} gzip_static always; }}
            location /no-dictionary/ {{ {sidecars} gzip_static on; }}
            location /stock/ {{ alias {root}/; gzip_static on; }}
            location /stock-always/ {{ alias {root}/; gzip_static always; }}
            location = /ssi.html {{ autocompress off; ssi on; }}
            """,
            root,
            cls.addClassCleanup,
        )

    def request(self, location, accept=ACCEPT, available=(HAS,), site="same-origin", **options):
        return fetch(self.nginx.port, location, headers_of(accept, available, site), **options)

    def static_zstd(self, response):
        self.ordinary(response)
        self.assertEqual(response.body, self.zst)
        self.assertTrue(response.headers["etag"].endswith('-zstd"'))

    def stock_gzip(self, response, stock):
        for reply in (stock, response):
            self.assertEqual(reply.status, 200)
            self.assertEqual(reply.headers.get("content-encoding"), "gzip")
            self.assertEqual(reply.body, self.gz)
        self.assertEqual(response.headers["etag"], stock.headers["etag"])

    def test_explicit_off_keeps_static_zstd(self):
        self.static_zstd(self.request("/off/page.html"))

    def test_enabled_match_reaches_dictionary_filter(self):
        self.dcz(self.request("/on/page.html"))

    def test_dictionary_switch_controls_static_bypass(self):
        self.dcz(self.request("/dcz-only/page.html"))
        response = self.request("/no-dcz/page.html")
        self.static_zstd(response)
        self.assertNotIn(VARY, vary_of(response))

    def test_enabled_match_keeps_stock_gzip_admission_and_etag(self):
        self.stock_gzip(self.request("/on-gzip/page.html"), self.request("/stock/page.html"))
        self.dcz(self.request("/on-gzip/page.html", "dcz, zstd;q=0.9, gzip;q=0"))
        self.dcz(self.request("/on-gzip/missing-gzip.html"))

    def test_always_keeps_stock_gzip_even_when_gzip_is_rejected(self):
        accept = "dcz, zstd;q=0.9, gzip;q=0"
        self.stock_gzip(
            self.request("/always/page.html", accept),
            self.request("/stock-always/page.html", accept),
        )

    def test_nonmatching_and_ineligible_requests_keep_static_zstd(self):
        for accept, available, site in (
            (self.ACCEPT, (named(OTHER),), "same-origin"),
            (self.ACCEPT, (), "same-origin"),
            (self.ACCEPT, (HAS, HAS), "same-origin"),
            (self.ACCEPT, (HAS,), "cross-site"),
            ("zstd, dcz;q=0", (HAS,), "same-origin"),
            ("zstd, dcz;q=0.5", (HAS,), "same-origin"),
        ):
            with self.subTest(accept=accept, available=available, site=site):
                self.static_zstd(self.request("/on-gzip/page.html", accept, available, site))
        self.static_zstd(self.request("/no-dictionary/page.html"))

    def test_vary_covers_dynamic_static_gzip_and_dictionary_miss(self):
        for path, available in (
            ("/on/page.html", (HAS,)),
            ("/on/page.html", ()),
            ("/on-gzip/page.html", (HAS,)),
        ):
            with self.subTest(path=path, available=available):
                response = self.request(path, available=available)
                self.check_vary(response)

    def test_a_304_is_like_the_page(self):
        """Only the body with the dictionary has a weak ETag, a sidecar keeps its own."""
        for path, available, coding in (
            ("/on/page.html", HAS, "dcz"),
            ("/on/page.html", named(OTHER), "zstd"),
            ("/on-gzip/page.html", HAS, "gzip"),
            ("/on-gzip/missing-gzip.html", HAS, "dcz"),
        ):
            with self.subTest(path=path, available=available):
                headers = headers_of(self.ACCEPT, [available])
                self.like_its_304(self.nginx.port, path, headers, coding, coding == "dcz")

    def check_vary(self, response):
        self.assertEqual(vary_of(response), ["Accept-Encoding", VARY])

    def test_dictionary_match_keeps_vary_when_dynamic_compression_declines(self):
        response = self.request("/on/page.html?plain=1")
        self.assertEqual(response.status, 200)
        self.assertIsNone(response.headers.get("content-encoding"))
        self.assertEqual(response.body, PAGE)
        self.check_vary(response)

    def test_without_dictionary_keeps_weighted_selection_and_stock_only(self):
        accept = "gzip;q=0.1, identity;q=1"
        response = self.request("/no-dictionary/page.html", accept)
        self.assertIsNone(response.headers.get("content-encoding"))
        self.assertEqual(response.body, PAGE)
        stock = self.request("/stock/page.html", accept)
        self.assertEqual(stock.headers.get("content-encoding"), "gzip")
        self.assertEqual(stock.body, self.gz)

    def test_subrequest_with_matching_headers_keeps_plain_include(self):
        response = self.request("/ssi.html")
        self.assertEqual(response.status, 200)
        self.assertIsNone(response.headers.get("content-encoding"))
        self.assertEqual(response.body, PAGE + b"after")


if __name__ == "__main__":
    unittest.main()
