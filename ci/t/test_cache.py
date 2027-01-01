"""The worker's idle compressors: reuse, limits, aborted and failed requests."""

import os
import random
import resource
import socket
import threading
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

import harness
from harness import (
    GZIP,
    Nginx,
    Upstream,
    connect,
    fetch,
    gunzip,
    read_all,
    unpacks_in_window,
    wait_for,
    web_root,
)

MAX_IDLE = 16
# How many responses return a compressor before the worker looks for one that it does not need.
FREE_EVERY = 1024
# What a compressor takes with a window of 32 KiB, and of 1 KiB.
LARGE, SMALLER = 344 << 10, 220 << 10
CLIENTS = MAX_IDLE + 2
PIECES = 4
PIECE = 20_000
PAGE = random.Random(0).randbytes(50_000).hex().encode()
NOISE = random.Random(1).randbytes(8 << 20)
SMALL = PAGE[:1000]  # level 1
BODIES = [random.Random(n).randbytes(PIECES * PIECE // 2).hex().encode() for n in range(CLIENTS)]

# All responses, and the test itself, move from piece to piece together.
step = threading.Barrier(CLIENTS + 1, timeout=10)
# The upstream has sent its header; the test lets it go on.
body_wanted = threading.Event()
# The end of the responses that the test holds open, one event for each round.
ends: dict[str, threading.Event] = {}


def interleaved(request):
    body = BODIES[int(request.argument)]
    request.start_chunked()
    for position in range(0, len(body), PIECE):
        request.chunk(body[position : position + PIECE])
        step.wait()
    request.chunk(b"")


def held(request):
    request.start_chunked()
    request.chunk(PAGE)
    if ends[request.argument].wait(60):
        request.chunk(b"")


def cut_off(request):
    """Closes the connection halfway through a small body of known length."""
    request.start(headers={"Content-Length": str(len(SMALL))})
    request.wfile.write(SMALL[: len(SMALL) // 2])
    request.close_connection = True


def header_first(request):
    request.start_chunked()
    if body_wanted.wait(60):
        request.chunk(PAGE)
        request.chunk(b"")


class Cache(unittest.TestCase):
    """Every test has its own nginx, so its worker starts without compressors."""

    def setUp(self):
        # A test that timed out breaks the shared barrier; the next test starts whole.
        step.reset()
        pages = {"page.html": PAGE, "noise.html": NOISE, "small.html": SMALL, "cut.html": SMALL}
        self.root = root = web_root(pages, self.addCleanup)
        upstream = Upstream(
            {
                "interleaved": interleaved,
                "header_first": header_first,
                "held": held,
                "cut_off": cut_off,
            },
            self.addCleanup,
        )
        self.nginx = Nginx(
            f"""
            gzip on;
            location /level3/ {{ alias {root}/; gzip_comp_level 3; }}
            location /level9/ {{ alias {root}/; gzip_comp_level 9; }}
            location /window1k/ {{ alias {root}/; gzip_window 1k; }}
            location /pieces/ {{
                alias {root}/;
                output_buffers 1 256;
                open_file_cache max=1;
            }}
            location /whole/ {{ alias {root}/; gzip_buffers 40 256k; }}
            location /up/ {{
                proxy_pass http://127.0.0.1:{upstream.port}/;
                proxy_buffering off;
            }}
            location /up1k/ {{
                proxy_pass http://127.0.0.1:{upstream.port}/;
                proxy_buffering off;
                gzip_window 1k;
            }}
            location /buffered/ {{
                proxy_pass http://127.0.0.1:{upstream.port}/;
                postpone_output 0;  # so that the client gets the header at once
            }}
            """,
            root,
            self.addCleanup,
        )
        self.seen = 0

    def events(self):
        """What happened to compressors since the last call."""
        log = self.nginx.module_log(self.seen)
        self.seen += len(log)
        return [m.removeprefix("compressor ") for m in log if m.startswith("compressor ")]

    def page(self, path="/page.html"):
        response = fetch(self.nginx.port, path, GZIP)
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.assertTrue(gunzip(response.body) == PAGE)
        return response.body

    def small(self, path="/small.html"):
        self.assertTrue(gunzip(fetch(self.nginx.port, path, GZIP).body) == SMALL)

    def test_reuse_only_at_the_same_level(self):
        first = {level: self.page(f"/level{level}/page.html") for level in (3, 9)}
        self.assertTrue(first[3] != first[9])
        self.assertEqual(
            self.events(),
            ["created, level 3", "returned, 1 idle", "created, level 9", "returned, 2 idle"],
        )
        for level in (9, 3, 3, 9):
            # Byte for byte what a new compressor makes.
            self.assertTrue(self.page(f"/level{level}/page.html") == first[level])
            self.assertEqual(self.events(), [f"reused, level {level}", "returned, 2 idle"])

    def interleave(self, locations=("up",)):
        """Has all responses under way at once, in the locations by turns; returns the
        compressor events."""
        paths = [f"/{locations[n % len(locations)]}/interleaved/{n}" for n in range(CLIENTS)]
        socks = [connect(self.nginx.port, path, GZIP) for path in paths]
        heads = [sock.recv(1) for sock in socks]
        for _ in range(PIECES):
            step.wait()
        for path, head, sock, body in zip(paths, heads, socks, BODIES, strict=True):
            packed = harness.Response(head + read_all(sock)).body
            self.assertTrue(gunzip(packed) == body)
            if len(locations) > 1:
                self.assertEqual(unpacks_in_window(packed, 10), path.startswith("/up1k/"), path)
        return self.events()

    def test_interleaved_responses_and_the_idle_limit(self):
        returned = [f"returned, {min(n, MAX_IDLE)} idle" for n in range(1, CLIENTS + 1)]
        self.assertEqual(self.interleave(), ["created, level 2"] * CLIENTS + returned)
        self.assertEqual(
            Counter(self.interleave()[:CLIENTS]),
            {"reused, level 2": MAX_IDLE, "created, level 2": CLIENTS - MAX_IDLE},
        )

    def test_interleaved_responses_with_two_windows(self):
        """A compressor never serves a location with another window."""
        locations = ("up", "up1k")
        self.interleave(locations)
        # The locations change places: the first to come finds an idle one of the other.
        self.assertEqual(
            Counter(self.interleave(locations[::-1])[:CLIENTS]),
            {"reused, level 2": MAX_IDLE, "created, level 2": CLIENTS - MAX_IDLE},
        )

    def at_once(self, name, count):
        """Has `count` responses under way at once, then ends them; returns how many
        compressors were created and reused for them."""
        end = ends[name] = threading.Event()
        start = self.seen
        socks = [connect(self.nginx.port, f"/up/held/{name}", GZIP) for _ in range(count)]

        def lines(*prefixes):
            return sum(m.startswith(prefixes) for m in self.nginx.module_log(start))

        # No response can end before all of them have a compressor.
        wait_for(
            lambda: lines("compressor created", "compressor reused") == count,
            "a compressor for every response",
        )
        end.set()
        for sock in socks:
            self.assertTrue(gunzip(harness.Response(read_all(sock)).body) == PAGE)
        wait_for(lambda: lines("compressor returned") == count, "every compressor to come back")
        return Counter(m for m in self.events() if not m.startswith("returned"))

    def test_as_many_compressors_stay_as_were_in_use_up_to_the_limit(self):
        created, reused = "created, level 2", "reused, level 2"
        self.assertEqual(self.at_once("first", MAX_IDLE), {created: MAX_IDLE})
        self.assertEqual(self.at_once("second", MAX_IDLE), {reused: MAX_IDLE})
        self.assertEqual(self.at_once("third", MAX_IDLE + 1), {reused: MAX_IDLE, created: 1})

    def test_a_full_cache_makes_room_for_other_levels(self):
        self.interleave()
        for _ in range(2):
            for level in (3, 9):
                self.page(f"/level{level}/page.html")
        events = [m for m in self.events() if not m.startswith("returned")]
        self.assertEqual(
            events, [f"{how}, level {n}" for how in ("created", "reused") for n in (3, 9)]
        )

    def test_idle_memory_is_counted_in_bytes(self):
        """By window: that is what the size of a compressor depends on."""
        for path in ("/page.html", "/window1k/page.html", "/page.html"):
            self.page(path)
        self.assertEqual(
            [m for m in self.nginx.module_log() if m.startswith("idle")],
            [f"idle compressors take {n} bytes" for n in (LARGE, LARGE + SMALLER, LARGE + SMALLER)],
        )

    def test_no_compressor_before_the_body(self):
        self.header_before_body("/buffered/header_first")

    def test_no_compressor_for_a_flushed_header(self):
        """Without proxy_buffering, nginx flushes the header and then waits."""
        self.header_before_body("/up/header_first")

    def header_before_body(self, path):
        body_wanted.clear()
        sock = connect(self.nginx.port, path, GZIP)
        head = sock.recv(1)
        self.assertTrue(head)
        self.assertEqual(self.events(), [])
        body_wanted.set()
        response = harness.Response(head + read_all(sock))
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.assertTrue(gunzip(response.body) == PAGE)
        self.assertEqual(self.events(), ["created, level 2", "returned, 1 idle"])

    def test_client_abort_returns_the_compressor(self):
        sock = connect(self.nginx.port, "/noise.html", GZIP, receive_buffer=4096)
        self.assertTrue(sock.recv(1000))
        self.assertEqual(self.events(), ["created, level 2"])
        sock.close()
        start = self.seen
        wait_for(
            lambda: any("returned" in m for m in self.nginx.module_log(start)),
            "the end of the request",
        )
        self.assertEqual(self.events(), ["returned, 1 idle"])
        self.page()
        self.assertEqual(self.events(), ["reused, level 2", "returned, 1 idle"])

    def test_cut_off_small_response_frees_its_compressor(self):
        """Its stream did not end, so it is not used again."""
        for path in ("/buffered/cut_off", "/up/cut_off"):
            with self.subTest(path):
                start = self.seen
                read_all(connect(self.nginx.port, path, GZIP))
                wait_for(
                    lambda first=start: any("returned" in m for m in self.nginx.module_log(first)),
                    "the end of the request",
                )
                self.small()
                new, reused = "created, level 1", "reused, level 1"
                self.assertEqual(self.events(), [new, "returned, 0 idle", new, "returned, 1 idle"])
                # One whose stream ended is used again, here by a response that is cut
                # off too, so the next round starts without one.
                read_all(connect(self.nginx.port, path, GZIP))
                wait_for(
                    lambda: "compressor returned, 0 idle" in self.nginx.module_log(self.seen),
                    "the end of the request",
                )
                self.assertEqual(self.events(), [reused, "returned, 0 idle"])

    def test_file_that_became_shorter_does_not_spoil_the_next_response(self):
        """Nothing is flushed when it breaks off, so level 1 has an open block then."""
        self.small("/pieces/cut.html")
        self.assertEqual(self.events(), ["created, level 1", "returned, 1 idle"])
        # nginx has the old size in its cache.
        os.truncate(self.root / "cut.html", 768)
        self.nginx.expect_log("pread() read only 0 of 232 from")
        read_all(connect(self.nginx.port, "/pieces/cut.html", GZIP))
        # The data first: that is what matters.
        self.small()
        self.assertEqual(
            self.events(),
            ["reused, level 1", "returned, 0 idle", "created, level 1", "returned, 1 idle"],
        )

    def test_finished_response_passes_through(self):
        """A client that takes the rest after the end does not start a compressor."""
        # The buffers hold the whole response, which is more than the socket takes.
        sock = connect(self.nginx.port, "/whole/noise.html", GZIP, receive_buffer=4096)
        self.addCleanup(sock.close)
        wait_for(
            lambda: any("returned" in m for m in self.nginx.module_log()),
            "the end of the compression",
        )
        self.assertTrue(gunzip(harness.Response(read_all(sock)).body) == NOISE)
        self.assertEqual(self.events(), ["created, level 2", "returned, 1 idle"])

    def test_failed_creation_ends_only_that_request(self):
        self.page("/level3/page.html")
        # Room for nginx's own small allocations, not for a compressor.
        worker = self.nginx.worker()
        pages = int(Path(f"/proc/{worker}/statm").read_text().split()[0])
        limit = pages * os.sysconf("SC_PAGE_SIZE") + 200_000
        before = resource.prlimit(worker, resource.RLIMIT_AS)
        resource.prlimit(worker, resource.RLIMIT_AS, (limit, before[1]))
        self.assertEqual(read_all(connect(self.nginx.port, "/page.html", GZIP)), b"")
        log = self.nginx.log_text()
        self.assertEqual(log.count("autocompress: no memory for a compressor, request ended"), 1)
        self.assertNotIn("panic", log)
        # Requests that need no new compressor go on; then so do the others.
        self.assertTrue(fetch(self.nginx.port, "/page.html").body == PAGE)
        self.page("/level3/page.html")
        self.assertIn("reused, level 3", self.events())
        resource.prlimit(worker, resource.RLIMIT_AS, before)
        self.page()
        self.assertEqual(self.nginx.worker(), worker)


class Unneeded(unittest.TestCase):
    """After every FREE_EVERY responses that returned a compressor, the worker frees the one
    idle longest, if none of them needed it."""

    # What only the build with autocompress_test takes.
    DIRECTIVE = ""

    def setUp(self):
        root = web_root({"page.html": PAGE}, self.addCleanup)
        self.nginx = Nginx(
            f"""
            gzip on;
            location /level2/ {{ alias {root}/; gzip_comp_level 2; }}
            location /level3/ {{ alias {root}/; gzip_comp_level 3; }}
            location /window1k/ {{ alias {root}/; gzip_window 1k; }}
            {self.DIRECTIVE}
            """,
            root,
            self.addCleanup,
        )
        self.seen = 0
        self.unpacked = set()
        self.returned = 0

    def pages(self, level, count=1):
        """Gets the page that many times, one response after the other. Returns what the
        module said about compressors and their memory."""
        for _ in range(count):
            body = fetch(self.nginx.port, f"/{level}/page.html", GZIP).body
            # The same bytes unpack to the same.
            if body not in self.unpacked:
                self.assertTrue(gunzip(body) == PAGE)
                self.unpacked.add(body)
        self.returned += count

        def lines():
            log = self.nginx.module_log(self.seen)
            wanted = ("compressor ", "idle compressors take ")
            return [m for m in log if m.startswith(wanted)], len(log)

        # A client can have its response before the worker has logged the end of it.
        wait_for(
            lambda: sum(m.startswith("compressor returned") for m in lines()[0]) == count,
            "every compressor to come back",
        )
        found, length = lines()
        self.seen += length
        return found

    def kept(self, level, count, idle, memory):
        """Gets the page `count` times with a compressor that is idle already, and none goes."""
        self.assertEqual(
            Counter(self.pages(level, count)),
            {
                f"compressor reused, level {level.removeprefix('level')}": count,
                f"compressor returned, {idle} idle": count,
                f"idle compressors take {memory} bytes": count,
            },
        )

    def one(self, level, how, idle, memory):
        number = 2 if level == "window1k" else level.removeprefix("level")
        self.assertEqual(
            self.pages(level),
            [
                f"compressor {how}, level {number}",
                f"compressor returned, {idle} idle",
                f"idle compressors take {memory} bytes",
            ],
        )

    def test_the_compressor_idle_longest_goes_when_no_response_needed_it(self):
        self.one("window1k", "created", 1, SMALLER)  # response 1
        self.one("level2", "created", 2, SMALLER + LARGE)
        # Response 1024 is the first that looks: the small one is 1023 responses old.
        self.kept("level2", FREE_EVERY - 2, 2, SMALLER + LARGE)
        self.kept("level2", FREE_EVERY - 1, 2, SMALLER + LARGE)
        # Response 2048 looks again. The small one goes, and the one of level 3 stays.
        self.one("level3", "created", 2, 2 * LARGE)
        self.kept("level2", FREE_EVERY - 1, 2, 2 * LARGE)
        # Response 3072: the one of level 3 is FREE_EVERY responses old, just enough.
        self.one("level2", "reused", 1, LARGE)
        self.assertEqual(self.returned, 3 * FREE_EVERY)
        self.one("level3", "created", 2, 2 * LARGE)


class UnneededWithTestModule(Unneeded):
    """The same with the module that has the directive autocompress_test, which is a build of
    its own. No location here gets a step from it."""

    DIRECTIVE = "location /fixed/ { autocompress_test step=0; }"


class Memcached(unittest.TestCase):
    def test_response_resumes_without_an_event_pipe(self):
        """The memcached upstream sends straight to the filters without an event pipe."""
        from test_memory import SlowClock

        root = web_root({}, self.addCleanup)
        address = str(root / "memcached.sock")
        clock = SlowClock(self.addCleanup)
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(address)
            listener.listen()
            listener.settimeout(30)
            with mock.patch.dict(os.environ, clock.environment):
                nginx = Nginx(
                    f"""
                    gzip on;
                    gzip_buffers 16 4k;
                    # The write filter posts its event when it can send another chunk.
                    sendfile_max_chunk 1k;
                    location = /page.html {{
                        set $memcached_key page;
                        memcached_pass unix:{address};
                        memcached_buffer_size 128k;
                    }}
                    """,
                    root,
                    self.addCleanup,
                )
            clock.slow()
            start = len(nginx.module_log())
            with connect(nginx.port, "/page.html", GZIP) as client:
                upstream, _ = listener.accept()
                with upstream:
                    upstream.settimeout(30)
                    with upstream.makefile("rb") as request:
                        self.assertEqual(request.readline(), b"get page\r\n")
                    upstream.sendall(b"VALUE page 0 %d\r\n" % len(PAGE) + PAGE + b"\r\nEND\r\n")
                    response = harness.Response(read_all(client))
            self.assertEqual(
                (response.status, response.headers.get("content-encoding")), (200, "gzip")
            )
            self.assertTrue(gunzip(response.body) == PAGE)
            self.assertTrue(
                any(line.startswith("pause after") for line in nginx.module_log(start)),
                "the memcached response never paused",
            )


if __name__ == "__main__":
    unittest.main()
