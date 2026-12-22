"""The compressed body: round trips, flushes, slow clients, broken upstreams."""

import random
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path

import harness
from harness import Nginx, Upstream, connect, fetch, gunzip, read_all, wait_for

GZIP = {"Accept-Encoding": "gzip"}
MIB = 1 << 20
SIZES = (0, 1, 8191, 8192, 8193, MIB, 50 * MIB)
# Hex digits shrink to about half, so every buffer on the way gets filled.
DATA = random.Random(1).randbytes(25 * MIB).hex().encode()
NOISE = random.Random(2).randbytes(20 * MIB)
FLUSHES = [NOISE[:size] for size in (1, 5000, 8192, 1, 60000, 100)]
# Noise grows by 5 bytes per block of the compressor; the end shrinks a little.
BLOCKS = 11 * 16383
GROWING = NOISE[:BLOCKS] + b"a" * 20
BODIES = {"data": DATA, "noise": NOISE, "growing": GROWING}
PIECES = [NOISE[n : n + n % 3000 + 1] for n in range(0, 12 << 20, 3001)]
# Each ends inside NEEDLE, so sub_filter holds it back and passes on only a flush.
PARTIAL = [b"<p>N", b"E", b"E", b"D", b"LE</p>"]

# gzip_buffers by location: the default, the smallest, and two others.
BUFFERS = {"up": (32, 4096), "smallest": (1, 1024), "uneven": (3, 10240), "one": (1, 65536)}
FIRST = 8192  # the first buffer for an unknown length
MARGIN = 64  # what the first buffer has more than a known length

decoded = threading.Semaphore(0)


def chunked(data, size):
    def answer(request):
        request.start_chunked()
        for position in range(0, len(data), size):
            request.chunk(data[position : position + size])
        request.chunk(b"")

    return answer


def flushes(request):
    """Sends a piece only after the client has decoded the one before."""
    request.start_chunked()
    for piece in FLUSHES:
        request.chunk(piece)
        if not decoded.acquire(timeout=5):
            request.close_connection = True
            return
    request.chunk(b"")


def pieces(request):
    request.start_chunked()
    for piece in PIECES:
        request.chunk(piece)
    request.chunk(b"")


def partial(request):
    request.start_chunked()
    for piece in PARTIAL:
        request.chunk(piece)
        time.sleep(0.1)  # so that nginx reads the pieces one by one
    request.chunk(b"")


def known(request):
    name, size = request.argument.split("/")
    request.start(headers={"Content-Length": size})
    request.wfile.write(BODIES[name][: int(size)])


def unknown(request):
    name, size = request.argument.split("/")
    chunked(BODIES[name][: int(size)], 100_000)(request)


def broken(request):
    request.start_chunked()
    request.chunk(DATA[:5000])
    request.close_connection = True


def setUpModule():
    global nginx, upstream
    root = Path(tempfile.mkdtemp(prefix="zlibng-root-"))
    unittest.addModuleCleanup(harness.shutil.rmtree, root)
    for size in SIZES:
        (root / f"{size}.html").write_bytes(DATA[:size])
    (root / "noise.html").write_bytes(NOISE)

    upstream = Upstream(
        {
            "known": known,
            "unknown": unknown,
            "flushes": flushes,
            "pieces": pieces,
            "broken": broken,
            "partial": partial,
        }
    )
    unittest.addModuleCleanup(upstream.stop)
    proxy = f"proxy_pass http://127.0.0.1:{upstream.port}/;"
    buffers = "".join(
        f"""
        location /{name}/ {{
            {f"gzip_buffers {number} {size};" if name != "up" else ""}
            {proxy}
            proxy_max_temp_file_size 0;
            location /{name}/wide/ {{ {proxy} gzip_buffers {number} 256k; }}
            location /{name}/flushed/ {{ {proxy} proxy_buffering off; }}
            location /{name}/file/ {{ alias {root}/; }}
        }}
        """
        for name, (number, size) in BUFFERS.items()
    )
    nginx = Nginx(
        f"""
        {buffers}
        gzip on;
        gzip_min_length 0;
        gzip_http_version 1.0;
        location /sendfile/ {{ alias {root}/; sendfile on; }}
        location /large/ {{ alias {root}/; output_buffers 2 1m; }}
        location /sub/ {{ {proxy} proxy_buffering off; sub_filter NEEDLE thread; }}
        """,
        root,
    )
    unittest.addModuleCleanup(nginx.stop)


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
                    response = fetch(nginx.port, path.format(size), GZIP)
                    self.assertEqual(response.headers["content-encoding"], "gzip")
                    # assertEqual would print megabytes.
                    self.assertTrue(gunzip(response.body) == DATA[:size])


class Buffers(unittest.TestCase):
    """The size of a buffer may change how a body is sent, never the body."""

    def exchange(self, location, length_is, body, size):
        """Returns the compressed size and the buffers used for it."""
        start = len(nginx.module_log())
        path = f"/{location}/{length_is}/{body}/{size}"
        packed = fetch(nginx.port, path, GZIP).body
        self.assertTrue(gunzip(packed) == BODIES[body][:size])
        return len(packed), nginx.output_buffers(start)

    def test_first_buffer_fits_a_small_response(self):
        for name, (number, size) in BUFFERS.items():
            with self.subTest(name):
                _, buffers = self.exchange(name, "known", "data", 100)
                self.assertEqual(buffers, [100 + MARGIN])
                _, buffers = self.exchange(name, "unknown", "data", 100)
                self.assertEqual(buffers, [min(size, FIRST) if number > 1 else size])

    def test_bodies_that_just_fit(self):
        """Plain or compressed, one byte around the size of one and of two buffers."""
        for name, (number, size) in BUFFERS.items():
            for length_is in ("known", "unknown"):
                first = min(size, FIRST) if length_is == "unknown" and number > 1 else size
                for total in (n + d for n in (first, first + size) for d in (-1, 0, 1)):
                    with self.subTest(name, length_is=length_is, total=total):
                        self.exchange(name, length_is, "data", total)
                        # gzip's frame, and the header of each stored block.
                        plain = total - 18
                        plain -= 5 * -(-plain // (16383 + 5))
                        packed, buffers = self.exchange(name, length_is, "noise", plain)
                        self.assertEqual(packed, total)
                        self.assertEqual(buffers, [first] + [size] * (len(buffers) - 1))
                        self.assertLessEqual(len(buffers), number)
                        self.assertEqual(len(buffers) > 1, total > first and number > 1)

    def test_known_body_that_outgrows_its_first_buffer(self):
        for name in ("up/wide", "one/wide"):
            over = set()
            for size in range(BLOCKS, len(GROWING) + 1):
                packed, buffers = self.exchange(name, "known", "growing", size)
                self.assertEqual(buffers[0], size + MARGIN)
                over.add(packed - buffers[0])
            self.assertLessEqual({-1, 0, 1}, over)


class Flush(unittest.TestCase):
    def test_flushed_data_arrives_before_the_response_ends(self):
        for name in ("up", "smallest"):
            with self.subTest(name):
                self.check_flushes(nginx.port, f"/{name}/flushed/flushes")

    def test_flushed_data_that_the_socket_cannot_take_at_once(self):
        """What is left goes out when nginx calls the filters again, without data."""
        small_socket = Nginx(
            f"""
            gzip on;
            gzip_http_version 1.0;
            proxy_buffering off;
            proxy_buffer_size 64k;  # a whole piece, so that no other data follows
            proxy_buffers 4 64k;
            location / {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}
            """,
            "/",
            listen="sndbuf=4k",
        )
        self.addCleanup(small_socket.stop)
        self.check_flushes(small_socket.port, "/flushes", receive_buffer=4096)

    def check_flushes(self, port, path, **options):
        # HTTP/1.0: the body is the bare gzip stream.
        with connect(port, path, GZIP, version="1.0", **options) as sock:
            head = b""
            while b"\r\n\r\n" not in head:
                part = sock.recv(1)
                self.assertTrue(part, "the header ended before its blank line")
                head += part
            decoder = zlib.decompressobj(31)
            for number, piece in enumerate(FLUSHES):
                plain = b""
                while len(plain) < len(piece):
                    part = sock.recv(65536)
                    self.assertTrue(part, f"piece {number} did not arrive")
                    plain += decoder.decompress(part)
                self.assertEqual(plain, piece)
                self.assertFalse(decoder.eof)
                decoded.release()
            self.assertEqual(decoder.decompress(read_all(sock)), b"")
            self.assertTrue(decoder.eof)

    def test_flushes_without_data(self):
        start = len(nginx.log_text())
        response = fetch(nginx.port, "/sub/partial", GZIP)
        self.assertNotIn("[alert]", nginx.log_text()[start:])
        self.assertEqual(gunzip(response.body), b"<p>thread</p>")

    def test_broken_upstream_does_not_end_the_body(self):
        for path in ("/up/broken", "/up/flushed/broken"):
            with self.subTest(path):
                response = fetch(nginx.port, path, GZIP)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["content-encoding"], "gzip")
                self.assertTrue(response.wire)
                self.assertNotIn(b"\r\n0\r\n\r\n", response.raw)
                raw = read_all(connect(nginx.port, path, GZIP, version="1.0"))
                decoder = zlib.decompressobj(31)
                decoder.decompress(raw.partition(b"\r\n\r\n")[2])
                self.assertFalse(decoder.eof)


class SlowClient(unittest.TestCase):
    def cpu_ticks(self):
        stat = Path(f"/proc/{nginx.worker()}/stat").read_text().rpartition(") ")[2].split()
        return int(stat[11]) + int(stat[12])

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
                sock = connect(nginx.port, path, GZIP, receive_buffer=4096)
                self.addCleanup(sock.close)
                wait_for(lambda first=start: nginx.output_buffers(first), "output")
                time.sleep(0.3)
                ticks = self.cpu_ticks()
                time.sleep(0.3)
                self.assertLess(self.cpu_ticks() - ticks, 5, "the worker is spinning")
                body = harness.Response(read_all(sock)).body
                self.assertTrue(gunzip(body) == NOISE)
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
                sock = connect(nginx.port, f"/{name}/flushed/pieces", GZIP, receive_buffer=4096)
                self.addCleanup(sock.close)
                time.sleep(0.3)
                self.assertNotIn("compressor returned", "\n".join(nginx.module_log(start)))
                body = harness.Response(read_all(sock)).body
                self.assertTrue(gunzip(body) == b"".join(PIECES))


if __name__ == "__main__":
    unittest.main()
