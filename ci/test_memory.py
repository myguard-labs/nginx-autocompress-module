"""Worker memory and lifecycle: aborted clients, reload under load, flat memory.

ci/valgrind.py runs the lifecycle part again under Valgrind.
"""

import random
import re
import signal
import tempfile
import threading
import unittest
from pathlib import Path

import harness
from harness import Nginx, connect, fetch, gunzip, wait_for

GZIP = {"Accept-Encoding": "gzip"}
LEVELS = range(1, 10)
SIZES = (100, 8192, 100_000, 1 << 20)
# Hex digits shrink to about half, so large bodies need several buffers.
DATA = random.Random(3).randbytes(SIZES[-1] // 2).hex().encode()
NOISE = random.Random(4).randbytes(4 << 20)
WARMUP, REQUESTS, STEP = 1000, 10_000, 500
# A leaked compressor is over 100 KiB of touched memory, per request.
MAX_GROWTH = 2048  # KiB


class Server(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp(prefix="zlibng-root-"))
        self.addCleanup(harness.shutil.rmtree, root)
        for size in SIZES:
            (root / f"{size}.html").write_bytes(DATA[:size])
        (root / "noise.html").write_bytes(NOISE)
        levels = "".join(
            f"location /level{level}/ {{ alias {root}/; zlibng_comp_level {level}; }}\n"
            for level in LEVELS
        )
        self.nginx = Nginx(f"zlibng on;\n{levels}", root)
        self.addCleanup(self.nginx.stop)

    def get(self, level, size):
        response = fetch(self.nginx.port, f"/level{level}/{size}.html", GZIP)
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.assertTrue(gunzip(response.body) == DATA[:size])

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
        pid = self.nginx.process.pid
        return set(Path(f"/proc/{pid}/task/{pid}/children").read_text(encoding="ascii").split())

    def test_client_aborts(self):
        for level in LEVELS:
            with self.subTest(level=level):
                self.abort(level)
                wait_for(self.all_returned, "the compressor to come back", 60)
                # The same compressor, cut off in the middle of a stream.
                self.get(level, SIZES[2])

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
