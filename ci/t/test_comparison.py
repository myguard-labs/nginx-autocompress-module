"""The claims of the comparison table in README.md that no other test holds.

No times are measured: only sizes, counts, what nginx asks of malloc, and the answers.
"""

import base64
import gzip
import hashlib
import os
import random
import shlex
import shutil
import subprocess
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from unittest import mock

import harness
from bench import html_page
from harness import GZIP, Nginx, Upstream, connect, fetch, gunzip, read_all, wait_for, web_root

KIB = 1024
PAGE = html_page(100_000)
SMALL = PAGE[:4000]
# Repeats itself after 6,000 bytes: a window of 4 KiB does not see that.
FAR = random.Random(1).randbytes(6000) * 5

MD5 = hashlib.md5(SMALL, usedforsecurity=False).digest()
SHA256 = base64.b64encode(hashlib.sha256(SMALL).digest()).decode()
CHECKSUMS = {
    "Content-Digest": f"sha-256=:{SHA256}:",
    "Repr-Digest": f"sha-256=:{SHA256}:",
    "Digest": f"sha-256={SHA256}",
    "Content-MD5": base64.b64encode(MD5).decode(),
}

sent = threading.Event()
release = threading.Event()


def held(request):
    """The header and as many bytes as the path says; the rest after `release`."""
    count = int(request.argument)
    request.start_chunked()
    if count:
        request.chunk(PAGE[:count])
    sent.set()
    if release.wait(30):
        request.chunk(PAGE[count:])
        request.chunk(b"")


def checked(request):
    request.start(headers={**CHECKSUMS, "Content-Length": str(len(SMALL))})
    request.wfile.write(SMALL)


def packed(request):
    body = gzip.compress(SMALL)
    headers = {"Content-Encoding": "gzip", "Content-Length": str(len(body))}
    request.start(headers={**headers, "Content-Type": "application/octet-stream"})
    request.wfile.write(body)


def chunk_sizes(wire):
    """The sizes of the chunks of a chunked body: one for each output buffer, if there
    is only one buffer."""
    sizes, position = [], 0
    while True:
        line_end = wire.index(b"\r\n", position)
        size = int(wire[position:line_end], 16)
        if size == 0:
            return sizes
        sizes.append(size)
        position = line_end + 2 + size + 2


def setUpModule():
    global root, upstream, malloc_trace
    pages = {"page.html": PAGE, "page.txt": PAGE, "small.html": SMALL, "far.html": FAR}
    # A type that is not in gzip_types, with a .gz file next to it.
    pages |= {"static.bin": SMALL, "static.bin.gz": gzip.compress(SMALL)}
    root = web_root(pages, unittest.addModuleCleanup)
    upstream = Upstream({"held": held, "checked": checked, "packed": packed})
    unittest.addModuleCleanup(upstream.stop)
    malloc_trace = root / "malloc_trace.so"
    source = Path(__file__).with_name("malloc_trace.c")
    compiler = shlex.split(os.environ.get("CC", "cc"))
    subprocess.run([*compiler, "-shared", "-fPIC", "-o", malloc_trace, source], check=True)


def symbols(*options):
    """The names that nm shows for the server program, without their versions."""
    output = subprocess.check_output(["nm", *options, harness.NGINX_BIN], text=True)
    return {line.split()[-1].partition("@")[0] for line in output.splitlines()}


class Case(unittest.TestCase):
    module = False

    def start(self, http="", outer=""):
        """A new nginx; from here on self.compressors() tells what its worker allocates."""
        work = Path(tempfile.mkdtemp(prefix="zlibng-trace-"))
        self.addCleanup(shutil.rmtree, work)
        self.trace = work / "trace"
        self.trace.touch()
        http = f"""
            gzip on; {http}
            location /up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}
            location /stream/ {{
                proxy_pass http://127.0.0.1:{upstream.port}/;
                proxy_buffering off;
            }}
        """
        variables = {"LD_PRELOAD": str(malloc_trace), "MALLOC_TRACE": str(self.trace)}
        with mock.patch.dict(os.environ, variables):
            self.nginx = Nginx(http, root, module=self.module, outer=outer)
        self.addCleanup(self.nginx.stop)
        # An answer: the worker has allocated what it needs for itself.
        fetch(self.nginx.port, "/page.html")
        self.trace.write_text("")

    def compressors(self):
        """The sizes of the compressors allocated so far, and how many were freed."""
        sizes, freed = [], 0
        for line in self.trace.read_text().splitlines():
            if line == "free":
                freed += 1
            elif line == "shrink":
                # Not a compressor: the module only tried whether there is memory for one.
                sizes.pop()
            else:
                sizes.append(int(line.split()[1]))
        return sizes, freed

    def get(self, path, plain):
        """The compressed body, which must unpack to `plain`."""
        response = fetch(self.nginx.port, path, GZIP)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        self.assertTrue(gunzip(response.body) == plain)
        return response.body

    def assert_in_range(self, value, limits):
        self.assertGreater(value, limits[0])
        self.assertLess(value, limits[1])

    def cost(self, path, plain, http=""):
        """The sizes of the compressed body and of its one compressor, in a new nginx."""
        self.start(http)
        body = self.get(path, plain)
        (memory,), _ = self.compressors()
        return len(body), memory

    def while_held(self, path, count, http=""):
        """Asserts how many compressors there are while the upstream holds the rest back."""
        self.start(http)
        sent.clear()
        release.clear()
        self.addCleanup(release.set)
        sock = connect(self.nginx.port, path, GZIP)
        self.assertTrue(sent.wait(10))
        if count:
            wait_for(lambda: self.compressors()[0], "a compressor")
        # An answer: the worker has handled what came before it.
        fetch(self.nginx.port, "/page.html")
        self.assertEqual(len(self.compressors()[0]), count)
        release.set()
        self.assertTrue(gunzip(harness.Response(read_all(sock)).body) == PAGE)


class Stock(Case):
    """The column "nginx"; test_comparison_patch.py runs it on the patched one too."""

    # Size of the output, compared with zlib's level 1.
    size_range = 0.98, 1.02
    # KiB for each compressor: about 264, on Angie 280.
    memory_range = 250, 285

    def test_library(self):
        """zlib, also for gunzip and the gzipped log: both directions."""
        self.assertLessEqual({"deflate", "inflate"}, symbols("-D", "--undefined-only"))
        self.assertNotIn("zng_deflate", symbols())

    def test_default_level(self):
        self.start(f"location /1/ {{ alias {root}/; gzip_comp_level 1; }}")
        for name, plain in (("small.html", SMALL), ("page.html", PAGE)):
            with self.subTest(name):
                body = self.get(f"/{name}", plain)
                self.assertEqual(body, self.get(f"/1/{name}", plain))
                packer = zlib.compressobj(1, wbits=31)
                zlibs = len(packer.compress(plain) + packer.flush())
                self.assert_in_range(len(body) / zlibs, self.size_range)

    def test_new_compressor_for_each_response_and_none_idle(self):
        self.start()
        for _ in range(3):
            self.get("/page.html", PAGE)
        wait_for(lambda: self.compressors()[1] == 3, "three freed compressors")
        self.assertEqual(len(self.compressors()[0]), 3)

    def test_memory(self):
        _, memory = self.cost("/page.html", PAGE)
        self.assert_in_range(memory / KIB, self.memory_range)

    def test_less_memory_for_a_short_response(self):
        self.start()
        self.get("/small.html", SMALL)
        # Too small to be in the trace.
        self.assertEqual(self.compressors()[0], [])

    def test_stream_without_data_has_a_compressor(self):
        self.while_held("/stream/held/0", 1)

    def test_failed_allocation_ends_only_that_request(self):
        self.start()
        worker = self.nginx.worker()
        fail = self.trace.with_name("trace.fail")
        fail.touch()
        self.assertEqual(read_all(connect(self.nginx.port, "/page.html", GZIP)), b"")
        fail.unlink()
        self.get("/page.html", PAGE)
        self.assertEqual(self.nginx.worker(), worker)

    def test_vary_only_with_gzip_vary(self):
        self.start(f"location /vary/ {{ alias {root}/; gzip_vary on; }}")
        for path, expected in (
            ("/page.html", None),
            ("/vary/page.html", "Accept-Encoding"),
            ("/vary/page.txt", None),
        ):
            with self.subTest(path):
                response = fetch(self.nginx.port, path, GZIP)
                self.assertEqual(response.headers.get("vary"), expected)

    def test_vary_of_gunzip_only_with_gzip_vary(self):
        proxy = f"proxy_pass http://127.0.0.1:{upstream.port}/; gunzip on;"
        self.start(f"""
            location /unpack/ {{ {proxy} }}
            location /vary/ {{ {proxy} gzip_vary on; }}
        """)
        for path, expected in (("/unpack/packed", None), ("/vary/packed", "Accept-Encoding")):
            with self.subTest(path):
                response = fetch(self.nginx.port, path)
                self.assertTrue(response.body == SMALL)
                self.assertEqual(response.headers.get("vary"), expected)

    def test_buffers_are_as_set(self):
        self.start("gzip_buffers 1 512;")
        response = fetch(self.nginx.port, "/page.html", GZIP)
        self.assertTrue(gunzip(response.body) == PAGE)
        sizes = chunk_sizes(response.wire)
        self.assertGreater(len(sizes), 1)
        self.assertEqual(max(sizes), 512)

    def test_checksums_become_wrong(self):
        """They stay as they were, but are not those of the bytes that are sent."""
        self.start()
        self.assertNotEqual(self.get("/up/checked", SMALL), SMALL)
        headers = fetch(self.nginx.port, "/up/checked", GZIP).headers
        for name, value in CHECKSUMS.items():
            with self.subTest(name):
                self.assertEqual(headers.get(name.lower()), value)

    def test_no_buffer_damages_larger_responses(self):
        self.start("gzip_no_buffer on;")
        self.get("/small.html", SMALL)
        response = fetch(self.nginx.port, "/page.html", GZIP)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        with self.assertRaises((AssertionError, zlib.error)):
            self.assertTrue(gunzip(response.body) == PAGE)

    def test_window(self):
        size, memory = self.cost("/far.html", FAR)
        small_size, small_memory = self.cost("/far.html", FAR, "gzip_window 4k;")
        self.assertGreater(small_size, 3 * size)
        self.assertLess(small_memory, 0.7 * memory)

    def test_hash(self):
        size, memory = self.cost("/page.html", PAGE)
        small_size, small_memory = self.cost("/page.html", PAGE, "gzip_hash 512;")
        self.assertGreater(small_size, 1.2 * size)
        self.assertLess(small_memory, 0.7 * memory)

    def test_postpone_gzipping(self):
        """nginx waits for more of the body before it takes a compressor."""
        self.while_held("/up/held/60000", 1)
        self.while_held("/up/held/60000", 0, "postpone_gzipping 100k;")


class Static(Case):
    """gzip_static in the column "nginx". The servers of build-comparison.sh do not have
    it, so this does not run on the patched one."""

    def test_vary_only_with_gzip_vary(self):
        """gzip_static chooses by client for any type."""
        self.start(f"""
            location /static/ {{ alias {root}/; gzip_static on; }}
            location /vary/ {{ alias {root}/; gzip_static on; gzip_vary on; }}
        """)
        for path, expected in (
            ("/static/static.bin", None),
            ("/vary/static.bin", "Accept-Encoding"),
        ):
            with self.subTest(path):
                response = fetch(self.nginx.port, path)
                self.assertTrue(response.body == SMALL)
                self.assertEqual(response.headers.get("vary"), expected)


class Module(Case):
    """The column "nginx with this module"."""

    module = True

    def test_memory(self):
        """With 16 idle ones, which test_cache.py counts, this makes about 5.4 MiB."""
        _, memory = self.cost("/page.html", PAGE)
        self.assert_in_range(memory / KIB, (330, 350))

    def test_window(self):
        size, memory = self.cost("/far.html", FAR)
        # KiB for each compressor: about 230 and 218.
        for window, limits in (("4k", (220, 240)), ("1k", (208, 228))):
            with self.subTest(window):
                small_size, small_memory = self.cost("/far.html", FAR, f"gzip_window {window};")
                self.assertGreater(small_size, 3 * size)
                self.assertLess(small_memory, 0.7 * memory)
                self.assert_in_range(small_memory / KIB, limits)

    def test_hash_has_no_effect(self):
        default = self.cost("/page.html", PAGE)
        self.assertEqual(self.cost("/page.html", PAGE, "gzip_hash 512;"), default)

    def test_postpone_gzipping_has_no_effect(self):
        self.while_held("/up/held/60000", 1, "postpone_gzipping 100k;")


if __name__ == "__main__":
    unittest.main()
