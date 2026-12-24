"""Worker memory and lifecycle: aborted clients, reload under load, flat memory.

ci/tools/memcheck.py runs the lifecycle part again, checking all memory.
"""

import random
import re
import signal
import threading
import unittest
from pathlib import Path

import harness
from harness import GZIP, Nginx, Upstream, connect, fetch, gunzip, wait_for, web_root

LEVELS = range(1, 10)
SIZES = (100, 8192, 100_000, 1 << 20)
# Hex digits shrink to about half, so large bodies need several buffers.
DATA = random.Random(3).randbytes(SIZES[-1] // 2).hex().encode()
NOISE = random.Random(4).randbytes(4 << 20)
WARMUP, REQUESTS, STEP = 1000, 10_000, 500
# A leaked compressor is over 100 KiB of touched memory, per request.
MAX_GROWTH = 2048  # KiB


# The client is gone; lets the upstream end the response that it holds back.
gone = threading.Event()


def half(request):
    """Sends half of a small body of known length, then waits longer than any test does."""
    request.start(headers={"Content-Length": "1000"})
    request.wfile.write(DATA[:500])
    gone.wait(120)
    request.close_connection = True


class Server(unittest.TestCase):
    def setUp(self):
        upstream = Upstream({"half": half}, self.addCleanup)
        pages = {f"{size}.html": DATA[:size] for size in SIZES} | {"noise.html": NOISE}
        root = web_root(pages, self.addCleanup)
        levels = "".join(
            f"location /level{level}/ {{ alias {root}/; gzip_comp_level {level}; }}\n"
            for level in LEVELS
        )
        origin = f"proxy_pass http://127.0.0.1:{upstream.port}/; proxy_buffering off;"
        self.nginx = Nginx(
            f"gzip on;\n{levels} location /up/ {{ {origin} }}", root, self.addCleanup
        )
        # The last answer that unpacked to the page, by level and size.
        self.unpacked = {}

    def get(self, level, size):
        response = fetch(self.nginx.port, f"/level{level}/{size}.html", GZIP)
        self.assertEqual(response.headers["content-encoding"], "gzip")
        body = response.body
        # The same bytes unpack to the same. Unpacking every answer, nginx waits
        # for the test for about a fifth of the time.
        if self.unpacked.get((level, size)) != body:
            self.assertTrue(gunzip(body) == DATA[:size])
            self.unpacked[level, size] = body

    def abort(self, level):
        """Reads the start of a large response and goes away."""
        sock = connect(self.nginx.port, f"/level{level}/noise.html", GZIP, receive_buffer=4096)
        with sock:
            self.assertTrue(sock.recv(1000))

    def all_returned(self):
        log = self.nginx.module_log()
        taken = sum(m.startswith(("compressor created", "compressor reused")) for m in log)
        returned = sum(m.startswith("compressor returned") for m in log)
        return taken > 0 and taken == returned


class Lifecycle(Server):
    def workers(self):
        return set(self.nginx.workers())

    def test_client_aborts(self):
        for level in LEVELS:
            with self.subTest(level=level):
                self.abort(level)
                wait_for(self.all_returned, "the compressor to come back", 60)
                # The same compressor, cut off in the middle of a stream.
                self.get(level, SIZES[2])

    def test_client_aborts_of_small_responses(self):
        """These run at level 1, whose compressor is freed if its stream did not end."""
        self.addCleanup(gone.set)
        for _ in range(3):
            gone.clear()
            start = len(self.nginx.module_log())
            with connect(self.nginx.port, "/up/half", GZIP) as sock:
                self.assertTrue(sock.recv(1000))
                wait_for(
                    lambda first=start: self.nginx.output_buffers(first),
                    "the compressor to run",
                )
            wait_for(self.all_returned, "the compressor to come back", 60)
            gone.set()
            self.get(1, SIZES[0])
            events = [m for m in self.nginx.module_log(start) if m.startswith("compressor")]
            self.assertIn(events[0], ("compressor created, level 1", "compressor reused, level 1"))
            self.assertEqual(
                events[1:],
                [
                    "compressor returned, 0 idle",
                    "compressor created, level 1",
                    "compressor returned, 1 idle",
                ],
            )

    def test_reload_under_load(self):
        stop = threading.Event()
        served, errors = [0] * 4, []

        def load(n):
            choose = random.Random(n)
            try:
                while not stop.is_set():
                    self.get(choose.choice(LEVELS), choose.choice(SIZES))
                    served[n] += 1
                    if served[n] % 5 == 0:
                        self.abort(choose.choice(LEVELS))
            except Exception as error:  # noqa: BLE001 - reported by the test
                errors.append(error)

        threads = [threading.Thread(target=load, args=(n,)) for n in range(len(served))]
        for thread in threads:
            thread.start()
        try:
            wait_for(lambda: errors or min(served) >= 5, "load", 60)
            old = self.workers()
            # Still being sent when the old worker is told to quit.
            slow = connect(self.nginx.port, "/level5/noise.html", GZIP, receive_buffer=4096)
            head = slow.recv(1000)
            self.nginx.process.send_signal(signal.SIGHUP)
            wait_for(lambda: self.workers() - old, "the new worker", 60)
            before = list(served)
            wait_for(
                lambda: errors or all(n >= m + 5 for n, m in zip(served, before, strict=True)),
                "load on the new worker",
                60,
            )
            rest = harness.read_all(slow)
            self.assertTrue(gunzip(harness.Response(head + rest).body) == NOISE)
        finally:
            stop.set()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        wait_for(lambda: not old & self.workers(), "the old worker to exit", 60)
        wait_for(self.all_returned, "every compressor to come back", 60)


class FlatMemory(Server):
    def resident(self):
        status = Path(f"/proc/{self.nginx.worker()}/status").read_text(encoding="ascii")
        return int(re.search(r"VmRSS:\s+(\d+) kB", status)[1])

    def test_no_growth(self):
        choose = random.Random(5)
        start = None
        for n in range(1, REQUESTS + 1):
            self.get(choose.choice(LEVELS), choose.choice(SIZES))
            if n == WARMUP:
                start = self.resident()
            # Checked on the way, so that a leak fails before memory runs out.
            elif start and n % STEP == 0:
                growth = self.resident() - start
                self.assertLess(growth, MAX_GROWTH, f"KiB of growth at request {n}")
        print(f"\nresident: {start} KiB at {WARMUP}, {start + growth} KiB at {REQUESTS}")


if __name__ == "__main__":
    unittest.main()
