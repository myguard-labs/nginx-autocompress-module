"""autocompress_decompress: a client that does not accept br or zstd gets a plain body where
the upstream sent one of them, as nginx's gunzip does for gzip.

The upstream is a server of Python, so that it can also send what is damaged or cut off.
"""

import contextlib
import ctypes
import gzip
import hashlib
import http.client
import itertools
import os
import random
import re
import shlex
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from unittest import mock

import harness
from codings import Brotli, Zstd, function, unpack
from harness import Nginx, Response, Upstream, connect, fetch, read_all, wait_for, web_root
from test_autocompress import REPLACED_VALUE_SO
from test_cdn_check import brotli, zstd
from test_coexist import load_order
from test_dictionaries import DCB_MAGIC, DICTIONARY, HAS, MAGIC, VARY, vary_of
from test_memory import GZIP, PoolFaults

# Text that packs well, and far more than one output buffer of 4 KiB holds.
PAGE = b"".join(b"<p>line %d of the page</p>\n" % number for number in range(4000))
PACK = {"br": brotli, "zstd": zstd}
PACKED = {coding: pack(PAGE) for coding, pack in PACK.items()}
BR_LENGTH = len(PACKED["br"])
ETAG = '"v1"'
# Hex digits, which pack to about half: more than all output buffers of a response hold.
LONG = random.Random(1).randbytes(1 << 20).hex().encode()
LONG_PACKED = {coding: pack(LONG) for coding, pack in PACK.items()}
PIECES = [b"one ", b"two " * 5000, b"3", b"four"]


def brotli_pieces(pieces, window):
    """A stream in parts, one more than there are pieces: each can be unpacked as soon as it
    is there, and the last one only ends the stream."""
    flush, finish, lgwin = 1, 2, 2
    pointer = ctypes.c_void_p
    encoder = pointer(
        function("brotlienc", "BrotliEncoderCreateInstance", pointer, *[pointer] * 3)(*[None] * 3)
    )
    setter = function(
        "brotlienc",
        "BrotliEncoderSetParameter",
        ctypes.c_int,
        pointer,
        ctypes.c_int,
        ctypes.c_uint32,
    )
    assert setter(encoder, lgwin, window)
    encode = function(
        "brotlienc",
        "BrotliEncoderCompressStream",
        ctypes.c_int,
        *[pointer, ctypes.c_int],
        *[pointer] * 5,
    )
    parts = []
    room = ctypes.create_string_buffer(1 << 16)
    for piece, operation in [*((piece, flush) for piece in pieces), (b"", finish)]:
        data = ctypes.create_string_buffer(piece, len(piece))
        unread, left = ctypes.c_size_t(len(piece)), ctypes.c_size_t(len(room))
        source, target = pointer(ctypes.addressof(data)), pointer(ctypes.addressof(room))
        states = map(ctypes.byref, (unread, source, left, target))
        assert encode(encoder, operation, *states, None)
        assert left.value, "the part does not fit"
        parts.append(room.raw[: len(room) - left.value])
    function("brotlienc", "BrotliEncoderDestroyInstance", None, pointer)(encoder)
    return parts


def in_pieces(pieces):
    """In both codings. For zstd each piece is a frame, and an empty one is the last."""
    return {
        "br": brotli_pieces(pieces, 16),
        "zstd": [zstd(piece) for piece in [*pieces, b""]],
    }


IN_PIECES = in_pieces(PIECES)
# Each ends with a command of SSI that leaves nothing in the page.
WITH_COMMANDS = in_pieces([piece + b'<!--# set var="a" value="b" -->' for piece in PIECES])

BASE = """
    autocompress_decompress on;
    location / { proxy_pass http://127.0.0.1:%(port)d; proxy_http_version 1.1; %(proxy)s }
    # With buffering, nginx holds the header back until there is a body.
    location /steps/ {
        proxy_buffering off;
        proxy_http_version 1.1;
        proxy_pass http://127.0.0.1:%(port)d;
    }
    location /off/ {
        autocompress_decompress off;
        proxy_pass http://127.0.0.1:%(port)d;
    }
"""


def headers_of(coding, **more):
    """Those of a response that is as well prepared as one can be."""
    return {
        "Content-Encoding": coding,
        "ETag": ETAG,
        "Accept-Ranges": "bytes",
        **{name.replace("_", "-"): value for name, value in more.items()},
    }


HEADERS_END = b"\r\n\r\n"


def read_until(sock, marker, raw=b""):
    """What has come so far, with the marker in it."""
    while marker not in raw:
        part = sock.recv(1 << 16)
        assert part, f"the response ended before {marker!r}"
        raw += part
    return raw


class Reading(unittest.TestCase):
    def test_a_response_that_ends_too_soon(self):
        """It fails the test that waits for more. Without that, the test goes on for ever."""
        ours, theirs = socket.socketpair()
        with ours:
            with theirs:
                theirs.sendall(b"HTTP/1.1 200 OK\r\n\r\nsome")
            raw = read_until(ours, HEADERS_END)
            self.assertEqual(raw, b"HTTP/1.1 200 OK\r\n\r\nsome")
            self.assertEqual(read_until(ours, b"some", raw), raw)
            with self.assertRaisesRegex(AssertionError, "ended before b'more'"):
                read_until(ours, b"more", raw)


class Case(unittest.TestCase):
    """A server with `ROUTES` of an upstream behind it, one for each class."""

    ROUTES = {}
    MORE = OUTER = PROXY = LISTEN = ""

    @classmethod
    def setUpClass(cls):
        cls.upstream = Upstream(cls.ROUTES, cls.addClassCleanup)
        handler = cls.upstream.RequestHandlerClass
        handler.do_HEAD = handler.do_GET
        values = {"port": cls.upstream.port, "proxy": cls.PROXY}
        cls.nginx = Nginx(
            (BASE + cls.MORE) % values,
            "/nonexistent",
            cls.addClassCleanup,
            listen=cls.LISTEN,
            outer=cls.OUTER,
        )

    def get(self, path, accept=None, **options):
        headers = [("Accept-Encoding", accept)] if accept else []
        return fetch(self.nginx.port, path, headers + options.pop("headers", []), **options)

    def expect_plain(self, response, body=PAGE):
        self.assertEqual(response.status, 200)
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.body, body)

    def expect_packed(self, response, coding, body=PAGE):
        """As the upstream sent it."""
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), coding)
        self.assertEqual(unpack(response.body, coding), body)


def packed(request):
    """/packed/<coding>, a whole response with a length."""
    body = PACKED[request.argument]
    if request.command == "HEAD":
        request.start(headers=headers_of(request.argument, Content_Length=str(len(body))))
    else:
        request.reply(body, headers_of(request.argument))


def named(request):
    """/named/<value of Content-Encoding>, for a body in br."""
    request.reply(PACKED["br"], headers_of(request.argument))


def twice(request):
    """Two lines of Content-Encoding."""
    request.send_response(200)
    for name, value in (("Content-Encoding", "gzip"), ("Content-Encoding", "br")):
        request.send_header(name, value)
    request.send_header("Content-Length", str(len(PACKED["br"])))
    request.end_headers()
    request.wfile.write(PACKED["br"])


# /marked/<name>: a header that says something of the packed body, or forbids to change it.
MARKS = {
    "no-transform": {"Cache-Control": "public, no-transform"},
    "digest": {"Repr-Digest": "sha-256=:AAAA:"},
    "public": {"Cache-Control": "public"},
}


def marked(request):
    request.reply(PACKED["br"], {**headers_of("br"), **MARKS[request.argument]})


def part(request):
    body = PACKED["br"][:100]
    total = len(PACKED["br"])
    request.reply(body, headers_of("br", Content_Range=f"bytes 0-99/{total}"), status=206)


def nothing(request):
    request.reply(b"", headers_of("br"))


def status(request):
    request.start(int(request.argument), headers_of("br"))


def sliced(request):
    """What the slice module asks for."""
    first, last = map(int, re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["Range"]).groups())
    body, total = LONG_PACKED["br"][first : last + 1], len(LONG_PACKED["br"])
    span = f"bytes {first}-{first + len(body) - 1}/{total}"
    request.reply(body, headers_of("br", Content_Range=span), status=206)


class Choice(Case):
    """Who gets a plain body, and what the headers say then."""

    ROUTES = {
        "packed": packed,
        "off": packed,
        "named": named,
        "twice": twice,
        "marked": marked,
        "part": part,
        "nothing": nothing,
        "status": status,
        "sliced": sliced,
        "gzip": lambda request: request.reply(gzip.compress(PAGE), headers_of("gzip")),
    }
    MORE = """
    location /sliced {
        slice 64k;
        proxy_set_header Range $slice_range;
        proxy_http_version 1.1;
        proxy_pass http://127.0.0.1:%(port)d;
    }
    location /gzip { gunzip on; proxy_pass http://127.0.0.1:%(port)d; }
    """

    def expect_untouched(self, response, vary, length=BR_LENGTH):
        """The headers of the upstream, and nothing of ours but Vary."""
        self.assertEqual(response.headers.get("content-length"), str(length))
        self.assertEqual(response.headers.get("vary"), "Accept-Encoding" if vary else None)

    def test_a_client_without_the_coding(self):
        for coding, packed_page in PACKED.items():
            other = "zstd" if coding == "br" else "br"
            for accept in (None, "gzip", "identity", other, f"{coding};q=0, gzip", "*;q=0"):
                with self.subTest(coding=coding, accept=accept):
                    response = self.get(f"/packed/{coding}", accept)
                    self.expect_plain(response)
                    self.assertEqual(response.headers["vary"], "Accept-Encoding")
                    self.assertEqual(response.headers["etag"], f"W/{ETAG}")
                    # Both are about the packed body.
                    self.assertNotIn("content-length", response.headers)
                    self.assertNotIn("accept-ranges", response.headers)
                    self.assertLess(len(packed_page), len(PAGE))

    def test_a_client_with_the_coding(self):
        for coding, packed_page in PACKED.items():
            for accept in (coding, f"gzip, {coding};q=0.1", "*", coding.upper()):
                with self.subTest(coding=coding, accept=accept):
                    response = self.get(f"/packed/{coding}", accept)
                    self.assertEqual(response.body, packed_page)
                    self.assertEqual(response.headers["content-encoding"], coding)
                    self.expect_untouched(response, vary=True, length=len(packed_page))
                    self.assertEqual(response.headers["etag"], ETAG)
                    self.assertEqual(response.headers["accept-ranges"], "bytes")

    def test_off(self):
        response = self.get("/off/br", "gzip")
        self.expect_packed(response, "br")
        self.expect_untouched(response, vary=False)
        self.assertEqual(response.headers["etag"], ETAG)

    def test_names_of_a_coding(self):
        self.expect_plain(self.get("/named/BR"))
        for name in ("gzip", "identity", "brotli", "br,gzip", "x-br", "dcz", "dcb"):
            with self.subTest(name=name):
                response = self.get(f"/named/{name}")
                self.assertEqual(response.headers["content-encoding"], name)
                self.assertEqual(response.body, PACKED["br"])
                self.expect_untouched(response, vary=False)

    def test_two_lines_of_codings(self):
        response = self.get("/twice")
        self.assertEqual(response.body, PACKED["br"])
        self.expect_untouched(response, vary=False)

    def test_headers_about_the_body(self):
        self.expect_plain(self.get("/marked/public"))
        for name in ("no-transform", "digest"):
            with self.subTest(name=name):
                response = self.get(f"/marked/{name}")
                self.expect_packed(response, "br")
                self.expect_untouched(response, vary=False)

    def test_a_part_of_a_body(self):
        response = self.get("/part")
        self.assertEqual(response.status, 206)
        self.assertEqual(response.headers["content-encoding"], "br")
        self.assertEqual(response.body, PACKED["br"][:100])

    def test_an_empty_response(self):
        response = self.get("/nothing")
        self.assertEqual((response.status, response.body), (200, b""))
        self.expect_untouched(response, vary=False, length=0)

    def test_a_status_without_a_body(self):
        response = self.get("/status/204")
        self.assertEqual((response.status, response.body), (204, b""))
        self.assertEqual(response.headers["content-encoding"], "br")
        self.assertNotIn("vary", response.headers)

    def test_slices(self):
        """Each slice is a request of its own, with the middle of a stream."""
        self.assertGreater(len(LONG_PACKED["br"]), 3 << 16)
        response = self.get("/sliced")
        self.expect_packed(response, "br", LONG)
        self.expect_untouched(response, vary=False, length=len(LONG_PACKED["br"]))

    def test_gunzip_next_to_it(self):
        self.expect_plain(self.get("/gzip", "br"))
        self.assertEqual(self.get("/gzip", "gzip").headers["content-encoding"], "gzip")

    def test_head(self):
        for accept in ("br", "gzip"):
            with self.subTest(accept=accept):
                get, head = (
                    self.get("/packed/br", accept, method=method) for method in ("GET", "HEAD")
                )
                for headers in (get.headers, head.headers):
                    for name in ("date", "transfer-encoding"):
                        headers.pop(name, None)
                self.assertEqual(head.headers, get.headers)
                self.assertEqual(head.wire, b"")


class OtherFilter(Case):
    """The module after a filter of another module, which has changed the headers."""

    @classmethod
    def setUpClass(cls):
        with load_order(REPLACED_VALUE_SO, harness.MODULE_SO):
            super().setUpClass()


class Lined(OtherFilter):
    """Another module has set the length of the response as a header line, as a script of perl
    or Lua does. nginx sends that line, whatever it knows of the length itself."""

    ROUTES = {"packed": packed, "lined": packed}
    MORE = "location /lined/ { length_line; proxy_pass http://127.0.0.1:%(port)d; }"

    def test_the_line_goes_with_the_packed_body(self):
        for coding in PACK:
            for accept in (None, "gzip", coding):
                with self.subTest(coding=coding, accept=accept):
                    response = self.get(f"/lined/{coding}", accept)
                    if accept == coding:
                        self.expect_packed(response, coding)
                        length = str(len(PACKED[coding]))
                        self.assertEqual(response.headers["content-length"], length)
                    else:
                        self.expect_plain(response)
                        self.assertNotIn("content-length", response.headers)


class TakenOut(OtherFilter):
    """Another module has taken out the header that names the coding, as one does that unpacks
    the body itself."""

    ROUTES = {"packed": packed, "taken": packed}
    MORE = """
    location /taken/ {
        removed_value Content-Encoding br;
        proxy_pass http://127.0.0.1:%(port)d;
    }
    """

    def test_a_coding_that_no_client_sees(self):
        """Then the response is not in that coding any more, and goes on as it is."""
        for accept in (None, "gzip", "br"):
            with self.subTest(accept=accept):
                response = self.get("/taken/br", accept)
                self.assertEqual(response.status, 200)
                self.assertNotIn("content-encoding", response.headers)
                self.assertEqual(response.body, PACKED["br"])
                self.assertEqual(response.headers["content-length"], str(BR_LENGTH))
                self.assertEqual(response.headers["etag"], ETAG)
                self.assertNotIn("vary", response.headers)
        # The same server unpacks a body of which the header is still there.
        for path in ("/taken/zstd", "/packed/br"):
            with self.subTest(path=path):
                self.expect_plain(self.get(path, "gzip"))


def long(request):
    request.reply(LONG_PACKED[request.argument], headers_of(request.argument))


def bytewise(request):
    """/bytewise/<coding>, each byte in a chunk of its own."""
    request.start(headers=headers_of(request.argument, Transfer_Encoding="chunked"))
    for byte in b"".join(IN_PIECES[request.argument]):
        request.chunk(bytes([byte]))
    request.chunk(b"")


def empty(request):
    """No byte of a body, which only the end of it tells."""
    request.start(headers=headers_of("br", Transfer_Encoding="chunked"))
    request.chunk(b"")


class Steps:
    """/steps/<coding>: sends one of the parts each time that the test calls go_on().
    `more` are headers for headers_of()."""

    def __init__(self, parts=IN_PIECES, **more):
        self.parts, self.more = parts, more
        self.turn = threading.Semaphore(0)
        self.go_on = self.turn.release

    def __call__(self, request):
        headers = headers_of(request.argument, Transfer_Encoding="chunked", **self.more)
        request.start(headers=headers)
        for part in self.parts[request.argument]:
            if not self.turn.acquire(timeout=20):
                request.close_connection = True
                return
            request.chunk(part)
        request.chunk(b"")


# /broken/<name>, and what the log says of it. The first frame of zstd has a window of 16 MiB,
# and a block of five bytes as they are. The other one has a block of a type that zstd does not
# have, and Brotli gets a block with a bit that must be 0.
WIDE_FRAME = bytes.fromhex("28b52ffd 0070 290000") + b"hello"
BAD_FRAME = bytes.fromhex("28b52ffd 0058 2f0000") + b"hello"
BAD_BLOCK = bytes.fromhex("0e0000")
CUT_OFF = "the body is cut off"
DAMAGED = "the body is damaged"
TRAILING = "there is data after the body"
WINDOW = "the body needs too large a window"
BROKEN = {
    "br-cut": (PACKED["br"][:-1], CUT_OFF),
    "br-cut-early": (PACKED["br"][:1], CUT_OFF),
    "br-cut-long": (LONG_PACKED["br"][:-1], CUT_OFF),
    "br-damaged": (bytes.fromhex("110000"), DAMAGED),
    "br-damaged-late": (brotli_pieces([LONG[:50000]], 22)[0] + BAD_BLOCK, DAMAGED),
    "br-trailing": (PACKED["br"] + b"x", TRAILING),
    "br-window": (b"".join(brotli_pieces([PAGE], 24)), WINDOW),
    "zstd-cut": (PACKED["zstd"][:-1], CUT_OFF),
    "zstd-cut-early": (PACKED["zstd"][:1], CUT_OFF),
    "zstd-cut-long": (LONG_PACKED["zstd"][:-1], CUT_OFF),
    "zstd-damaged": (BAD_FRAME, DAMAGED),
    "zstd-damaged-long": (LONG_PACKED["zstd"] + BAD_FRAME, DAMAGED),
    "zstd-trailing": (PACKED["zstd"] + b"x" * 20, TRAILING),
    "zstd-window": (WIDE_FRAME, WINDOW),
}


def broken(request):
    """For nginx it is a whole response, with the length that the header tells."""
    request.reply(BROKEN[request.argument][0], headers_of(request.argument.partition("-")[0]))


def zeros(request):
    """/zeros/<coding>/<MiB>: a few bytes or KiB, for as many MiB of zeros."""
    coding, size = request.argument.split("/")
    request.reply(PACK[coding](bytes(int(size) << 20)), headers_of(coding))


def stuck(request):
    """/stuck/<name>: a body of BROKEN, and its end only when the test wants it."""
    coding = request.argument.partition("-")[0]
    request.start(headers=headers_of(coding, Transfer_Encoding="chunked"))
    request.chunk(BROKEN[request.argument][0])
    stuck.go_on.acquire(timeout=20)
    stuck.ended.release()
    request.chunk(b"")


stuck.go_on, stuck.ended = threading.Semaphore(0), threading.Semaphore(0)


def spoilt(request):
    """/spoilt/<coding>/<anything>: a part of a long body, then what no decoder takes, and then
    the end, the last two when the test wants them."""
    go_on, ended = spoilt.go_on, spoilt.ended
    coding = request.argument.partition("/")[0]
    good, bad = SPOILT[coding]
    request.start(headers=headers_of(coding, Transfer_Encoding="chunked"))
    request.chunk(good)
    go_on.acquire(timeout=20)
    request.chunk(bad)
    go_on.acquire(timeout=20)
    ended.release()
    request.chunk(b"")


def around_spoilt(request):
    """/around/<path>: a page with a part from there."""
    request.reply(f'start <!--# include virtual="/{request.argument}" --> end'.encode())


# nginx can keep the last bytes of a chunk until it has the next one, so the first part must not
# need them: Brotli can be unpacked byte by byte, and zstd gets several frames.
SPOILT = {
    "br": (brotli_pieces([LONG[:50000]], 22)[0], BAD_BLOCK),
    "zstd": (b"".join(zstd(LONG[at : at + 10000]) for at in range(0, 50000, 10000)), BAD_FRAME),
}


def left(request):
    """/left/<coding>: a long body in three parts, the last two when the test wants them."""
    body = LONG_PACKED[request.argument]
    third = len(body) // 3
    request.start(headers=headers_of(request.argument, Transfer_Encoding="chunked"))
    request.chunk(body[:third])
    left.go_on.acquire(timeout=20)
    request.chunk(body[third : 2 * third])
    left.go_on.acquire(timeout=20)
    left.ended.release()
    request.chunk(body[2 * third :])
    request.chunk(b"")


left.go_on, left.ended = threading.Semaphore(0), threading.Semaphore(0)
steps = Steps()
hurried = Steps(X_Autocompress_Hint="low-latency")
hurried_ssi = Steps(WITH_COMMANDS, X_Autocompress_Hint="low-latency")


def with_dictionary(coding):
    """What goes before a body in dcz or dcb, and a decoder for the rest that has DICTIONARY."""
    size = ctypes.c_size_t(len(DICTIONARY))
    if coding == "dcz":
        stream = Zstd()
        stream.call("ZSTD_DCtx_loadDictionary", ctypes.c_char_p(DICTIONARY), size)
        return MAGIC + hashlib.sha256(DICTIONARY).digest(), stream
    stream = Brotli()
    types = (ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_char_p)
    attach = function("brotlidec", "BrotliDecoderAttachDictionary", ctypes.c_int, *types)
    # 0 is a raw dictionary, whose bytes have to stay where they are.
    attached = attach(stream.state, 0, size, DICTIONARY)
    if not attached:
        raise AssertionError
    return DCB_MAGIC + hashlib.sha256(DICTIONARY).digest(), stream


class Body(Case):
    """How the body goes through."""

    ROUTES = {
        "packed": packed,
        "long": long,
        "bytewise": bytewise,
        "empty": empty,
        "steps": steps,
        "hurried": hurried,
        "hurried-ssi": hurried_ssi,
        "broken": broken,
        "zeros": zeros,
    }
    MORE = """
    # nginx buffers here: only the hint makes the compressor send what it has.
    location /hurried/ {
        autocompress on;
        autocompress_upstream_hint on;
        proxy_http_version 1.1;
        proxy_pass http://127.0.0.1:%(port)d;
    }
    location /hurried-ssi/ {
        ssi on;
        autocompress on;
        autocompress_upstream_hint on;
        proxy_http_version 1.1;
        proxy_pass http://127.0.0.1:%(port)d;
    }
    location /unbuffered/ {
        proxy_buffering off;
        proxy_buffer_size 4k;
        proxy_pass http://127.0.0.1:%(port)d/;
    }
    """

    def refusals(self, start):
        """What the log says since then about responses that cannot be unpacked."""
        return [line for line in self.nginx.module_log(start) if line.startswith("cannot unpack")]

    def test_long(self):
        for place in ("", "/unbuffered"):
            for coding in PACK:
                with self.subTest(coding=coding, place=place):
                    self.expect_plain(self.get(f"{place}/long/{coding}"), LONG)

    def test_a_slow_client(self):
        """All output buffers are busy again and again, and the client still gets it all."""
        for coding in PACK:
            with self.subTest(coding=coding):
                sock = connect(self.nginx.port, f"/long/{coding}", receive_buffer=4096)
                raw = b""
                with sock:
                    while part := sock.recv(2000):
                        raw += part
                self.expect_plain(Response(raw), LONG)

    def test_a_byte_at_a_time(self):
        for place in ("", "/unbuffered"):
            for coding in PACK:
                with self.subTest(coding=coding, place=place):
                    response = self.get(f"{place}/bytewise/{coding}")
                    self.expect_plain(response, b"".join(PIECES))

    def test_no_byte_at_all(self):
        self.expect_plain(self.get("/empty"), b"")

    def test_goes_on_as_it_comes(self):
        """The client gets the headers before there is a body, then each piece as soon as the
        upstream has sent it."""
        for coding in PACK:
            with self.subTest(coding=coding):
                sock = connect(self.nginx.port, f"/steps/{coding}", {"Accept-Encoding": "gzip"})
                with sock:
                    # Less than the upstream waits for go_on(), after which it gives up.
                    sock.settimeout(10)
                    response = http.client.HTTPResponse(sock)
                    response.begin()
                    self.assertEqual(response.status, 200)
                    self.assertIsNone(response.getheader("content-encoding"))
                    for piece in PIECES:
                        steps.go_on()
                        got = b""
                        # Only the body counts, not what is around each chunk of it.
                        while len(got) < len(piece):
                            data = response.read1(1 << 16)
                            self.assertTrue(data, "the response ended")
                            got += data
                        self.assertEqual(got, piece)
                    steps.go_on()
                    self.assertEqual(response.read(), b"")

    def test_low_latency(self):
        """The upstream asks for low latency: each piece is unpacked, compressed in gzip and
        sent before the next one is there. After each command SSI passes on an empty buffer,
        so there the last buffer of a piece has none of the text."""
        places = {"hurried": hurried, "hurried-ssi": hurried_ssi}
        for (place, upstream), coding in itertools.product(places.items(), PACK):
            with self.subTest(place=place, coding=coding):
                sock = connect(self.nginx.port, f"/{place}/{coding}", {"Accept-Encoding": "gzip"})
                with sock:
                    # Less than the upstream waits for go_on(), after which it gives up.
                    sock.settimeout(10)
                    upstream.go_on()
                    response = http.client.HTTPResponse(sock)
                    response.begin()
                    self.assertEqual(response.getheader("content-encoding"), "gzip")
                    self.assertIsNone(response.getheader("x-autocompress-hint"))
                    unpacker, got, sent = zlib.decompressobj(31), b"", b""
                    for number, piece in enumerate(PIECES):
                        if number:
                            upstream.go_on()
                        sent += piece
                        while len(got) < len(sent):
                            data = response.read1(1 << 16)
                            self.assertTrue(data, "the response ended")
                            got += unpacker.decompress(data)
                        self.assertEqual(got, sent)
                    upstream.go_on()
                    got += unpacker.decompress(response.read())
                self.assertTrue(unpacker.eof)
                self.assertEqual(got, b"".join(PIECES))

    def test_broken(self):
        """The client must see that it does not have the whole body."""
        for name, (_, reason) in BROKEN.items():
            with self.subTest(name=name):
                start = len(self.nginx.module_log())
                raw = read_all(connect(self.nginx.port, f"/broken/{name}"))
                # nginx holds a short start back, so there can be no response at all.
                if raw or name.endswith("-long"):
                    response = Response(raw)
                    self.assertEqual(response.status, 200)
                    self.assertNotIn("content-encoding", response.headers)
                    with self.assertRaisesRegex(AssertionError, "cut short"):
                        _ = response.body
                self.assertEqual(self.refusals(start), [f"cannot unpack the response: {reason}"])
        self.expect_plain(self.get("/packed/br"))

    def test_http_1_0(self):
        """The end of the connection is the end of the body, whole or not. Such a client can
        only be told nothing wrong: there is no length."""
        for coding in PACK:
            with self.subTest(coding=coding):
                whole = self.get(f"/long/{coding}", version="1.0")
                self.expect_plain(whole, LONG)
                start = len(self.nginx.module_log())
                cut = self.get(f"/broken/{coding}-cut-long", version="1.0")
                self.assertEqual(self.refusals(start), [f"cannot unpack the response: {CUT_OFF}"])
                self.assertLess(len(cut.body), len(LONG))
                self.assertTrue(LONG.startswith(cut.body))
                for response in (whole, cut):
                    response.headers.pop("date")
                    self.assertNotIn("content-length", response.headers)
                    self.assertNotIn("transfer-encoding", response.headers)
                self.assertEqual((cut.status, cut.headers), (whole.status, whole.headers))

    def count_zeros(self, coding, size):
        """How many of so many MiB arrive, and the last bytes of the response. Nothing else in
        a response is a zero."""
        count, end = 0, b""
        with connect(self.nginx.port, f"/zeros/{coding}/{size}") as sock:
            while part := sock.recv(1 << 18):
                count += part.count(0)
                end = (end + part)[-5:]
        return count, end

    def test_a_bomb(self):
        """64 MiB are allowed, and 1032 times what the upstream sent on top of that."""
        last_chunk = b"0\r\n\r\n"
        for coding, pack in PACK.items():
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                self.assertEqual(self.count_zeros(coding, 63), (63 << 20, last_chunk))
                self.assertEqual(self.refusals(start), [])
                count, end = self.count_zeros(coding, 70)
                self.assertLessEqual(count, (64 << 20) + 1032 * len(pack(bytes(70 << 20))))
                self.assertLess(count, 70 << 20)
                self.assertNotEqual(end, last_chunk)
                self.assertEqual(
                    self.refusals(start), ["cannot unpack the response: the body becomes too large"]
                )


# A page of SSI, packed as well. nginx asks for both parts at once, and the second one waits
# until the first one is out.
PARTS = ("<p>first</p>", "<p>second</p>", "<p>end</p>")
SSI_PAGE = """%s<!--# include virtual="/steps/%s" -->%s<!--# include virtual="/%s/%s" -->%s"""
# A few bytes, once packed: the decoder has read all of them long before its output is out.
FLAT = b"flat " * (1 << 20)
FLAT_PACKED = {coding: pack(FLAT) for coding, pack in PACK.items()}
second_is_sent = threading.Semaphore(0)


def ssi(request):
    """/ssi/<coding of the page>/<coding of the parts>/<path of the second part>"""
    coding, part, path = request.argument.split("/", 2)
    first, second, end = PARTS
    page = (SSI_PAGE % (first, part, second, path, part, end)).encode()
    if coding == "plain":
        request.reply(page)
    else:
        request.reply(PACK[coding](page), headers_of(coding))


def second_part(bodies):
    def reply(request):
        request.reply(bodies[request.argument], headers_of(request.argument))
        second_is_sent.release()

    return reply


class Dictionary(Case):
    """A client that has a dictionary, and takes no other coding than dcz or dcb."""

    ROUTES = {
        "packed": packed,
        "hurried": hurried,
        "spoilt": spoilt,
        "around": around_spoilt,
    }
    OUTER = "proxy_cache_path cache keys_zone=pages:1m;"
    MORE = """
    location ~ ^/(kept|spoilt)/ {
        %(proxy)s
        proxy_cache pages;
        proxy_cache_valid 1h;
        proxy_http_version 1.1;
        add_header X-Cache $upstream_cache_status;
        proxy_pass http://127.0.0.1:%(port)d;
    }
    location /around/ { %(proxy)s ssi on; proxy_pass http://127.0.0.1:%(port)d; }
    """

    @classmethod
    def setUpClass(cls):
        cls.ROUTES = {**cls.ROUTES, "kept": kept}
        root = web_root({"a.dict": DICTIONARY}, cls.addClassCleanup)
        cls.PROXY = f"""
            autocompress on;
            autocompress_upstream_hint on;
            zstd_dcz_dict_file {root}/a.dict;
            zstd_dcz_assume_secure_transport on;
        """
        super().setUpClass()

    def test_a_cached_page_and_its_304(self):
        """The cache has the page as it came. Only the dictionary decides here what the client
        gets of it, so the 200, the answer to HEAD and the 304 all name its headers in Vary."""
        other = "gzip"
        for came, coding in itertools.product(PACK, ("dcz", "dcb")):
            path = f"/kept/{came}/with-{coding}"
            for number, (accept, available, sent) in enumerate(
                (
                    (coding, HAS, coding),
                    (coding, None, None),
                    (f"{other}, {coding}", HAS, coding),
                    (f"{other}, {coding}", None, other),
                )
            ):
                with self.subTest(came=came, accept=accept, available=available):
                    headers = [("Available-Dictionary", available)] if available else []
                    page = self.get(path, accept, headers=headers)
                    self.assertEqual(page.headers["x-cache"], "HIT" if number else "MISS")
                    self.assertEqual(page.headers.get("content-encoding"), sent)
                    self.assertEqual(page.headers["etag"], f"W/{ETAG}")
                    self.assertEqual(vary_of(page), ["Accept-Encoding", VARY])
                    if sent == coding:
                        start, unpacker = with_dictionary(coding)
                        self.assertEqual(page.body[: len(start)], start)
                        self.assertEqual(unpacker.decompress(page.body[len(start) :]), PAGE)
                        self.assertTrue(unpacker.eof)
                    else:
                        self.assertEqual(unpack(page.body, sent), PAGE)
                    head = self.get(path, accept, headers=headers, method="HEAD")
                    match = [*headers, ("If-None-Match", ETAG)]
                    same = self.get(path, accept, headers=match)
                    self.assertEqual((same.status, same.wire), (304, b""))
                    self.assertEqual(head.headers.get("content-encoding"), sent)
                    for name, answer in (("HEAD", head), ("304", same)):
                        self.assertEqual(answer.headers["etag"], page.headers["etag"], name)
                        self.assertEqual(vary_of(answer), vary_of(page), name)

    def test_the_memory_after_an_error(self):
        """The body turns out to be damaged when a part of it has already been compressed. nginx
        reads on for its cache, but nothing is left to compress, so the compressor goes too. If
        the body is a part of a page, that is the compressor of the page."""
        cases = (
            *itertools.product(("",), PACK, ("gzip", "dcz", "dcb")),
            *itertools.product(("/around",), PACK, ("gzip",)),
        )
        for number, (place, came, coding) in enumerate(cases):
            with self.subTest(place=place, came=came, coding=coding):
                # New ones, so that a failure here does not disturb the next body.
                go_on, ended = threading.Semaphore(0), threading.Semaphore(0)
                spoilt.go_on, spoilt.ended = go_on, ended
                start = len(self.nginx.module_log())
                headers = {"Accept-Encoding": coding, "Available-Dictionary": HAS}

                def logged(text, start=start):
                    return any(text in line for line in self.nginx.module_log(start))

                try:
                    # Not one that the cache has already.
                    path = f"{place}/spoilt/{came}/{number}"
                    with connect(self.nginx.port, path, headers):
                        wait_for(lambda: logged(", level "), "the compressor")
                        self.assertFalse(logged("compressor returned"))
                        go_on.release()
                        wait_for(lambda: logged("cannot unpack"), "the error")
                        wait_for(lambda: logged("compressor returned"), "the compressor's end")
                        self.assertTrue(logged("other responses take 0 bytes"))
                        # All of that while nginx waits for the rest.
                        self.assertFalse(ended.acquire(blocking=False))
                finally:
                    go_on.release(2)
                    # Whatever happened, the next one begins without this one.
                    if logged(", level "):
                        wait_for(lambda: logged("compressor returned"), "the end of the request")
                self.assertTrue(ended.acquire(timeout=20))

    def test_a_client_with_the_plain_coding_too(self):
        """It gets what the upstream sent: a dictionary is no reason to unpack that."""
        available = [("Available-Dictionary", HAS)]
        for coding, accept in (("br", "br, dcb"), ("zstd", "zstd, dcz")):
            with self.subTest(coding=coding):
                response = self.get(f"/packed/{coding}", accept, headers=available)
                self.expect_packed(response, coding)
                self.assertEqual(response.body, PACKED[coding])

    def test_low_latency(self):
        """Each piece is unpacked, compressed with the dictionary and sent before the next one
        is there. The first has the magic number and the hash of the dictionary before it."""
        for came, coding in itertools.product(PACK, ("dcz", "dcb")):
            with self.subTest(came=came, coding=coding):
                headers = {"Accept-Encoding": coding, "Available-Dictionary": HAS}
                start, unpacker = with_dictionary(coding)
                sock = connect(self.nginx.port, f"/hurried/{came}", headers)
                with sock:
                    # Less than the upstream waits for go_on(), after which it gives up.
                    sock.settimeout(10)
                    hurried.go_on()
                    response = http.client.HTTPResponse(sock)
                    response.begin()
                    self.assertEqual(response.getheader("content-encoding"), coding)
                    self.assertIsNone(response.getheader("x-autocompress-hint"))
                    self.assertEqual(response.read(len(start)), start)
                    got = sent = b""
                    for number, piece in enumerate(PIECES):
                        if number:
                            hurried.go_on()
                        sent += piece
                        while len(got) < len(sent):
                            data = response.read1(1 << 16)
                            self.assertTrue(data, "the response ended")
                            got += unpacker.decompress(data)
                        self.assertEqual(got, sent)
                    hurried.go_on()
                    got += unpacker.decompress(response.read())
                self.assertTrue(unpacker.eof)
                self.assertEqual(unpacker.unused_data, b"")
                self.assertEqual(got, b"".join(PIECES))


class Page(Case):
    """The filters after this one get the plain body."""

    ROUTES = {
        "packed": packed,
        "steps": steps,
        "ssi": ssi,
        "ssi-again": ssi,
        **dict.fromkeys(("again", "legacy", "sub", "sub-again"), packed),
        "long": second_part(LONG_PACKED),
        "flat": second_part(FLAT_PACKED),
    }
    SECOND = {"long": LONG, "flat": FLAT, "unbuffered/long": LONG, "unbuffered/flat": FLAT}
    MORE = """
    location /ssi/ { ssi on; proxy_pass http://127.0.0.1:%(port)d; }
    location /ssi-again/ { autocompress on; ssi on; proxy_pass http://127.0.0.1:%(port)d; }
    location /again/ { autocompress on; proxy_pass http://127.0.0.1:%(port)d; }
    location /legacy/ { gzip on; proxy_pass http://127.0.0.1:%(port)d; }
    sub_filter_once off;
    location /sub/ {
        sub_filter "of the page" "of another page";
        proxy_pass http://127.0.0.1:%(port)d;
    }
    location /sub-again/ {
        autocompress on;
        sub_filter "of the page" "of another page";
        proxy_pass http://127.0.0.1:%(port)d;
    }
    location /unbuffered/ { proxy_buffering off; proxy_pass http://127.0.0.1:%(port)d/; }
    """

    def page(self, page, coding, second, accept, receive_buffer=None, place="ssi"):
        """The response and the body that it must have. The second part of the page has come
        before the first one goes on."""
        path, headers = f"/{place}/{page}/{coding}/{second}", {"Accept-Encoding": accept}
        sock = connect(self.nginx.port, path, headers, receive_buffer=receive_buffer)
        with sock:
            self.assertTrue(second_is_sent.acquire(timeout=20))
            # One worker: it has seen what came before this.
            self.expect_plain(self.get("/packed/br"))
            for _ in range(len(PIECES) + 1):
                steps.go_on()
            response = Response(read_all(sock))
        start, middle, end = (text.encode() for text in PARTS)
        return response, b"".join((start, *PIECES, middle, self.SECOND[second], end))

    def test_parts_of_a_page(self):
        """They are plain, whatever the client accepts: the page around them is."""
        for coding in PACK:
            for second in self.SECOND:
                with self.subTest(coding=coding, second=second):
                    self.expect_plain(*self.page("plain", coding, second, f"gzip, {coding}"))

    def test_a_slow_client(self):
        """nginx does not end a part because the client has not taken all of it yet."""
        for coding in PACK:
            for second in self.SECOND:
                with self.subTest(coding=coding, second=second):
                    page = self.page("plain", coding, second, "gzip", receive_buffer=4096)
                    self.expect_plain(*page)

    def test_a_packed_page_with_parts(self):
        for coding in PACK:
            with self.subTest(coding=coding):
                self.expect_plain(*self.page(coding, coding, "long", "gzip"))

    def test_a_page_that_is_compressed(self):
        """Its parts are unpacked and the whole page is packed, also in the same coding."""
        for coding in PACK:
            for accept in ("br", "zstd", "gzip"):
                with self.subTest(coding=coding, accept=accept):
                    response, body = self.page("plain", coding, "long", accept, place="ssi-again")
                    self.expect_packed(response, accept, body)

    def test_another_coding(self):
        """Packed again, once, with the headers of what is sent."""
        for coding, other in (("br", "zstd"), ("zstd", "br")):
            for place, accept in (
                ("again", other),
                ("again", "gzip"),
                ("again", "deflate"),
                ("legacy", "gzip"),
            ):
                with self.subTest(coding=coding, place=place, accept=accept):
                    get, head = (
                        self.get(f"/{place}/{coding}", accept, method=method)
                        for method in ("GET", "HEAD")
                    )
                    self.expect_packed(get, accept)
                    self.assertEqual(get.headers["etag"], f"W/{ETAG}")
                    self.assertNotIn("content-length", get.headers)
                    self.assertNotIn("accept-ranges", get.headers)
                    self.assertEqual(get.raw.lower().count(b"\r\nvary: accept-encoding\r\n"), 1)
                    self.assertEqual(get.raw.lower().count(b"\r\ncontent-encoding: "), 1)
                    self.assertEqual(head.wire, b"")
                    for name in ("content-encoding", "etag", "vary", "content-length"):
                        self.assertEqual(head.headers.get(name), get.headers.get(name), name)

    def test_not_packed_again(self):
        """A client that accepts what the upstream sent gets just that, and one that accepts
        nothing a plain body."""
        for coding, packed_page in PACKED.items():
            for place in ("again", "legacy"):
                with self.subTest(coding=coding, place=place):
                    response = self.get(f"/{place}/{coding}", f"{coding};q=0.1, gzip, deflate")
                    self.assertEqual(response.headers["content-encoding"], coding)
                    self.assertEqual(response.headers["content-length"], str(len(packed_page)))
                    self.assertEqual(response.headers["etag"], ETAG)
                    self.assertEqual(response.body, packed_page)
                    self.expect_plain(self.get(f"/{place}/{coding}"))

    def test_sub_filter(self):
        """It works on the plain body, before that is packed again. What the client accepts as
        it is stays as it is."""
        changed = PAGE.replace(b"of the page", b"of another page")
        for coding, other in (("br", "zstd"), ("zstd", "br")):
            with self.subTest(coding=coding):
                self.expect_plain(self.get(f"/sub/{coding}", "gzip"), changed)
                self.expect_packed(self.get(f"/sub-again/{coding}", other), other, changed)
                self.expect_packed(self.get(f"/sub/{coding}", coding), coding)


def kept(request):
    """/<place>/<coding>/<anything>: what a cache keeps, with a Vary only where it has to be."""
    kept.asked.append(request.path)
    coding = request.argument.partition("/")[0]
    request.reply(
        PACKED[coding] if coding in PACKED else gzip.compress(PAGE),
        headers_of(coding, Cache_Control="max-age=600", Last_Modified=CHANGED),
    )


def kept_fixed(request):
    request.reply(PACKED["br"], headers_of("br", Cache_Control="no-transform, max-age=600"))


def kept_plain(request):
    """/<place>/<name>: a page for the cache that is not packed. /<place>/empty has the header for
    a coding all the same, with nothing in it."""
    headers = headers_of("", Cache_Control="max-age=600", Last_Modified=CHANGED)
    if request.argument != "empty":
        del headers["Content-Encoding"]
    request.reply(PAGE, headers)


def hinted(request):
    """/hinted/<coding>/<anything>: as kept, and the upstream asks for a plain response."""
    coding = request.argument.partition("/")[0]
    headers = headers_of(
        coding, Cache_Control="max-age=600", Last_Modified=CHANGED, X_Autocompress_Hint="bypass"
    )
    request.reply(PACKED[coding], headers)


kept.asked = []
CHANGED = "Mon, 02 Nov 2026 10:00:00 GMT"
# What a client can send: nothing, each coding, and what no page here is in.
CLIENTS = (None, "br", "zstd", "gzip", "deflate", "br;q=0, zstd;q=0, *", "gzip, br, zstd")


class Cached(Case):
    """nginx's cache keeps what the upstream sent, and a 304 is like its 200."""

    OUTER = """
    proxy_cache_path cache keys_zone=pages:1m;
    map $status $digest { 200 "sha-256=:AAAA:"; }
    """
    # With sendfile, nginx leaves a page of the cache on the disk if no filter asks for its bytes.
    CACHE = "sendfile on; proxy_cache pages; add_header X-Cache $upstream_cache_status;"
    PLACES = ("only", "again", "legacy")
    ROUTES = {
        **dict.fromkeys((*PLACES, "without", "ruled", "guarded", "skipped"), kept),
        "fixed": kept_fixed,
        "hinted": hinted,
        "packed": packed,
        **dict.fromkeys(("plain", "plain-off"), kept_plain),
    }
    MORE = f"""
    location /only/ {{ {CACHE} proxy_pass http://127.0.0.1:%(port)d; }}
    location /again/ {{ autocompress on; {CACHE} proxy_pass http://127.0.0.1:%(port)d; }}
    location /legacy/ {{ gzip on; {CACHE} proxy_pass http://127.0.0.1:%(port)d; }}
    location /fixed/ {{ autocompress on; {CACHE} proxy_pass http://127.0.0.1:%(port)d; }}
    location /hinted/ {{
        autocompress on;
        autocompress_upstream_hint on;
        {CACHE}
        proxy_pass http://127.0.0.1:%(port)d;
    }}
    location /ruled/ {{
        {CACHE}
        add_header Repr-Digest $digest;
        proxy_pass http://127.0.0.1:%(port)d;
    }}
    location /guarded/ {{
        autocompress on;
        autocompress_bypass $arg_stay;
        {CACHE}
        proxy_pass http://127.0.0.1:%(port)d;
    }}
    location /skipped/ {{
        autocompress on;
        # For the length of the plain body, which nobody knows: not that of the packed one.
        gzip_min_length 1m;
        zstd_bypass $http_x_plain;
        zstd_bypass_vary X-Plain;
        {CACHE}
        proxy_pass http://127.0.0.1:%(port)d;
    }}
    location /plain/ {{ autocompress on; {CACHE} proxy_pass http://127.0.0.1:%(port)d; }}
    location /plain-off/ {{
        autocompress_decompress off;
        autocompress on;
        {CACHE}
        proxy_pass http://127.0.0.1:%(port)d;
    }}
    location /without/ {{
        autocompress_decompress off;
        autocompress on;
        {CACHE}
        proxy_pass http://127.0.0.1:%(port)d;
    }}
    """

    def coding_for(self, place, coding, accept):
        """What the client gets at this place, None for a plain body."""
        accepted = {
            None: (),
            "br;q=0, zstd;q=0, *": ("gzip", "deflate"),
            "gzip, br, zstd": ("br", "zstd", "gzip"),
        }.get(accept, (accept,))
        if coding in accepted:
            return coding
        if place == "legacy" and "gzip" not in (accept or ""):
            # nginx's own gzip wants to see its name.
            return None
        packs = {"only": (), "again": ("zstd", "br", "gzip", "deflate"), "legacy": ("gzip",)}
        return next((other for other in packs[place] if other in accepted), None)

    def test_the_cache_keeps_what_came(self):
        """Whoever comes first, the upstream is asked once and each client gets its own."""
        for place in self.PLACES:
            for coding in PACK:
                for first in (None, coding, "gzip"):
                    with self.subTest(place=place, coding=coding, first=first):
                        path = f"/{place}/{coding}/first-{first}"
                        before = len(kept.asked)
                        for number, accept in enumerate((first, *CLIENTS)):
                            response = self.get(path, accept)
                            state = "HIT" if number else "MISS"
                            self.assertEqual(response.headers["x-cache"], state)
                            self.assertEqual(response.headers["vary"], "Accept-Encoding")
                            sent = self.coding_for(place, coding, accept)
                            self.assertEqual(response.headers.get("content-encoding"), sent)
                            self.assertEqual(unpack(response.body, sent), PAGE)
                            if sent == coding:
                                self.assertEqual(response.body, PACKED[coding])
                        self.assertEqual(kept.asked[before:], [path])

    def expect_like_its_200(self, path, accept, etag, vary="Accept-Encoding", **options):
        """The headers that RFC 9110, section 15.4.5, wants in a 304."""
        page = self.get(path, accept, **options)
        self.assertEqual(page.status, 200)
        self.assertEqual((page.headers.get("vary"), page.headers["etag"]), (vary, etag))
        for condition in (("If-None-Match", etag), ("If-Modified-Since", CHANGED)):
            if condition[0] == "If-Modified-Since" and "last-modified" not in page.headers:
                continue
            same = self.get(path, accept, headers=[condition], **options)
            self.assertEqual((same.status, same.wire), (304, b""), condition)
            for name in ("vary", "etag", "cache-control", "last-modified"):
                self.assertEqual(same.headers.get(name), page.headers.get(name), name)
            for name in ("content-encoding", "content-length", "accept-ranges"):
                self.assertNotIn(name, same.headers)

    def test_a_304_is_like_its_200(self):
        for place in self.PLACES:
            for coding in PACK:
                for accept in CLIENTS:
                    for method in ("GET", "HEAD"):
                        with self.subTest(place=place, coding=coding, accept=accept, method=method):
                            sent = self.coding_for(place, coding, accept)
                            self.expect_like_its_200(
                                f"/{place}/{coding}/304",
                                accept,
                                ETAG if sent == coding else f"W/{ETAG}",
                                method=method,
                            )

    def test_the_304_of_a_page_that_stays(self):
        """The headers that rule it out come from the upstream or from nginx, and one that
        only the 200 has counts for the 304 as well."""
        for path in ("/fixed/br", "/ruled/br/a", "/without/br/a"):
            for accept in (None, "br", "gzip"):
                with self.subTest(path=path, accept=accept):
                    vary = self.get(path, accept).headers.get("vary")
                    self.expect_packed(self.get(path, accept), "br")
                    self.expect_like_its_200(path, accept, ETAG, vary)

    def test_the_304_of_a_page_in_gzip(self):
        """That is gunzip's work, which is not on here."""
        for place in self.PLACES:
            with self.subTest(place=place):
                vary = self.get(f"/{place}/gzip/a").headers.get("vary")
                self.expect_like_its_200(f"/{place}/gzip/a", None, ETAG, vary)

    def test_the_hint_to_leave_a_page_plain(self):
        """`bypass` of the hint is about compression: the page is unpacked all the same, from
        the upstream and from the cache."""
        for coding in PACK:
            with self.subTest(coding=coding):
                path = f"/hinted/{coding}/a"
                for state in ("MISS", "HIT"):
                    response = self.get(path, "gzip")
                    self.assertEqual(response.headers["x-cache"], state)
                    self.expect_plain(response)
                    self.assertEqual(response.headers["etag"], f"W/{ETAG}")
                    self.assertNotIn("x-autocompress-hint", response.headers)
                came = self.get(path, coding)
                self.expect_packed(came, coding)
                self.assertEqual(came.body, PACKED[coding])
                self.assertEqual(came.headers["etag"], ETAG)
                self.assertNotIn("x-autocompress-hint", came.headers)
                # The client refuses the plain body, so the hint counts for nothing.
                self.expect_packed(self.get(path, "gzip, identity;q=0"), "gzip")
                self.expect_like_its_200(path, "gzip", f"W/{ETAG}")
                self.expect_like_its_200(path, coding, ETAG)
                # Without the hint the same client gets gzip.
                self.expect_packed(self.get(f"/again/{coding}/a", "gzip"), "gzip")

    def test_the_304_of_a_page_without_a_coding(self):
        """There is nothing to unpack, so only the compressor decides about its headers. A header
        without a value names no coding."""
        for place, name in itertools.product(("plain", "plain-off"), ("none", "empty")):
            for accept in (None, "gzip", "br", "zstd"):
                with self.subTest(place=place, name=name, accept=accept):
                    path = f"/{place}/{name}"
                    page = self.get(path, accept)
                    self.assertEqual(unpack(page.body, accept), PAGE)
                    self.expect_like_its_200(path, accept, f"W/{ETAG}" if accept else ETAG)

    def test_the_304_of_a_page_that_is_not_packed_again(self):
        """The bypass is for the compressor: the page is unpacked all the same."""
        for path in ("/guarded/br/a", "/guarded/br/a?stay=1"):
            with self.subTest(path=path):
                self.expect_like_its_200(path, "gzip", f"W/{ETAG}")
                self.expect_like_its_200(path, "br", ETAG)

    def test_the_304_and_the_header_of_a_bypass(self):
        """The 200 names it in Vary if the page is unpacked and could be packed again."""
        both = ["Accept-Encoding", "X-Plain"]
        for coding, plain in itertools.product(PACK, (None, "1")):
            path = f"/skipped/{coding}/a"
            headers = [("X-Plain", plain)] if plain else []
            for accept, vary, sent in (
                ("gzip", both, None if plain else "gzip"),
                (None, both, None),
                (coding, both[:1], coding),
            ):
                with self.subTest(coding=coding, plain=plain, accept=accept):
                    page = self.get(path, accept, headers=[*headers])
                    self.assertEqual(page.headers.get("content-encoding"), sent)
                    self.assertEqual(unpack(page.body, sent), PAGE)
                    match = [*headers, ("If-None-Match", ETAG)]
                    same = self.get(path, accept, headers=match)
                    self.assertEqual((same.status, same.wire), (304, b""))
                    self.assertEqual(same.headers["etag"], page.headers["etag"])
                    for name, answer in (("200", page), ("304", same)):
                        self.assertEqual(vary_of(answer), vary, name)


class Files(Case):
    """A file that is there in one coding only, for clients of every kind."""

    MORE = """
    # With sendfile, nginx leaves a file on the disk if no filter asks for its bytes.
    location /files/ {
        sendfile on;
        brotli_static always;
        zstd_static always;
        alias %(files)s/;
    }
    """

    @classmethod
    def setUpClass(cls):
        files = {
            f"page.{coding}{end}": PACKED[coding]
            for coding, end in (("br", ".br"), ("zstd", ".zst"))
        }
        cls.MORE = cls.MORE.replace("%(files)s", str(web_root(files, cls.addClassCleanup)))
        super().setUpClass()

    def test_file(self):
        """Its 304 has the headers of its 200, too."""
        for coding in PACK:
            path = f"/files/page.{coding}"
            for accept in (None, "gzip", coding):
                with self.subTest(coding=coding, accept=accept):
                    page = self.get(path, accept)
                    tag = page.headers["etag"]
                    self.assertEqual(tag.startswith("W/"), accept != coding)
                    self.assertEqual(page.headers["vary"], "Accept-Encoding")
                    if accept == coding:
                        self.expect_packed(page, coding)
                    else:
                        self.expect_plain(page)
                    same = self.get(path, accept, headers=[("If-None-Match", tag)])
                    self.assertEqual((same.status, same.wire), (304, b""))
                    self.assertEqual(same.headers["etag"], tag)
                    self.assertEqual(same.headers["vary"], "Accept-Encoding")

    def test_a_range(self):
        """Of a file nginx sends ranges. One of the packed body says nothing of the plain one."""
        span = [("Range", "bytes=0-9")]
        for coding in PACK:
            with self.subTest(coding=coding):
                path = f"/files/page.{coding}"
                self.expect_plain(self.get(path, headers=span))
                response = self.get(path, coding, headers=span)
                self.assertEqual((response.status, response.wire), (206, PACKED[coding][:10]))


def around(request):
    """/around/<path>: a page that is not packed, with that part in it."""
    request.reply(b'start <!--# include virtual="/%s" --> end' % request.argument.encode())


# The first frame needs little memory. The next one, of the same five bytes, has a window of
# 8 MiB. After so many small ones libzstd gives that back.
LARGE_FRAME = bytes.fromhex("28b52ffd 0068 290000") + b"hello"
GROWS = (b"small ", b"hello", b"x" * 200, b" end")
GROWS_PACKED = (zstd(GROWS[0]), LARGE_FRAME, zstd(b"x") * 200, zstd(GROWS[3]))
# One that a decoder skips, with three bytes in it.
SKIPPED_FRAME = bytes.fromhex("5a2a4d18 03000000 010203")


class Growing:
    """/growing/<number>: a client, and the upstream that sends it GROWS part by part, or these
    other parts: what is in them, and how they come."""

    every = []

    def __init__(self, port, plain=GROWS, frames=GROWS_PACKED):
        self.turn, self.sent = threading.Semaphore(0), threading.Semaphore(0)
        self.raw, self.parts, self.frames = b"", iter(plain), frames
        self.every.append(self)
        self.sock = connect(port, f"/growing/{len(self.every) - 1}")

    @classmethod
    def answer(cls, request):
        client = cls.every[int(request.argument)]
        request.start(headers=headers_of("zstd", Transfer_Encoding="chunked"))
        for part in client.frames:
            if not client.turn.acquire(timeout=20):
                request.close_connection = True
                return
            request.chunk(part)
            client.sent.release()
        request.chunk(b"")

    def go_on(self):
        """Whether the next part came."""
        part = next(self.parts)
        self.turn.release()
        if not self.sent.acquire(timeout=20):
            return False
        while part not in self.raw:
            data = self.sock.recv(1 << 16)
            if not data:
                return False
            self.raw += data
        return True

    def end(self):
        self.raw += read_all(self.sock)
        return Response(self.raw)


# The codings that `mirror` has asked the upstream for.
COPIES = []


def copied(request):
    """/copied/<coding>: as /packed/<coding>, and it is noted that the upstream was asked."""
    COPIES.append(request.argument)
    packed(request)


class Memory(Case):
    """A response counts for autocompress_memory while its decoder is there."""

    OUTER = "autocompress_memory 16m; proxy_cache_path cache keys_zone=pages:1m;"
    ROUTES = {
        "packed": packed,
        "steps": steps,
        "broken": broken,
        "stuck": stuck,
        "left": left,
        "kept": kept,
        "around": around,
        "growing": Growing.answer,
        "mirrored": lambda request: request.reply(PAGE),
        "copied": copied,
    }
    MORE = """
    location /growing/ {
        proxy_buffering off;
        proxy_http_version 1.1;
        proxy_pass http://127.0.0.1:%(port)d;
    }
    location ~ ^/(stuck|left)/ {
        proxy_cache pages;
        proxy_cache_valid 1h;
        proxy_http_version 1.1;
        proxy_pass http://127.0.0.1:%(port)d;
    }
    location /kept/ { proxy_cache pages; proxy_pass http://127.0.0.1:%(port)d; }
    location /around/ { ssi on; proxy_pass http://127.0.0.1:%(port)d; }
    # Another cache in front of that one.
    location ~ ^/front(/around/.*) {
        proxy_cache pages;
        proxy_cache_valid 1h;
        proxy_http_version 1.1;
        add_header X-Cache $upstream_cache_status;
        proxy_pass http://127.0.0.1:$server_port$1;
    }
    """ + "".join(
        # One for each coding: `mirror` takes no variables.
        f"location = /mirrored/{coding} {{ mirror /copied/{coding}; "
        "proxy_pass http://127.0.0.1:%(port)d; }\n"
        for coding in PACK
    )
    WARNING = "is used up"

    def test_a_response_too_many(self):
        """The first one has no body yet, so it counts for the largest window. With the first
        byte the window is known, and there is room for the next."""
        sock = connect(self.nginx.port, "/steps/br")
        with sock:
            raw = read_until(sock, HEADERS_END)
            response = self.get("/packed/br")
            self.expect_packed(response, "br")
            self.assertEqual(response.headers["vary"], "Accept-Encoding")
            self.assertEqual(response.headers["etag"], ETAG)
            warnings = [line for line in self.nginx.module_log() if self.WARNING in line]
            self.assertEqual(len(warnings), 1)
            self.assertIn("this one is passed on as it came", warnings[0])
            # Its 304 says the same, and needs no memory itself.
            self.expect_packed(self.get("/kept/br/a"), "br")
            warnings = [line for line in self.nginx.module_log() if self.WARNING in line]
            same = self.get("/kept/br/a", headers=[("If-None-Match", ETAG)])
            self.assertEqual(same.status, 304)
            self.assertEqual(same.headers["vary"], "Accept-Encoding")
            self.assertEqual(same.headers["etag"], ETAG)
            again = [line for line in self.nginx.module_log() if self.WARNING in line]
            self.assertEqual(again, warnings)

            steps.go_on()
            raw = read_until(sock, PIECES[0], raw)
            self.expect_plain(self.get("/packed/zstd"))
            for _ in PIECES:
                steps.go_on()
            raw += read_all(sock)
        self.expect_plain(Response(raw), b"".join(PIECES))

    def expect_same_headers(self, head, get):
        self.assertEqual((head.status, head.wire), (200, b""))
        for name in ("content-encoding", "content-length", "etag", "vary"):
            self.assertEqual(head.headers.get(name), get.headers.get(name), name)

    def test_head(self):
        """It has the headers of GET, without room for a decoder and with it."""
        methods = ("HEAD", "GET")
        for coding in PACK:
            with self.subTest(coding=coding):
                path = f"/packed/{coding}"
                with connect(self.nginx.port, "/steps/br") as sock:
                    read_until(sock, HEADERS_END)
                    head, get = (self.get(path, method=method) for method in methods)
                    for _ in range(len(PIECES) + 1):
                        steps.go_on()
                    read_all(sock)
                self.expect_packed(get, coding)
                self.assertEqual(get.headers["etag"], ETAG)
                self.expect_same_headers(head, get)

                head, get = (self.get(path, method=method) for method in methods)
                self.expect_plain(get)
                self.assertEqual(get.headers["etag"], f"W/{ETAG}")
                self.expect_same_headers(head, get)

    def expect_cut_off(self, path, sent, reason):
        """The page around this part must not look whole, with or without its first bytes."""
        for place in ("/around/", "/front/around/"):
            start = len(self.nginx.module_log())
            raw = read_all(connect(self.nginx.port, place + path))
            self.assertNotIn(sent, raw)
            if raw and not raw.startswith(b"HTTP/1.1 502 "):
                with self.assertRaisesRegex(AssertionError, "cut short"):
                    _ = Response(raw).body
            (line,) = self.nginx.module_log(start)
            self.assertRegex(line, f"^cannot unpack the response: {reason}")

    def test_a_part_of_a_page(self):
        """The page has no place to say that this part is packed, so without memory for it the
        page is cut off, as with a part that is damaged. No cache takes that for the page."""
        no_room = '"autocompress_memory" has no room for a subrequest, [0-9]+ bytes are in use'
        with connect(self.nginx.port, "/steps/br") as sock:
            read_until(sock, HEADERS_END)
            for coding in PACK:
                with self.subTest(coding=coding):
                    self.expect_cut_off(f"packed/{coding}", PACKED[coding][:40], no_room)
            for _ in range(len(PIECES) + 1):
                steps.go_on()
            read_all(sock)
        for name in ("br-damaged", "zstd-damaged"):
            with self.subTest(name=name):
                self.expect_cut_off(f"broken/{name}", BROKEN[name][0], DAMAGED)
        for coding in PACK:
            for state in ("MISS", "HIT"):
                with self.subTest(coding=coding, state=state):
                    page = self.get(f"/front/around/packed/{coding}")
                    self.expect_plain(page, b"start " + PAGE + b" end")
                    self.assertEqual(page.headers["x-cache"], state)

    def test_a_part_that_nobody_gets(self):
        """`mirror` sends the request to a second place, and nginx drops the answer of that. So
        there is nothing to unpack, and no error if there is no memory for it."""
        with connect(self.nginx.port, "/steps/br") as sock:
            read_until(sock, HEADERS_END)
            for coding in PACK:
                with self.subTest(coding=coding):
                    self.expect_packed(self.get(f"/packed/{coding}"), coding)
                    start = len(self.nginx.module_log())
                    COPIES.clear()
                    client = http.client.HTTPConnection("127.0.0.1", self.nginx.port, timeout=30)
                    with contextlib.closing(client):
                        # nginx begins with the next request on a connection when the copy of
                        # the last one has its answer.
                        for _ in range(2):
                            client.request("GET", f"/mirrored/{coding}")
                            response = client.getresponse()
                            self.assertEqual((response.status, response.read()), (200, PAGE))
                    # The copy had a packed response: without one there is nothing to check.
                    self.assertIn(coding, COPIES)
                    self.assertEqual(self.nginx.module_log(start), [])
            for _ in range(len(PIECES) + 1):
                steps.go_on()
            read_all(sock)

    def test_the_memory_after_an_error(self):
        """nginx reads on for its cache after the client is lost, so the request stays. What
        it held for the body must not."""
        for name in ("br-damaged", "zstd-damaged"):
            with self.subTest(name=name):
                start = len(self.nginx.module_log())
                try:
                    with connect(self.nginx.port, f"/stuck/{name}"):
                        wait_for(
                            lambda start=start: any(
                                "cannot unpack" in line for line in self.nginx.module_log(start)
                            ),
                            "the error",
                        )
                        self.expect_plain(self.get("/packed/br"))
                        self.assertFalse(stuck.ended.acquire(blocking=False))
                finally:
                    stuck.go_on.release()
                self.assertTrue(stuck.ended.acquire(timeout=20))

    def test_the_memory_after_the_client(self):
        """The client goes in the middle of a body, and nginx reads on for its cache. The
        decoder must not stay until the upstream is done."""
        try:
            with connect(self.nginx.port, "/left/br") as sock:
                raw = read_until(sock, HEADERS_END)
                read_until(sock, LONG[:100], raw)
                # The watch runs and rearms while the client is still here. The upstream
                # sends nothing meanwhile or after the reset.
                threading.Event().wait(1.5)
                self.expect_packed(self.get("/packed/br"), "br")
                # Closes with a reset, so that nginx knows at once.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            wait_for(
                lambda: "content-encoding" not in self.get("/packed/br").headers,
                "the memory of the decoder",
            )
            self.assertFalse(left.ended.acquire(blocking=False))
        finally:
            left.go_on.release(2)
        self.assertTrue(left.ended.acquire(timeout=20))

    def in_use(self):
        """What responses count for, which the log only tells of one without room: a Brotli
        body that has not begun leaves none for a part of a page."""
        with connect(self.nginx.port, "/steps/br") as sock:
            read_until(sock, HEADERS_END)
            start = len(self.nginx.module_log())
            read_all(connect(self.nginx.port, "/around/packed/br"))
            (line,) = self.nginx.module_log(start)
            for _ in range(len(PIECES) + 1):
                steps.go_on()
            read_all(sock)
        return int(re.search("([0-9]+) bytes are in use", line)[1])

    def serves(self, client):
        """Whether nginx has not closed its end of the connection from this port. It does that
        after the request and its memory are gone."""
        ends = [f":{port:04X}" for port in (self.nginx.port, client)]
        for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
            _, local, remote, state, *_ = line.split()
            if [local[-5:], remote[-5:]] == ends:
                return state in ("01", "08")  # ESTABLISHED, CLOSE_WAIT
        return False

    def test_a_body_that_needs_more_later(self):
        """Two that were small when they began must not grow to more than the limit together.
        The second one is cut off, and the first one does not notice. As soon as that one
        needs less, for whatever reason, there is room for another."""
        nothing_else = self.in_use()
        no_room = '^cannot unpack the response: "autocompress_memory" has no room for a larger'
        for ending in ("finished", "small again", "client gone"):
            with self.subTest(ending=ending):
                start = len(self.nginx.module_log())
                # There is room for one more only after the first part of the one before it.
                clients = []
                for _ in range(3):
                    clients.append(Growing(self.nginx.port))
                    self.assertTrue(clients[-1].go_on())
                    self.assertNotIn(b"Content-Encoding", clients[-1].raw)
                one, two, three = clients
                self.assertTrue(one.go_on())
                self.assertFalse(two.go_on(), "both have grown")
                with self.assertRaisesRegex(AssertionError, "cut short"):
                    _ = two.end().body
                (line,) = self.nginx.module_log(start)
                self.assertRegex(line, no_room)

                if ending == "client gone":
                    port = one.sock.getsockname()[1]
                    one.sock.close()
                    wait_for(lambda port=port: not self.serves(port), "the end of the first one")
                else:
                    self.assertTrue(one.go_on())
                    if ending == "finished":
                        self.assertTrue(one.go_on())
                        self.expect_plain(one.end(), b"".join(GROWS))
                self.assertTrue(three.go_on())
                if ending == "small again":
                    self.assertTrue(one.go_on())
                    self.expect_plain(one.end(), b"".join(GROWS))
                for _ in GROWS[2:]:
                    self.assertTrue(three.go_on())
                self.expect_plain(three.end(), b"".join(GROWS))
                self.assertEqual(self.in_use(), nothing_else)

    def test_a_skipped_frame_first(self):
        """It has no window, so this body still counts for the largest one. Without that, the
        next response could take the room that the first real frame needs."""
        one = Growing(self.nginx.port, (b"", b"hello"), (SKIPPED_FRAME, LARGE_FRAME))
        self.assertTrue(one.go_on())
        self.expect_packed(self.get("/packed/zstd"), "zstd")
        self.assertTrue(one.go_on())
        self.expect_plain(one.end(), b"hello")

    def test_the_memory_comes_back(self):
        """16 MiB is not enough for two that have not begun."""
        for path in (
            "/packed/br",
            "/broken/br-cut-long",
            "/broken/zstd-damaged-long",
            "/packed/zstd",
        ):
            with self.subTest(path=path):
                self.assertNotIn("content-encoding", self.get(path).headers)
                self.expect_plain(self.get("/packed/br"))


class LateEnd(Case):
    """The end of the body is out while the client has not taken all of it yet. nginx calls the
    filters again, without anything new, when the client has read some, and that must not end
    the body a second time."""

    # Far less than the output buffers hold.
    LISTEN = "sndbuf=4k"
    ROUTES = {"long": long}

    def test_whole(self):
        for coding in PACK:
            with self.subTest(coding=coding):
                sock = connect(self.nginx.port, f"/long/{coding}", receive_buffer=4096)
                self.expect_plain(Response(read_all(sock)), LONG)


def plain_page(request):
    request.reply(PAGE)


class PoolMemory(Case):
    """nginx has no memory for one of the pieces that a response takes from its pools."""

    # So that the next response shows whether the one before it still counts.
    OUTER = "autocompress_memory 16m; proxy_cache_path cache keys_zone=pages:1m;"
    ROUTES = {"packed": packed, "again": packed, "kept": kept, "plain": plain_page}
    MORE = """
    location /plain { autocompress on; proxy_pass http://127.0.0.1:%(port)d; }
    location /again/ { autocompress on; proxy_pass http://127.0.0.1:%(port)d; }
    location /kept/ {
        autocompress on;
        proxy_cache pages;
        proxy_pass http://127.0.0.1:%(port)d;
    }
    """

    @classmethod
    def setUpClass(cls):
        cls.faults = PoolFaults(cls.addClassCleanup)
        with (
            mock.patch.dict(os.environ, cls.faults.environment),
            mock.patch.object(harness, "MODULE_SO", cls.faults.module),
        ):
            super().setUpClass()

    def test_one_piece_is_refused(self):
        """Each piece in turn. The client never gets a part of the body that looks whole, not
        even if the filters are called again after the error, and the next response has the
        memory for its decoder again."""
        worker = self.nginx.worker()
        for coding in PACK:
            refused = []
            for number in range(1, 500):
                self.faults.refuse(number, again=True)
                raw = read_all(connect(self.nginx.port, f"/packed/{coding}"))
                name, repeated = self.faults.refused(), self.faults.repeated()
                self.faults.refuse(0)
                if not name:
                    self.expect_plain(Response(raw))
                    break
                refused.append(name)
                with self.subTest(coding=coding, number=number, function=name):
                    if raw:
                        with self.assertRaisesRegex(AssertionError, "cut short"):
                            _ = Response(raw).body
                    # Without a context, the first piece, there is no body at all.
                    self.assertEqual(repeated, (int(number > 1), 0))
                    self.expect_plain(self.get(f"/packed/{coding}"))
            self.assertEqual(name, "", "the last request had all of its memory")
            # The context, the input, and the output buffers with their links.
            self.assertEqual(refused[:2], ["pool_cleanup_add", "chain_add_copy"])
            self.assertLessEqual({"create_temp_buf", "alloc_chain_link"}, set(refused))
        self.assertEqual(self.nginx.worker(), worker)

    def test_one_piece_is_refused_with_a_compressor(self):
        """An error of either filter ends both, whichever comes first, and neither goes on when
        it is called again. For a page that came plain there is only the compressor."""
        worker = self.nginx.worker()
        for path in (*(f"/again/{coding}" for coding in PACK), "/plain"):
            called_again = 0
            for number in range(1, 500):
                self.faults.refuse(number, again=True)
                raw = read_all(connect(self.nginx.port, path, GZIP))
                name, (repeated, accepted) = self.faults.refused(), self.faults.repeated()
                self.faults.refuse(0)
                if not name:
                    self.expect_packed(Response(raw), "gzip")
                    break
                called_again += repeated
                # nginx itself says that all is well, and does not call the compressor, as long
                # as that has not taken any input: the first error in the body is before that.
                asked = path != "/plain" or called_again != 1
                with self.subTest(path=path, number=number, function=name):
                    if raw:
                        with self.assertRaisesRegex(AssertionError, "cut short"):
                            _ = Response(raw).body
                    self.assertEqual(accepted, 0 if asked else repeated)
                    start = len(self.nginx.module_log())
                    self.expect_packed(self.get(path, "gzip"), "gzip")
                    self.assertIn("other responses take 0 bytes", self.nginx.module_log(start))
            self.assertEqual(name, "", "the last request had all of its memory")
            self.assertGreater(number, 10)
            self.assertGreater(called_again, 1)
        self.assertEqual(self.nginx.worker(), worker)

    def test_one_piece_is_refused_for_a_304(self):
        """To give a 304 the headers of its 200, the module tries out which headers nginx would
        add to that. Without the memory for it there is no answer, rather than one with which a
        cache would keep the page under the wrong headers."""
        worker = self.nginx.worker()
        condition = [("If-None-Match", ETAG)]

        def expect_304(same):
            self.assertEqual((same.status, same.wire), (304, b""))
            self.assertEqual(same.headers["etag"], f"W/{ETAG}")
            self.assertEqual(same.headers["vary"], "Accept-Encoding")

        for coding in PACK:
            path = f"/kept/{coding}/a"
            self.expect_packed(self.get(path, "gzip"), "gzip")
            for number in range(1, 100):
                self.faults.refuse(number)
                raw = read_all(connect(self.nginx.port, path, [*GZIP.items(), *condition]))
                name = self.faults.refused()
                self.faults.refuse(0)
                if not name:
                    expect_304(Response(raw))
                    break
                with self.subTest(coding=coding, number=number, function=name):
                    self.assertEqual(raw, b"")
                    expect_304(self.get(path, "gzip", headers=condition))
            self.assertEqual(name, "", "the last request had all of its memory")
            self.assertGreater(number, 1)
        self.assertEqual(self.nginx.worker(), worker)


class Panic(Case):
    """The Brotli encoder panics if malloc refuses its first block. The module asks malloc for a
    larger one before, so that this takes a malloc that has the one and then not the other."""

    ROUTES = {"plain": plain_page}
    MORE = "location /plain { autocompress on; proxy_pass http://127.0.0.1:%(port)d; }"
    # The module calls this in the place of malloc, by a name of the same length.
    REFUSING = """
    #include <stdlib.h>
    void *refuse(size_t size);
    void *refuse(size_t size)
    {
        static enum { WAITS, REFUSES, DONE } state;
        if (state == REFUSES) {
            state = DONE;
            return NULL;
        }
        if (state == WAITS && size == 16 * 1024) {
            state = REFUSES;
        }
        return malloc(size);
    }
    """

    @classmethod
    def setUpClass(cls):
        work = Path(tempfile.mkdtemp(prefix="autocompress-panic-"))
        cls.addClassCleanup(shutil.rmtree, work)
        source, library = work / "refuse.c", work / "refuse.so"
        source.write_text(cls.REFUSING)
        options = "-O1 -Wall -Wextra -Werror -shared -fPIC".split()
        compiler = shlex.split(os.environ.get("CC", "cc"))
        subprocess.run([*compiler, *options, "-o", library, source], check=True)
        original = Path(harness.MODULE_SO)
        (work / "testing").mkdir()
        for name in (original.name, f"testing/{original.name}"):
            module = (original.parent / name).read_bytes()
            (work / name).write_bytes(module.replace(b"\0malloc\0", b"\0refuse\0"))
        with (
            mock.patch.dict(os.environ, LD_PRELOAD=str(library)),
            mock.patch.object(harness, "MODULE_SO", str(work / original.name)),
        ):
            super().setUpClass()

    def test_a_panic_ends_the_request_and_not_the_worker(self):
        line = "autocompress: panic in the body filter, request ended"
        self.nginx.expect_log(line)
        worker = self.nginx.worker()
        raw = read_all(connect(self.nginx.port, "/plain", {"Accept-Encoding": "br"}))
        self.assertEqual(self.nginx.log_text().count(line), 1)
        if raw:
            with self.assertRaisesRegex(AssertionError, "cut short"):
                _ = Response(raw).body
        self.expect_packed(self.get("/plain", "br"), "br")
        self.assertEqual(self.nginx.log_text().count(line), 1)
        self.assertEqual(self.nginx.worker(), worker)


if __name__ == "__main__":
    unittest.main()
