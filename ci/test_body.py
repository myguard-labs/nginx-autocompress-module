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
FLUSHES = [NOISE[:size] for size in (1, 5000, 8192, 1, 20000, 100)]
OUT_BUFS = 16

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


def broken(request):
    request.start_chunked()
    request.chunk(DATA[:5000])
    request.close_connection = True


def setUpModule():
    global nginx
    root = Path(tempfile.mkdtemp(prefix="zlibng-root-"))
    unittest.addModuleCleanup(harness.shutil.rmtree, root)
    for size in SIZES:
        (root / f"{size}.html").write_bytes(DATA[:size])
    (root / "noise.html").write_bytes(NOISE)

    upstream = Upstream(
        {
            "size": lambda r: chunked(DATA[: int(r.argument)], 100_000)(r),
            "noise": chunked(NOISE, 100_000),
            "flushes": flushes,
            "broken": broken,
        }
    )
    unittest.addModuleCleanup(upstream.stop)
    nginx = Nginx(
        f"""
        zlibng on;
        zlibng_min_length 0;
        gzip_http_version 1.0;
        location /sendfile/ {{ alias {root}/; sendfile on; }}
        location /large/ {{ alias {root}/; output_buffers 2 1m; }}
        location /up/ {{
            proxy_pass http://127.0.0.1:{upstream.port}/;
            proxy_max_temp_file_size 0;
        }}
        location /unbuffered/ {{
            proxy_pass http://127.0.0.1:{upstream.port}/;
            proxy_buffering off;
        }}
        """,
        root,
    )
    unittest.addModuleCleanup(nginx.stop)


class RoundTrip(unittest.TestCase):
    def test_sizes(self):
        for path in ("/{}.html", "/sendfile/{}.html", "/large/{}.html", "/up/size/{}"):
            for size in SIZES:
                with self.subTest(path=path, size=size):
                    response = fetch(nginx.port, path.format(size), GZIP)
                    self.assertEqual(response.headers["content-encoding"], "gzip")
                    # assertEqual would print megabytes.
                    self.assertTrue(gunzip(response.body) == DATA[:size])


class Flush(unittest.TestCase):
    def test_flushed_data_arrives_before_the_response_ends(self):
        # HTTP/1.0: the body is the bare gzip stream.
        with connect(nginx.port, "/unbuffered/flushes", GZIP, version="1.0") as sock:
            head = b""
            while b"\r\n\r\n" not in head:
                head += sock.recv(1)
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

    def test_broken_upstream_does_not_end_the_body(self):
        for path in ("/up/broken", "/unbuffered/broken"):
            with self.subTest(path):
                raw = read_all(connect(nginx.port, path, GZIP))
                self.assertNotIn(b"\r\n0\r\n\r\n", raw)
                raw = read_all(connect(nginx.port, path, GZIP, version="1.0"))
                decoder = zlib.decompressobj(31)
                decoder.decompress(raw.partition(b"\r\n\r\n")[2])
                self.assertFalse(decoder.eof)


class SlowClient(unittest.TestCase):
    def cpu_ticks(self):
        stat = Path(f"/proc/{nginx.worker()}/stat").read_text().rpartition(") ")[2].split()
        return int(stat[11]) + int(stat[12])

    def test_stalled_client_holds_few_buffers(self):
        for path in ("/noise.html", "/large/noise.html", "/up/noise"):
            with self.subTest(path):
                start = len(nginx.module_log())

                def buffers(first=start):
                    log = nginx.module_log(first)
                    return [int(m.split()[-1]) for m in log if m.startswith("output buffer ")]

                sock = connect(nginx.port, path, GZIP, receive_buffer=4096)
                self.addCleanup(sock.close)
                wait_for(buffers, "output")
                time.sleep(0.3)
                ticks = self.cpu_ticks()
                time.sleep(0.3)
                self.assertLess(self.cpu_ticks() - ticks, 5, "the worker is spinning")
                if path != "/up/noise":  # nginx stops reading the upstream earlier
                    self.assertEqual(max(buffers()), OUT_BUFS)

                body = harness.Response(read_all(sock)).body
                self.assertTrue(gunzip(body) == NOISE)
                self.assertLessEqual(max(buffers()), OUT_BUFS)


if __name__ == "__main__":
    unittest.main()
