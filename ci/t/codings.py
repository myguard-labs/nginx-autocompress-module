"""Decoders for every coding, and which one a run of the tests is about.

With CODING=deflate, zstd or br the tests run with "autocompress on" and only that coding,
see CODED_TESTS in ci/run.sh for which of them run so. Without it they are about "gzip on".

zstd and Brotli are unpacked by the shared libraries of the system, through ctypes: Python
has zstd since 3.14 only, and Brotli not at all.
"""

import ctypes
import ctypes.util
import os
import unittest
import zlib
from functools import cache

from harness import MAX_RESPONSE

CODING = os.environ.get("CODING", "gzip")
# The header of a client that takes this coding and nothing else.
ACCEPT = {"Accept-Encoding": CODING}
# The directives that turn it on, and off again in a location.
if CODING == "gzip":
    ON, OFF = "gzip on;", "gzip off;"
else:
    ON, OFF = f"autocompress on; autocompress_codings {CODING};", "autocompress off;"
# nginx's own gzip with the same rules, to compare with, and the shortest body that it takes.
# "autocompress on" has rules of its own where nginx's defaults are of little use.
if CODING == "gzip":
    STOCK, SHORTEST = "gzip on;", 20
else:
    SHORTEST = 256
    STOCK = f"gzip on; gzip_min_length {SHORTEST}; gzip_proxied any; gzip_types text/plain;"
    # nginx's pages for errors are shorter than that.
    LONG_ERRORS = "error_page 403 404 /page.html;"
    ON, STOCK = f"{ON} {LONG_ERRORS}", f"{STOCK} {LONG_ERRORS}"
# For the tests about buffers and compressors: "autocompress on" ignores gzip_buffers and
# gzip_no_buffer, and the load of this machine must not change the level.
LEVEL = {"deflate": 4, "zstd": 3, "br": 4}.get(CODING)
TUNED = f"{ON} autocompress_test level={LEVEL} gzip_buffers;" if LEVEL else ON

only_gzip = unittest.skipUnless(CODING == "gzip", "about the levels and the format of gzip")


@cache
def library(name):
    path = ctypes.util.find_library(name)
    if not path:
        raise RuntimeError(f"the tests need the shared library {name}")
    return ctypes.CDLL(path)


def function(name, function_name, result, *arguments):
    found = getattr(library(name), function_name)
    found.restype, found.argtypes = result, arguments
    return found


class Buffer(ctypes.Structure):
    """ZSTD_inBuffer, and ZSTD_outBuffer, which has the same layout."""

    _fields_ = (("data", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t))


class Decoder:
    """With the names of zlib.decompressobj()."""

    ROOM = 1 << 17

    def __init__(self):
        self.eof = False
        self.unused_data = b""
        self.room = ctypes.create_string_buffer(self.ROOM)

    def decompress(self, data, most=MAX_RESPONSE):
        """All that can be unpacked so far."""
        parts, size = [], 0
        while not self.eof:
            used, part, more = self.step(data)
            data = data[used:]
            parts.append(part)
            size += len(part)
            if size > most:
                raise AssertionError(f"the body is larger than {most} bytes")
            if not more and not data:
                break
        self.unused_data += data
        return b"".join(parts)


class Zstd(Decoder):
    WINDOW_LOG_MAX = 100

    def __init__(self):
        super().__init__()
        self.context = ctypes.c_void_p(function("zstd", "ZSTD_createDCtx", ctypes.c_void_p)())
        # A client refuses a window of more than 8 MiB, RFC 9659.
        self.call("ZSTD_DCtx_setParameter", ctypes.c_int(self.WINDOW_LOG_MAX), ctypes.c_int(23))

    def __del__(self):
        function("zstd", "ZSTD_freeDCtx", ctypes.c_size_t, ctypes.c_void_p)(self.context)

    def call(self, name, *arguments):
        types = [type(argument) for argument in arguments]
        result = function("zstd", name, ctypes.c_size_t, ctypes.c_void_p, *types)(
            self.context, *arguments
        )
        if function("zstd", "ZSTD_isError", ctypes.c_uint, ctypes.c_size_t)(result):
            text = function("zstd", "ZSTD_getErrorName", ctypes.c_char_p, ctypes.c_size_t)(result)
            raise ValueError(f"zstd: {text.decode()}")
        return result

    def step(self, data):
        source = ctypes.create_string_buffer(data, len(data))
        input_ = Buffer(ctypes.addressof(source), len(data), 0)
        output = Buffer(ctypes.addressof(self.room), self.ROOM, 0)
        left = self.call("ZSTD_decompressStream", ctypes.pointer(output), ctypes.pointer(input_))
        # 0 before any input too: a frame takes at least two bytes.
        self.eof = left == 0 and bool(input_.pos)
        return input_.pos, self.room.raw[: output.pos], output.pos == self.ROOM


class Brotli(Decoder):
    ERROR, SUCCESS, NEEDS_INPUT, NEEDS_OUTPUT = range(4)

    def __init__(self):
        super().__init__()
        create = function("brotlidec", "BrotliDecoderCreateInstance", *[ctypes.c_void_p] * 4)
        self.state = ctypes.c_void_p(create(None, None, None))

    def __del__(self):
        function("brotlidec", "BrotliDecoderDestroyInstance", None, ctypes.c_void_p)(self.state)

    def step(self, data):
        source = ctypes.create_string_buffer(data, len(data))
        size, room = ctypes.c_size_t(len(data)), ctypes.c_size_t(self.ROOM)
        start = ctypes.c_void_p(ctypes.addressof(source))
        out = ctypes.c_void_p(ctypes.addressof(self.room))
        decode = function(
            "brotlidec", "BrotliDecoderDecompressStream", ctypes.c_int, *[ctypes.c_void_p] * 6
        )
        result = decode(self.state, *map(ctypes.byref, (size, start, room, out)), None)
        if result == self.ERROR:
            raise ValueError("brotli: damaged data")
        self.eof = result == self.SUCCESS
        used = len(data) - size.value
        return used, self.room.raw[: self.ROOM - room.value], result == self.NEEDS_OUTPUT


DECODERS = {
    "gzip": lambda: zlib.decompressobj(31),
    # The format of RFC 1950, not the bare data.
    "deflate": lambda: zlib.decompressobj(15),
    "zstd": Zstd,
    "br": Brotli,
}


def decoder(coding=CODING):
    return DECODERS[coding]()


def unpack(data, coding=CODING):
    """Unpacks exactly one complete body. A None is a body without a coding."""
    if coding is None:
        return bytes(data)
    stream = decoder(coding)
    plain = stream.decompress(data, MAX_RESPONSE)
    if not stream.eof or stream.unused_data:
        raise AssertionError(f"not exactly one complete {coding} body")
    return plain
