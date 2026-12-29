"""The compressed body: round trips, flushes, slow clients, broken upstreams. For gzip, and
for the coding that CODING names."""

import ctypes
import io
import random
import re
import socket
import ssl
import subprocess
import threading
import time
import unittest
from pathlib import Path

import harness
from codings import ACCEPT, CODING, TUNED, decoder, only_gzip, unpack
from harness import (
    Flushes,
    Nginx,
    Upstream,
    connect,
    fetch,
    read_all,
    wait_for,
    web_root,
)

MIB = 1 << 20
SIZES = (0, 1, 8191, 8192, 8193, MIB, 50 * MIB)
# Hex digits shrink to about half, so every buffer on the way gets filled.
DATA = random.Random(1).randbytes(25 * MIB).hex().encode()
NOISE = random.Random(2).randbytes(20 * MIB)
# Noise grows by 5 bytes per block of the compressor, by more than MARGIN in all; the end
# shrinks a little.
BLOCKS = 11 * 16383
GROWING = NOISE[:BLOCKS] + b"a" * 20
# A short start, then far more from another file.
PAGE = b'start <!--# include virtual="/noise.html" -->'
SMALL = 1024  # the longest body that level 1 takes
# Level 1 stores nothing: it makes 9 bits of these bytes, and 8 of the others.
LONG = bytes(byte for byte in NOISE[: 4 * SMALL] if byte >= 144)
SHORT = bytes(byte for byte in NOISE[: 4 * SMALL] if byte < 144)
BODIES = {
    "data": DATA,
    "noise": NOISE,
    "growing": GROWING,
    "page": PAGE,
    "long": LONG,
    "short": SHORT,
    # sub_filter holds the end back: it could be the start of NEEDLE.
    "held": DATA[: SMALL - 4] + b"NEED",
    "held_long": DATA[: SMALL - 2] + b"NEED",
    "all_held": b"NEED",
}
PIECES = [NOISE[n : n + n % 3000 + 1] for n in range(0, 12 << 20, 3001)]
# Each ends inside NEEDLE, so sub_filter holds it back and passes on only a flush.
PARTIAL = [b"<p>N", b"E", b"E", b"D", b"LE</p>"]
# Enough for the compressor to write something, and a buffer that holds more than that. zstd
# and Brotli compress up to 128 KiB at a time.
STALL, HOLDS = (64 << 10, "64k") if CODING == "gzip" else (200 << 10, "256k")

# gzip_buffers by location: the default, the smallest, and two others.
BUFFERS = {"up": (32, 4096), "smallest": (1, 1024), "uneven": (3, 10240), "one": (1, 65536)}
FIRST = 8192  # the most for the first buffer if nginx cannot know the length
MARGIN = 64  # what the first buffer has more than a length that nginx knows, and 1/256
# nginx starts this timeout again only when a good part of the socket's send buffer, up to
# 4 MiB, is free again. So the default of 60 s cuts off a client that never stops reading but
# gets only some 10 KB/s on a busy host, also with nginx's own gzip. A response that really
# stands still fails the test after the 30 s that connect() sets.
PATIENT = "send_timeout 1h;"


def unknown_first(name):
    """The size of the first buffer if nginx cannot know the length."""
    number, size = BUFFERS[name]
    return min(size, FIRST) if number > 1 else size


def small_first(size):
    """The first buffer for a small body that is all there: level 1 can add more than MARGIN."""
    return size + max(MARGIN, size // 8 + 22)


def first_buffer(size):
    """The same for a body of any size."""
    if CODING == "gzip" and size <= SMALL:
        return small_first(size)
    return size + size // 256 + MARGIN


# Bodies that fit in a buffer of each of those sizes, and one byte more.
WHOLE = sorted({1000} | {size + more for _, size in BUFFERS.values() for more in (0, 1)})

flushes = Flushes(NOISE, 5)
go_on = threading.Semaphore(0)


def chunked(data, size):
    def answer(request):
        request.chunks(data[n : n + size] for n in range(0, len(data), size))

    return answer


def pieces(request):
    request.chunks(PIECES)


def paused(parts):
    for part in parts:
        yield part
        time.sleep(0.1)  # so that nginx reads the pieces one by one


def partial(request):
    request.chunks(paused(PARTIAL))


def known(request):
    name, size = request.argument.split("/")
    request.reply(BODIES[name][: int(size)])


def unknown(request):
    name, size = request.argument.split("/")
    chunked(BODIES[name][: int(size)], 100_000)(request)


def closed(request):
    """Neither a length nor chunks: only the closed connection ends the body."""
    name, size = request.argument.split("/")
    request.start(headers={"Connection": "close"})
    request.wfile.write(BODIES[name][: int(size)])


def late(request):
    """Holds the end back until nginx has passed on some of the data."""
    name, size = request.argument.split("/")
    start = len(nginx.module_log())
    request.start_chunked()
    request.chunk(BODIES[name][: int(size)])
    wait_for(lambda: nginx.output_buffers(start), "the first output buffer", 60)
    request.chunk(b"")


def together(request):
    """Header, data and end in one write, so that nginx reads them in one go."""
    connection, request.wfile = request.wfile, io.BytesIO()
    unknown(request)
    connection.write(request.wfile.getvalue())
    request.wfile = connection


def stalls(request):
    """Sends part of the body, then waits for the client."""
    request.start_chunked()
    request.chunk(DATA[:STALL])
    go_on.acquire(timeout=60)
    request.chunk(b"")


def broken(request):
    request.start_chunked()
    request.chunk(DATA[:5000])
    request.close_connection = True


def cut(request):
    """Announces more than it sends. zstd writes the length in its header."""
    request.start(headers={"Content-Length": "100000"})
    request.wfile.write(DATA[:5000])
    request.close_connection = True


def connect_tcp(port):
    sock = socket.create_connection(("127.0.0.1", port))
    sock.settimeout(120)
    return sock


class TlsClient:
    """A TLS client that sees the records and how the connection ends."""

    def __init__(self, sock, context):
        self.sock = sock
        self.received, self.to_send = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = context.wrap_bio(self.received, self.to_send)
        self.pending = b""  # the start of a record
        self.data_records = 0
        self.closed_cleanly = None
        self.call(self.tls.do_handshake)

    def call(self, function, *args):
        while True:
            try:
                result = function(*args)
            except ssl.SSLWantReadError:
                self.sock.sendall(self.to_send.read())
                self.receive()
            else:
                self.sock.sendall(self.to_send.read())
                return result

    def receive(self):
        data = self.sock.recv(1 << 18)
        if not data:
            self.received.write_eof()
            return
        self.received.write(data)
        self.pending += data
        # A record: the type, a version, the length of what follows.
        while len(self.pending) >= 5:
            end = 5 + int.from_bytes(self.pending[3:5], "big")
            if len(self.pending) < end:
                break
            self.data_records += self.pending[0] == 23
            self.pending = self.pending[end:]

    def send(self, data):
        self.call(self.tls.write, data)

    def read_all(self):
        parts = []
        try:
            while part := self.call(self.tls.read, 1 << 18):
                parts.append(part)
            self.closed_cleanly = True
        except ssl.SSLZeroReturnError:
            self.closed_cleanly = True
        except ssl.SSLEOFError:
            self.closed_cleanly = False
        return b"".join(parts)


def setUpModule():
    global nginx, upstream
    pages = {f"{size}.html": DATA[:size] for size in (*SIZES, *WHOLE)} | {"noise.html": NOISE}
    root = web_root(pages, unittest.addModuleCleanup)

    upstream = Upstream(
        {
            "known": known,
            "unknown": unknown,
            "late": late,
            "together": together,
            "closed": closed,
            "flushes": flushes,
            "pieces": pieces,
            "broken": broken,
            "cut": cut,
            "partial": partial,
            "stalls": stalls,
        },
        unittest.addModuleCleanup,
    )
    origin = f"http://127.0.0.1:{upstream.port}"
    proxy = f"proxy_pass {origin}/;"
    buffers = "".join(
        f"""
        location /{name}/ {{
            {f"gzip_buffers {number} {size};" if name != "up" else ""}
            {proxy}
            proxy_max_temp_file_size 0;
            location /{name}/wide/ {{ {proxy} gzip_buffers {number} 256k; }}
            location /{name}/flushed/ {{ {proxy} proxy_buffering off; }}
            location /{name}/file/ {{ alias {root}/; }}
            location /{name}/ssi/ {{ alias {root}/; ssi on; }}
            location /{name}/page {{ proxy_pass {origin}/together/page/{len(PAGE)}; ssi on; }}
        }}
        """
        for name, (number, size) in BUFFERS.items()
    )
    nginx = Nginx(
        f"""
        {buffers}
        {TUNED}
        {PATIENT}
        gzip_min_length 0;
        gzip_http_version 1.0;
        location /sendfile/ {{ alias {root}/; sendfile on; }}
        location /large/ {{ alias {root}/; output_buffers 2 1m; }}
        location /sub/ {{ {proxy} proxy_buffering off; sub_filter NEEDLE thread; }}
        """,
        root,
        unittest.addModuleCleanup,
    )


class RoundTrip(unittest.TestCase):
    def test_sizes(self):
        for path in (
            "/{}.html",
            "/sendfile/{}.html",
            "/large/{}.html",
            "/up/unknown/data/{}",
            "/smallest/file/{}.html",
            "/smallest/unknown/data/{}",
        ):
            for size in SIZES:
                with self.subTest(path=path, size=size):
                    response = fetch(nginx.port, path.format(size), ACCEPT)
                    self.assertEqual(response.headers["content-encoding"], CODING)
                    # assertEqual would print megabytes.
                    self.assertTrue(unpack(response.body) == DATA[:size])


class Buffers(unittest.TestCase):
    """The size of a buffer may change how a body is sent, never the body."""

    def fetch(self, path, plain):
        """Returns the compressed size and the buffers used for it."""
        start = len(nginx.module_log())
        packed = fetch(nginx.port, path, ACCEPT).body
        self.assertTrue(unpack(packed) == plain)
        return len(packed), nginx.output_buffers(start)

    def exchange(self, location, length_is, body, size):
        return self.fetch(f"/{location}/{length_is}/{body}/{size}", BODIES[body][:size])

    def test_first_buffer_fits_a_small_response(self):
        for name in BUFFERS:
            with self.subTest(name):
                _, buffers = self.exchange(name, "known", "data", 100)
                self.assertEqual(buffers, [100 + MARGIN])

    def test_end_that_comes_later(self):
        for name in BUFFERS:
            with self.subTest(name):
                _, buffers = self.exchange(name, "late", "data", 100)
                self.assertEqual(buffers, [unknown_first(name)])

    def test_small_body_with_its_end(self):
        """No length, but all of the body is there when its first buffer is made."""
        for name, (number, size) in BUFFERS.items():
            for plain in (1000, size):
                fitting = min(first_buffer(plain), size)
                with self.subTest(name, plain=plain):
                    # nginx makes this page itself and marks its last buffer.
                    path = f"/{name}/ssi/{plain}.html"
                    # It reads a file in pieces of 32 KiB.
                    first = fitting if plain <= 32768 else size
                    self.assertEqual(self.fetch(path, DATA[:plain])[1], [first])
                    # An upstream's end is a call of its own. With one buffer the
                    # module does not rely on having seen it all.
                    _, buffers = self.exchange(name, "together", "data", plain)
                    self.assertEqual(buffers, [fitting if number > 1 else size])

    def test_large_body_with_its_end(self):
        """One byte over a buffer, so it is like a body of which the end is not there. Not for
        zstd and Brotli, which need a smaller window for a longer body too."""
        for name, (_, size) in BUFFERS.items():
            first = unknown_first(name) if CODING == "gzip" else size
            with self.subTest(name):
                path = f"/{name}/ssi/{size + 1}.html"
                self.assertEqual(self.fetch(path, DATA[: size + 1])[1], [first])
                _, buffers = self.exchange(name, "together", "data", size + 1)
                self.assertEqual(buffers, [first])

    def test_more_after_the_end_of_the_upstream(self):
        """SSI adds a file to a page that is all there; a small buffer must not serve both."""
        for name, (number, size) in BUFFERS.items():
            with self.subTest(name):
                _, buffers = self.fetch(f"/{name}/page", b"start " + NOISE)
                self.assertEqual(buffers[0], first_buffer(len(b"start ")) if number > 1 else size)
                self.assertLessEqual(set(buffers[1:]), {size})
                self.assertLessEqual(len(buffers), number)

    @only_gzip
    def test_bodies_that_just_fit(self):
        """Plain or compressed, one byte around the size of one and of two buffers."""
        for name, (number, size) in BUFFERS.items():
            for length_is in ("known", "late"):
                first = unknown_first(name) if length_is == "late" else size
                for total in (n + d for n in (first, first + size) for d in (-1, 0, 1)):
                    with self.subTest(name, length_is=length_is, total=total):
                        self.exchange(name, length_is, "data", total)
                        # gzip's frame, and the header of each stored block.
                        body, plain = "noise", total - 18
                        plain -= 5 * -(-plain // (16383 + 5))
                        if length_is == "known" and plain <= SMALL:
                            # Level 1: 10 bits for each of two blocks, because an
                            # upstream's end is a call of its own.
                            body, plain = "short", total - 18 - 3
                        packed, buffers = self.exchange(name, length_is, body, plain)
                        self.assertEqual(packed, total)
                        self.assertEqual(buffers, [first] + [size] * (len(buffers) - 1))
                        self.assertLessEqual(len(buffers), number)
                        self.assertEqual(len(buffers) > 1, total > first and number > 1)

    @only_gzip
    def test_small_body_that_does_not_shrink(self):
        """Level 1 adds more than MARGIN to it, and the first buffer has room for that."""
        for length_is in ("known", "together"):
            spare = set()
            for size in (1, 7, 335, 336, 344, 1000, 1015, 1016, 1023, SMALL):
                with self.subTest(length_is=length_is, size=size):
                    packed, buffers = self.exchange("up", length_is, "long", size)
                    self.assertEqual(buffers, [small_first(size)])
                    spare.add(buffers[0] - packed)
            # Not a byte more than needed.
            self.assertEqual(min(spare), 0)

    @only_gzip
    def test_known_body_that_does_not_shrink(self):
        """It takes more than MARGIN, and the first buffer has room for all of it."""
        for name in ("up/wide", "one/wide"):
            for size in (BLOCKS, BLOCKS + 1):
                with self.subTest(name, size=size):
                    packed, buffers = self.exchange(name, "known", "growing", size)
                    self.assertGreater(packed, size + MARGIN)
                    self.assertEqual(buffers, [first_buffer(size)])


@only_gzip
class SmallBody(unittest.TestCase):
    """At level 1, nginx's default, a body of up to 1024 bytes runs as level 1 if its
    length is known or all of it is there when its first buffer is made."""

    def setUp(self):
        # Its own nginx: what a used compressor makes can depend on what came before.
        pages = {f"{n}.html": DATA[:n] for n in (0, 1, 1024, 1025)}
        pages |= {f"{name}.html": BODIES[name] for name in ("held", "held_long")}
        pages["before.html"] = b"before "
        root = web_root(pages | {"noise.html": NOISE[:MIB]}, self.addCleanup)
        origin = f"http://127.0.0.1:{upstream.port}"
        self.nginx = Nginx(
            f"""
            {TUNED}
            gzip_min_length 0;
            location /file/ {{ alias {root}/; }}
            location /ssi/ {{ alias {root}/; ssi on; }}
            location /level2/ {{ alias {root}/; gzip_comp_level 2; }}
            location /known/ {{ proxy_pass {origin}/known/data/; }}
            location /together/ {{ proxy_pass {origin}/together/data/; }}
            location /closed/ {{ proxy_pass {origin}/closed/data/; }}
            location /level3/ {{ proxy_pass {origin}/together/data/; gzip_comp_level 3; }}
            location /sub/ {{ proxy_pass {origin}/together/; sub_filter NEEDLE thread; }}
            location /sub/file/ {{ alias {root}/; sub_filter NEEDLE thread; }}
            location = /page {{ proxy_pass {origin}/together/page/{len(PAGE)}; ssi on; }}
            location = /page2 {{
                proxy_pass {origin}/together/page/{len(PAGE)};
                ssi on;
                gzip_comp_level 2;
            }}
            # The short page goes out first, while the proxied one waits.
            location /before/ {{
                proxy_pass {origin}/together/data/;
                add_before_body /before.html;
            }}
            # Stored, so all of the body goes through a temporary file.
            location /stored/ {{
                proxy_pass {origin}/together/data/;
                proxy_store {root}$uri;
                output_buffers 1 1k;
            }}
            # nginx may not send right after the header. Its buffers get full, so it puts
            # the start of the body in a temporary file and keeps the rest in memory.
            location /spilled/ {{
                proxy_pass {origin}/together/data/;
                proxy_buffer_size 1k;
                proxy_buffers 3 1k;
                proxy_busy_buffers_size 1k;
                proxy_temp_file_write_size 1k;
                postpone_output 0;
                limit_rate 2000;
            }}
            """,
            root,
            self.addCleanup,
        )

    def fetch(self, path, plain, server=None):
        """Returns the compressed body and the levels it was compressed at."""
        server = server or self.nginx
        start = len(server.module_log())
        packed = fetch(server.port, path, ACCEPT).body
        self.assertEqual(unpack(packed), plain)
        log = "\n".join(server.module_log(start))
        return packed, [int(level) for level in re.findall(r"compressor \w+, level (\d)", log)]

    def test_level_depends_on_the_length(self):
        for size, level in ((0, 1), (1, 1), (SMALL, 1), (SMALL + 1, 2)):
            with self.subTest(size=size):
                plain = DATA[:size]
                level2, levels = self.fetch(f"/level2/{size}.html", plain)
                self.assertEqual(levels, [2])
                files = (f"/file/{size}.html", f"/ssi/{size}.html")
                for path in (*files, f"/known/{size}", f"/together/{size}"):
                    with self.subTest(path):
                        packed, levels = self.fetch(path, plain)
                        self.assertEqual(levels, [level])
                        self.assertEqual(packed == level2, level == 2)

    def test_end_marked_by_closing_the_connection(self):
        """The end of the upstream shows that this is all of the body. Run with the release
        module and with the one for the tests, which a configuration with its directive
        loads."""
        origin = f"http://127.0.0.1:{upstream.port}"
        for_tests = Nginx(
            f"""
            {TUNED}
            gzip_min_length 0;
            location /closed/ {{ proxy_pass {origin}/closed/data/; }}
            location /fixed/ {{ autocompress_test step=0; }}
            """,
            "/",
            self.addCleanup,
        )
        for name, server in (("release", self.nginx), ("test-directive", for_tests)):
            for size, level in ((SMALL, 1), (SMALL + 1, 2)):
                with self.subTest(name, size=size):
                    start = len(server.module_log())
                    _, levels = self.fetch(f"/closed/{size}", DATA[:size], server)
                    self.assertEqual(levels, [level])
                    # The buffer fits the body.
                    self.assertEqual(server.output_buffers(start), [first_buffer(size)])

    def test_configured_level_stays(self):
        self.assertEqual(self.fetch("/level3/1000", DATA[:1000])[1], [3])

    def test_end_that_comes_later(self):
        """Nothing tells that this is all of the body."""
        self.assertEqual(self.fetch("/up/late/data/1000", DATA[:1000], nginx)[1], [2])

    def test_filter_that_holds_the_end_back(self):
        """Only a last buffer shows that no more follows, not the end of the upstream."""
        for name, level in (("held", 1), ("held_long", 2)):
            plain = BODIES[name]
            with self.subTest(name):
                self.assertEqual(self.fetch(f"/sub/file/{name}.html", plain)[1], [level])
                start = len(self.nginx.module_log())
                _, levels = self.fetch(f"/sub/{name}/{len(plain)}", plain)
                self.assertEqual(levels, [2])
                # The upstream had ended: the buffer fits what was there.
                held = len(plain) - len(b"NEED")
                self.assertEqual(self.nginx.output_buffers(start), [held + held // 256 + MARGIN])

    def test_body_that_nginx_passes_on_in_parts(self):
        """The upstream has ended, but the first part is not all of the body."""
        for path, size, level in (
            ("/stored", SMALL, 1),
            ("/stored", SMALL + 1, 2),
            ("/stored", 4 * SMALL, 2),
            ("/spilled", SMALL, 1),
            ("/spilled", 4500, 2),
        ):
            with self.subTest(path, size=size):
                start = len(self.nginx.module_log())
                _, levels = self.fetch(f"{path}/{size}", DATA[:size])
                self.assertEqual(levels, [level])
                first = small_first(size) if level == 1 else unknown_first("up")
                self.assertEqual(self.nginx.output_buffers(start)[0], first)

    def test_page_behind_a_page_added_before_it(self):
        """The upstream has ended, but the page waits behind the added one."""
        size = 4 * SMALL
        start = len(self.nginx.module_log())
        _, levels = self.fetch(f"/before/{size}", b"before " + DATA[:size])
        self.assertEqual(levels, [2])
        self.assertEqual(self.nginx.output_buffers(start)[0], unknown_first("up"))

    def test_large_file_in_a_small_page(self):
        """SSI adds it after the end of the upstream, so the page is not small."""
        plain = b"start " + NOISE[:MIB]
        level2, levels = self.fetch("/page2", plain)
        self.assertEqual(levels, [2])
        start = len(self.nginx.module_log())
        packed, levels = self.fetch("/page", plain)
        self.assertEqual(levels, [2])
        self.assertTrue(packed == level2)
        # The upstream had ended: the buffer fits what was there.
        self.assertEqual(self.nginx.output_buffers(start)[0], len(b"start ") + MARGIN)

    def test_flush_before_the_body(self):
        """sub_filter passes on only a flush, then all of the body with its end."""
        path = f"/sub/together/all_held/{len(BODIES['all_held'])}"
        self.assertEqual(self.fetch(path, BODIES["all_held"], nginx)[1], [2])


class Flush(unittest.TestCase):
    def test_flushed_data_arrives_before_the_response_ends(self):
        for name in ("up", "smallest"):
            with self.subTest(name):
                self.check_flushes(nginx.port, f"/{name}/flushed/flushes")

    def test_flushed_data_that_the_socket_cannot_take_at_once(self):
        """What is left goes out when nginx calls the filters again, without data."""
        small_socket = Nginx(
            f"""
            {TUNED}
            gzip_http_version 1.0;
            proxy_buffering off;
            proxy_buffer_size 64k;  # a whole piece, so that no other data follows
            proxy_buffers 4 64k;
            location / {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}
            """,
            "/",
            self.addCleanup,
            listen="sndbuf=4k",
        )
        self.check_flushes(small_socket.port, "/flushes", receive_buffer=4096)

    def check_flushes(self, port, path, **options):
        # HTTP/1.0: the body is the bare stream.
        with connect(port, path, ACCEPT, version="1.0", **options) as sock:
            head = b""
            while b"\r\n\r\n" not in head:
                part = sock.recv(1)
                self.assertTrue(part, "the header ended before its blank line")
                head += part
            stream = decoder()
            for number, piece in enumerate(flushes.pieces):
                plain = b""
                while len(plain) < len(piece):
                    part = sock.recv(65536)
                    self.assertTrue(part, f"piece {number} did not arrive")
                    plain += stream.decompress(part)
                self.assertEqual(plain, piece)
                self.assertFalse(stream.eof)
                flushes.decoded.release()
            self.assertEqual(stream.decompress(read_all(sock)), b"")
            self.assertTrue(stream.eof)

    def test_flushes_without_data(self):
        start = len(nginx.log_text())
        response = fetch(nginx.port, "/sub/partial", ACCEPT)
        self.assertNotIn("[alert]", nginx.log_text()[start:])
        self.assertEqual(unpack(response.body), b"<p>thread</p>")

    def test_broken_upstream_does_not_end_the_body(self):
        for path in ("/up/broken", "/up/flushed/broken", "/up/cut", "/up/flushed/cut"):
            with self.subTest(path):
                response = fetch(nginx.port, path, ACCEPT)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["content-encoding"], CODING)
                self.assertTrue(response.wire)
                self.assertNotIn(b"\r\n0\r\n\r\n", response.raw)
                raw = read_all(connect(nginx.port, path, ACCEPT, version="1.0"))
                head, _, body = raw.partition(b"\r\n\r\n")
                self.assertTrue(head.startswith(b"HTTP/1.1 200 "), head)
                self.assertIn(b"\r\nContent-Encoding: %b\r\n" % CODING.encode(), head + b"\r\n")
                self.assertTrue(body)
                stream = decoder()
                stream.decompress(body)
                self.assertFalse(stream.eof)


class NoBuffer(unittest.TestCase):
    """gzip_no_buffer passes on what there is once the input is used up."""

    def setUp(self):
        origin = f"http://127.0.0.1:{upstream.port}"
        page = DATA[:STALL] + b'<!--# include virtual="/off/" -->'
        root = web_root({"page.html": page}, self.addCleanup)
        self.nginx = Nginx(
            f"""
            {TUNED}
            gzip_http_version 1.0;
            gzip_buffers 1 {HOLDS};
            location /many/ {{
                alias {root}/;
                ssi on;
                output_buffers 1 128k;
                gzip_no_buffer on;
                gzip_buffers 64 1k;
            }}
            location /on/ {{ proxy_pass {origin}/stalls/; gzip_no_buffer on; }}
            location /off/ {{ proxy_pass {origin}/stalls/; }}
            location /small/ {{
                proxy_pass {origin}/unknown/;
                gzip_no_buffer on;
                gzip_buffers 1 1k;
                {PATIENT}
            }}
            """,
            "/",
            self.addCleanup,
        )

    def early(self, path, wait):
        """What a client can unpack while the upstream waits, then checks the rest."""
        # HTTP/1.0: the body is the bare stream.
        with connect(self.nginx.port, path, ACCEPT, version="1.0") as sock:
            sock.settimeout(wait)
            received, plain = b"", b""
            stream = decoder()
            try:
                while not plain:
                    part = sock.recv(65536)
                    self.assertTrue(part, "the response ended early")
                    received += part
                    body = received.partition(b"\r\n\r\n")[2]
                    stream = decoder()
                    plain = stream.decompress(body)
            except TimeoutError:
                pass
            finally:
                go_on.release()
            self.assertFalse(stream.eof)
            sock.settimeout(30)
            whole = (received + read_all(sock)).partition(b"\r\n\r\n")[2]
        self.assertTrue(unpack(whole) == DATA[:STALL])
        return plain

    def test_output_arrives_while_the_upstream_waits(self):
        plain = self.early("/on/", 10)
        self.assertTrue(plain)
        self.assertTrue(DATA.startswith(plain))

    @only_gzip
    def test_output_larger_than_a_buffer_does_not_wait(self):
        """Fails if the filter does not call the compressor again after a full buffer.
        That has all of the input by then, so nothing else would make it go on."""
        with connect(self.nginx.port, "/many/page.html", ACCEPT, version="1.0") as sock:
            received = b""
            try:
                # 67 KiB of output can come before the end, 50 without those calls.
                while len(received) < 60 << 10:
                    part = sock.recv(65536)
                    self.assertTrue(part, "the response ended early")
                    received += part
            finally:
                go_on.release()
            received += read_all(sock)
        self.assertTrue(unpack(received.partition(b"\r\n\r\n")[2]) == DATA[:STALL] * 2)

    def test_without_it_output_waits_for_a_full_buffer(self):
        self.assertEqual(self.early("/off/", 1), b"")

    def test_one_small_buffer_and_a_slow_client(self):
        size = 4 * MIB
        sock = connect(self.nginx.port, f"/small/noise/{size}", ACCEPT, receive_buffer=4096)
        self.addCleanup(sock.close)
        time.sleep(0.3)
        body = harness.Response(read_all(sock)).body
        self.assertTrue(unpack(body) == NOISE[:size])
        self.assertNotIn("[alert]", self.nginx.log_text())

    def static_servers(self, page, settings, no_buffer="on", **options):
        """A server for this page, by default with gzip_no_buffer, once with the released module
        and once with the one for the tests, which a configuration with its directive loads."""
        root = web_root({"page.html": page}, self.addCleanup)
        for name, more in (
            ("release", ""),
            ("test-directive", "location /fixed/ { autocompress_test step=0; }"),
        ):
            server = Nginx(
                f"gzip on; gzip_no_buffer {no_buffer}; {settings} {more}",
                root,
                self.addCleanup,
                **options,
            )
            yield name, server

    @only_gzip
    def test_a_buffer_filled_to_the_end_goes_out_once(self):
        """Noise fills one small buffer after another, with input left and also at the end of
        the input. Such a buffer is queued already and must not be queued again."""
        # More than zlib takes into its window at once.
        page = NOISE[: 256 << 10]
        for name, nginx in self.static_servers(page, "gzip_buffers 4 1k; output_buffers 1 128k;"):
            with self.subTest(name):
                response = fetch(nginx.port, "/page.html", ACCEPT)
                self.assertEqual(response.headers["content-encoding"], "gzip")
                self.assertTrue(unpack(response.body) == page)
                self.assertEqual(set(nginx.output_buffers()), {1024})

    @only_gzip
    def test_the_end_waits_for_a_buffer_after_the_time_slice(self):
        """Each piece of a file is compressed in one step and fills one output buffer, and there
        is one buffer fewer than pieces. All of that happens before nginx's event loop goes on,
        and takes longer than the time slice. No buffer is free for the end of the file then: a
        long header fills the sockets to a client that reads nothing yet. The end is work that
        is left, so the response pauses."""
        piece, pieces = 64 << 10, 32
        page = NOISE[: pieces * piece]
        pad = "".join(f'add_header X-Pad-{n} "{"x" * 4000}";' for n in range(16))
        settings = (
            f"gzip_comp_level 9; output_buffers 1 {piece}; gzip_buffers {pieces - 1} 128k; {pad}"
        )
        for name, nginx in self.static_servers(page, settings, listen="sndbuf=4k"):
            with self.subTest(name):
                with connect(nginx.port, "/page.html", ACCEPT, receive_buffer=4096) as sock:
                    wait_for(
                        lambda log=nginx.module_log: any(
                            line.startswith("pause after") for line in log()
                        ),
                        "the pause",
                    )
                    self.assertEqual(nginx.output_buffers(), [128 << 10] * (pieces - 1))
                    response = harness.Response(read_all(sock))
                self.assertEqual(response.headers["content-encoding"], "gzip")
                self.assertTrue(unpack(response.body) == page)

    @only_gzip
    def test_no_pause_after_the_time_slice_without_work_left(self):
        """The pieces of a file are compressed before nginx's event loop goes on, one step
        each, which together takes longer than the time slice. A step takes all of its piece,
        so the response must not pause between two pieces. One output buffer holds all of the
        output, so nothing is sent before the end."""
        page = NOISE[: 8 * (64 << 10)]
        settings = "gzip_comp_level 9; output_buffers 1 64k; gzip_buffers 2 1m;"
        for name, nginx in self.static_servers(page, settings, no_buffer="off"):
            with self.subTest(name):
                response = fetch(nginx.port, "/page.html", ACCEPT)
                self.assertEqual(response.headers["content-encoding"], "gzip")
                self.assertTrue(unpack(response.body) == page)
                self.assertEqual(len(nginx.output_buffers()), 1)
                self.assertEqual([line for line in nginx.module_log() if "pause after" in line], [])


class SlowClient(unittest.TestCase):
    def cpu_wanted(self):
        """Nanoseconds the worker has run or waited to run."""
        stat = Path(f"/proc/{nginx.worker()}/schedstat").read_text().split()
        return int(stat[0]) + int(stat[1])

    def worker_rests(self):
        """Whether the worker wants next to no CPU for 0.3 s and sleeps at the end.

        A worker that is runnable but gets no CPU adds no wait time, so it must sleep too.
        """
        wanted = self.cpu_wanted()
        time.sleep(0.3)
        delta = self.cpu_wanted() - wanted
        stat = Path(f"/proc/{nginx.worker()}/stat").read_text()
        state = stat.rsplit(")", 1)[1].split()[0]
        return delta < 50_000_000 and state == "S"

    def test_stalled_client_holds_few_buffers(self):
        noise = f"unknown/noise/{len(NOISE)}"
        for path, (number, size) in {
            "/noise.html": BUFFERS["up"],
            "/large/noise.html": BUFFERS["up"],
            f"/up/{noise}": BUFFERS["up"],
            "/uneven/file/noise.html": BUFFERS["uneven"],
            f"/smallest/{noise}": BUFFERS["smallest"],
        }.items():
            with self.subTest(path):
                start = len(nginx.module_log())
                sock = connect(nginx.port, path, ACCEPT, receive_buffer=4096)
                self.addCleanup(sock.close)
                wait_for(lambda first=start: nginx.output_buffers(first), "output")
                # A slow worker may still be filling the sockets; a spinning one never rests,
                # also on a busy host, where it mostly waits for the CPU.
                wait_for(self.worker_rests, "an idle worker: the worker is spinning", 60)
                body = harness.Response(read_all(sock)).body
                self.assertTrue(unpack(body) == NOISE)
                buffers = nginx.output_buffers(start)
                self.assertLessEqual(len(buffers), number)
                # nginx itself may stop passing on an upstream's data before that.
                if "unknown" not in path:
                    self.assertEqual(len(buffers), number)
                self.assertLessEqual(sum(buffers), number * size)

    def test_small_flushes_to_a_slow_client(self):
        for name in BUFFERS:
            with self.subTest(name):
                start = len(nginx.module_log())
                sock = connect(nginx.port, f"/{name}/flushed/pieces", ACCEPT, receive_buffer=4096)
                self.addCleanup(sock.close)
                time.sleep(0.3)
                self.assertNotIn("compressor returned", "\n".join(nginx.module_log(start)))
                body = harness.Response(read_all(sock)).body
                self.assertTrue(unpack(body) == b"".join(PIECES))


class PoolMemory(unittest.TestCase):
    """A long response takes no more of the request pool than a short one."""

    READ = 256
    SHORT, LONG = MIB, 48 * MIB
    # Half of what one lost chain link for every read would add.
    MAX_GROWTH = LONG // READ * 16 // 2

    def setUp(self):
        # No huge pages for nginx, which inherits this: khugepaged or a page fault
        # can add 2 MiB to the worker at any time, and under Valgrind, with its large
        # memory areas, that happens between the two readings.
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
        pr_set_thp_disable = 41
        pr_get_thp_disable = 42
        # Turn huge pages off only when they are on now, and restore them only then.
        if prctl(pr_get_thp_disable, 0, 0, 0, 0) == 0:
            if prctl(pr_set_thp_disable, 1, 0, 0, 0):
                raise OSError(ctypes.get_errno(), "PR_SET_THP_DISABLE failed")
            self.addCleanup(prctl, pr_set_thp_disable, 0, 0, 0, 0)

    def peak(self, server):
        status = Path(f"/proc/{server.worker()}/status").read_text(encoding="ascii")
        return int(re.search(r"VmHWM:\s+(\d+) kB", status)[1]) << 10

    def test_long_response(self):
        pages = {"short.html": bytes(self.SHORT), "long.html": bytes(self.LONG)}
        root = web_root(pages, self.addCleanup)
        server = Nginx(f"{TUNED} output_buffers 1 {self.READ};", root, self.addCleanup)
        peaks = []
        for name, plain in pages.items():
            sock = connect(server.port, f"/{name}", ACCEPT)
            sock.settimeout(300)
            self.assertTrue(unpack(harness.Response(read_all(sock)).body) == plain)
            peaks.append(self.peak(server))
        self.assertLess(peaks[1] - peaks[0], self.MAX_GROWTH)


def nginx_has_ssl():
    version = subprocess.run([harness.NGINX_BIN, "-V"], capture_output=True, check=True)
    return b"--with-http_ssl_module" in version.stderr


@unittest.skipUnless(nginx_has_ssl(), "nginx is built without TLS")
class Tls(unittest.TestCase):
    """nginx's TLS code looks at the flush flag and at what is still buffered."""

    BULK = DATA[: 4 * MIB]

    def setUp(self):
        self.go_on = threading.Event()
        self.origin = Upstream(
            {"small": chunked(b"small", 5), "invalid": self.invalid}, self.addCleanup
        )
        page = b'<!--# include virtual="/small" -->' + self.BULK
        root = web_root({"page.html": page}, self.addCleanup)
        key, certificate = root / "key.pem", root / "certificate.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"]
            + ["-nodes", "-subj", "/CN=test", "-keyout", key, "-out", certificate],
            capture_output=True,
            check=True,
        )
        proxy = f"proxy_pass http://127.0.0.1:{self.origin.port};"
        self.nginx = Nginx(
            f"""
            ssl_certificate {certificate};
            ssl_certificate_key {key};
            {TUNED}
            gzip_min_length 0;
            gzip_http_version 1.0;
            location = /page.html {{ ssi on; gzip_buffers 1 1k; }}
            location = /small {{ {proxy} proxy_buffering off; }}
            location = /invalid {{ {proxy} }}
            """,
            root,
            self.addCleanup,
            listen="ssl",
        )

    def invalid(self, request):
        """Breaks off with an error once the compressor holds the first piece."""
        request.start_chunked()
        request.chunk(b"first")
        if self.go_on.wait(120):
            request.wfile.write(b"no chunk size\r\n")
        request.close_connection = True

    def request(self, path):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        sock = connect_tcp(self.nginx.port)
        self.addCleanup(sock.close)
        tls = TlsClient(sock, context)
        tls.send(f"GET {path} HTTP/1.0\r\nAccept-Encoding: {CODING}\r\n\r\n".encode())
        return tls

    def test_flush_ends_with_its_buffer(self):
        """Only the first output buffer is flushed; it is used for all the others too."""
        tls = self.request("/page.html")
        response = harness.Response(tls.read_all())
        self.assertTrue(unpack(response.body) == b"small" + self.BULK)
        # A flush ends a TLS record; without one nginx fills them, 16 KB each.
        self.assertLess(tls.data_records, 2 * len(response.raw) / 16384)

    def test_cut_off_response_has_no_clean_end(self):
        """With data still in the compressor, nginx leaves out TLS's closing message."""
        tls = self.request("/invalid")
        wait_for(lambda: "compressor created" in self.nginx.log_text(), "the first piece", 60)
        self.go_on.set()
        tls.read_all()
        self.assertIn("upstream sent invalid chunked response", self.nginx.log_text())
        self.assertFalse(tls.closed_cleanly)


if __name__ == "__main__":
    unittest.main()
