"""The test harness itself: what it leaves behind, and what it accepts."""

import contextlib
import errno
import gzip
import io
import os
import random
import runpy
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import harness
from bench import Client
from harness import Nginx, free_port, wait_for, web_root

# A test run that starts an nginx, says which processes it has, and waits for a signal.
HOLDER = """
import signal, time, unittest
from harness import Nginx
# A shell's background job starts with SIGINT ignored.
signal.signal(signal.SIGINT, signal.default_int_handler)
nginx = Nginx("", {root!r})
# Not one long sleep: a signal that arrives after Python's last check and before the system
# call starts does not interrupt it, and Python runs the handler only when the call returns.
def wait_for_signal():
    for _ in range(600):
        time.sleep(0.1)
class Waiting(unittest.TestCase):
    def test_first(self):
        print(nginx.process.pid, *nginx.workers(), flush=True)
        wait_for_signal()
    def test_second(self):
        wait_for_signal()
unittest.main()
"""

# memcheck.py with two test files of its own, one after the other.
MEMCHECK = """
import signal, sys
from pathlib import Path
sys.path.insert(0, {tools!r})
import memcheck
signal.signal(signal.SIGINT, signal.default_int_handler)
memcheck.TESTS = Path({root!r})
memcheck.CHECKED = {{"first": [[]], "second": [[]]}}
memcheck.main("valgrind")
"""
STARTED = """
import time, unittest
class Started(unittest.TestCase):
    def test_wait(self):
        open(__file__ + ".started", "w").close()
        time.sleep({seconds})
if __name__ == "__main__":
    unittest.main()
"""


@contextlib.contextmanager
def killed_at_end(process):
    """Popen's own context waits without a limit; this one first kills the group that the
    process leads, so that a wait that timed out ends the test."""
    with process:
        try:
            yield
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.root = str(web_root({"page.html": b"page"}, self.addCleanup))

    def watch(self, pid):
        """A handle on the process, which no later process with the same ID can take over."""
        handle = os.pidfd_open(pid)

        def end():
            if not self.ended(handle, 0):
                signal.pidfd_send_signal(handle, signal.SIGKILL)
            os.close(handle)

        self.addCleanup(end)
        return handle

    def ended(self, handle, seconds=5):
        """Whether the process is gone or a zombie."""
        return bool(select.select([handle], [], [], seconds)[0])

    def start(self):
        nginx = Nginx("", self.root)
        handles = [self.watch(pid) for pid in (nginx.process.pid, *nginx.workers())]
        # After watch(): cleanups run last first, and watch() kills what still runs.
        self.addCleanup(nginx.stop)
        self.assertEqual(len(handles), 2)
        return nginx, handles

    def assert_all_ended(self, handles):
        self.assertEqual([self.ended(handle) for handle in handles], [True] * len(handles))

    def test_nginx_has_its_own_group(self):
        nginx, _ = self.start()
        self.assertEqual(os.getpgid(nginx.process.pid), nginx.process.pid)
        self.assertEqual([os.getpgid(pid) for pid in nginx.workers()], [nginx.process.pid])

    def test_stop_is_graceful(self):
        nginx, handles = self.start()
        with mock.patch("shutil.rmtree"):
            nginx.stop()
        # nginx ended by itself; SIGKILL would show as a negative status.
        self.assertEqual(nginx.process.returncode, 0)
        self.assertIn("signal 15 (SIGTERM) received", nginx.log.read_text(errors="replace"))
        self.assert_all_ended(handles)

    def test_stop_waits_for_a_slow_worker(self):
        """Longer than nginx's own limit after a SIGTERM to the master, about 1.5 seconds."""
        nginx, handles = self.start()
        signal.pidfd_send_signal(handles[1], signal.SIGSTOP)
        resume = threading.Timer(3, signal.pidfd_send_signal, (handles[1], signal.SIGCONT))
        resume.start()
        self.addCleanup(resume.join)
        nginx.stop()
        self.assertEqual(nginx.process.returncode, 0)
        self.assert_all_ended(handles)

    def test_stop_lets_a_busy_worker_see_what_its_clients_closed(self):
        """Otherwise Valgrind reports the memory of those connections as lost."""
        # It fills the sockets of a client that does not read, which takes a while.
        noise = random.Random(1).randbytes(6 << 20).hex().encode()
        root = web_root({"page.html": b"page", "large.html": noise}, self.addCleanup)
        nginx = Nginx("gzip on; gzip_comp_level 9;", root)
        worker = self.watch(nginx.worker())
        # After watch(), as in start().
        self.addCleanup(nginx.stop)
        address = ("127.0.0.1", nginx.port)
        with (
            socket.create_connection(address, 5) as idle,
            socket.create_connection(address, 5) as busy,
        ):
            idle.sendall(b"GET /page.html HTTP/1.1\r\nHost: test\r\n\r\n")
            self.assertIn(b"200 OK", idle.recv(4096))
            busy.sendall(b"GET /large.html HTTP/1.1\r\nHost: t\r\nAccept-Encoding: gzip\r\n\r\n")
            wait_for(lambda: "compressor created" in nginx.log_text(), "the compressor")
            signal.pidfd_send_signal(worker, signal.SIGSTOP)
        resume = threading.Timer(0.5, signal.pidfd_send_signal, (worker, signal.SIGCONT))
        resume.start()
        self.addCleanup(resume.join)
        with mock.patch("shutil.rmtree"):
            nginx.stop()
        self.addCleanup(shutil.rmtree, nginx.work)
        # What nginx writes, or Angie.
        closed = "closed keepalive connection|client closed connection while keepalive"
        self.assertRegex(nginx.log_text(), closed)

    def test_stop_leaves_time_to_end_for_a_worker_that_stays_busy(self):
        nginx, handles = self.start()
        with (
            mock.patch.object(nginx, "_at_rest", return_value=False),
            mock.patch.object(harness, "STOP_SECONDS", 4),
        ):
            nginx.stop()
        self.assertEqual(nginx.process.returncode, 0)
        self.assert_all_ended(handles)

    def test_start_leaves_the_server_with_the_same_port_alone(self):
        """Another test can take the port between free_port() and nginx's own bind()."""
        first, _ = self.start()
        line = "client closed connection while waiting for request"
        before = first.log_text().count(line)
        ports = [first.port]
        with mock.patch.object(harness, "free_port", lambda: ports.pop() if ports else free_port()):
            second = Nginx("", self.root, self.addCleanup)
        self.assertFalse(ports, "nginx started on the port of the other one")
        self.assertNotEqual(second.port, first.port)
        self.assertEqual(first.log_text().count(line), before)

    def test_stop_kills_the_workers_of_a_paused_master(self):
        nginx, handles = self.start()
        os.kill(nginx.process.pid, signal.SIGSTOP)
        with (
            mock.patch.object(harness, "STOP_SECONDS", 0.5),
            self.assertRaisesRegex(AssertionError, "did not stop cleanly: status -9"),
        ):
            nginx.stop()
        self.assertEqual(nginx.process.returncode, -signal.SIGKILL)
        self.assert_all_ended(handles)

    def test_stop_kills_the_workers_of_a_dead_master(self):
        nginx, handles = self.start()
        signal.pidfd_send_signal(handles[0], signal.SIGKILL)
        self.assertTrue(self.ended(handles[0]))
        with self.assertRaisesRegex(AssertionError, "did not stop cleanly: status -9"):
            nginx.stop()
        self.assert_all_ended(handles)

    def test_stop_signals_nothing_after_the_master_was_reaped(self):
        nginx, _ = self.start()
        nginx.stop()
        with mock.patch("os.kill") as kill, mock.patch("os.killpg") as killpg:
            nginx.stop()
        kill.assert_not_called()
        killpg.assert_not_called()

    def test_start_timeout_kills_the_workers_of_a_paused_master(self):
        handles, paused = [], set()
        clock = harness.time
        passed = [0]

        def pause_instead(nginx):
            """Pauses the master once it has a worker, and never reports that worker."""
            children = nginx.workers()
            if children and nginx.process.pid not in paused:
                paused.add(nginx.process.pid)
                handles.extend(self.watch(pid) for pid in (nginx.process.pid, *children))
                os.kill(nginx.process.pid, signal.SIGSTOP)
                # The limit of this attempt runs out now, however long the start took.
                # START_SECONDS stays as it is: it ends the wait if no worker comes.
                passed[0] += harness.START_SECONDS

        later = SimpleNamespace(monotonic=lambda: clock.monotonic() + passed[0], sleep=clock.sleep)
        with (
            mock.patch.object(harness, "time", later),
            mock.patch.object(Nginx, "worker", pause_instead),
            self.assertRaisesRegex(RuntimeError, "nginx did not start"),
        ):
            Nginx("", self.root)
        self.assertTrue(handles, "no attempt got a worker")
        self.assert_all_ended(handles)

    def check_signalled_test_run(self, number, pause=False):
        holder = subprocess.Popen(
            [sys.executable, "-c", HOLDER.format(root=self.root)],
            cwd=Path(__file__).parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        with killed_at_end(holder):
            handles = [self.watch(int(pid)) for pid in holder.stdout.readline().split()]
            self.assertEqual(len(handles), 2)
            if pause:
                signal.pidfd_send_signal(handles[0], signal.SIGSTOP)
            # The whole group, as a terminal does.
            os.killpg(holder.pid, number)
            holder.wait(15 if pause else 20)
        self.assert_all_ended(handles)

    def test_ctrl_c_stops_nginx(self):
        self.check_signalled_test_run(signal.SIGINT)

    def test_sigterm_stops_nginx(self):
        self.check_signalled_test_run(signal.SIGTERM)

    def test_sigterm_ends_a_paused_master_in_time(self):
        """Within what ci/run.sh gives a part, although STOP_SECONDS is longer."""
        self.check_signalled_test_run(signal.SIGTERM, pause=True)


# A test run that claims the only port there is, says which, and waits to be killed.
CLAIMANT = """
import time, harness
harness.PORTS = range({port}, {port} + 1)
print(harness.free_port(), flush=True)
time.sleep(60)
"""


def claimed(port):
    """Whether some process has the claim on the port."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        try:
            sock.bind(f"\0autocompress-test-port-{port}")
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            return True
    return False


class Ports(unittest.TestCase):
    def only_port(self):
        """Makes a port that was just free the only one that free_port() can give."""
        port = free_port()
        # Not held by this test yet.
        if claim := getattr(harness, "_claims", {}).pop(port, None):
            claim.close()
        patch = mock.patch.object(harness, "PORTS", range(port, port + 1), create=True)
        patch.start()
        self.addCleanup(patch.stop)
        return port

    def claimant(self, port):
        process = subprocess.Popen(
            [sys.executable, "-c", CLAIMANT.format(port=port)],
            cwd=Path(__file__).parent,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        self.enterContext(killed_at_end(process))
        return process

    def test_outside_the_ephemeral_range(self):
        text = Path("/proc/sys/net/ipv4/ip_local_port_range").read_text()
        low, high = map(int, text.split())
        if harness.PORTS == range(10000, 65536):
            self.skipTest("the kernel gives out nearly every port")
        for _ in range(20):
            self.assertNotIn(free_port(), range(low, high + 1))

    def test_pool_for_each_kernel_range(self):
        for text, ports in (
            ("32768\t60999\n", range(10000, 32768)),
            ("1024\t4999\n", range(10000, 65536)),
            ("10500\t60999\n", range(61000, 65536)),
            ("1024\t65535\n", range(10000, 65536)),
        ):
            with self.subTest(text), mock.patch.object(Path, "read_text", return_value=text):
                self.assertEqual(harness._ports(), ports)

    def test_one_process_at_a_time(self):
        port = self.only_port()
        first = self.claimant(port)
        self.assertEqual(first.stdout.readline(), b"%d\n" % port)
        second = self.claimant(port)
        self.assertEqual(second.stdout.readline(), b"", "both processes got the port")
        self.assertIn(b"no free port", second.stderr.read())
        with self.assertRaisesRegex(RuntimeError, "no free port"):
            free_port()
        first.kill()
        first.wait(10)
        self.assertEqual(free_port(), port)

    def test_no_port_that_has_a_server(self):
        for address in ("127.0.0.1", "0.0.0.0"):
            with self.subTest(address):
                port = self.only_port()
                with (
                    socket.create_server((address, port)),
                    self.assertRaisesRegex(RuntimeError, "no free port"),
                ):
                    free_port()
                self.assertFalse(claimed(port))

    def test_claim_lasts_as_long_as_the_server(self):
        nginx = Nginx("", web_root({}, self.addCleanup))
        self.addCleanup(nginx.stop)
        self.assertTrue(claimed(nginx.port))
        nginx.stop()
        self.assertFalse(claimed(nginx.port))


class ErrorLog(unittest.TestCase):
    """stop() fails on what a client cannot see; without the check these pass."""

    def setUp(self):
        self.nginx = Nginx("", web_root({"page.html": b"page"}, self.addCleanup))
        self.addCleanup(self.nginx.stop)

    def write(self, *lines):
        with self.nginx.log.open("a") as log:
            log.writelines(f"{line}\n" for line in lines)

    def assert_stop_fails(self, text):
        with self.assertRaisesRegex(AssertionError, text):
            self.nginx.stop()
        self.assertIsNotNone(self.nginx.process.returncode)
        self.assertFalse(self.nginx.work.exists())

    # Each line has only its own marker, so that each case needs that one.
    def test_exit_on_signal(self):
        self.write("[notice] 1#1: worker process 2 exited on signal 11")
        self.assert_stop_fails("exited on signal 11")

    def test_alert(self):
        self.write("[alert] 1#1: open socket #3 left in connection 2")
        self.assert_stop_fails("left in connection")

    def test_panic(self):
        self.write("[error] 1#1: *1 autocompress: panic in the body filter, request ended")
        self.assert_stop_fails("panic in the body filter")

    def test_crashed_worker(self):
        os.kill(self.nginx.worker(), signal.SIGABRT)
        wait_for(lambda: "exited on signal" in self.nginx.log_text(), "the master's alert")
        self.assert_stop_fails("exited on signal 6")

    def test_expected_line(self):
        self.nginx.expect_log("autocompress: panic in the body filter")
        self.write("[error] 1#1: *1 autocompress: panic in the body filter, request ended")
        self.nginx.stop()

    def test_expected_line_hides_no_other(self):
        self.nginx.expect_log("autocompress: panic in the body filter")
        self.write(
            "[error] 1#1: *1 autocompress: panic in the body filter, request ended",
            "[error] 1#1: *2 autocompress: panic in the header filter, request ended",
        )
        with self.assertRaises(AssertionError) as failed:
            self.nginx.stop()
        self.assertIn("header filter", str(failed.exception))
        self.assertNotIn("body filter", str(failed.exception))

    def test_marker_is_no_expected_line(self):
        for text in ("", "[alert]", "panic", "exited on signal"):
            with self.subTest(text), self.assertRaisesRegex(ValueError, "does not name one line"):
                self.nginx.expect_log(text)

    def test_failed_test_shows_its_own_failure_too(self):
        """unittest has no exception on its way in a cleanup: it reports both."""
        nginx, write = self.nginx, self.write

        class Failing(unittest.TestCase):
            def runTest(self):
                self.addCleanup(nginx.stop)
                write("[alert] 1#1: something")
                self.fail("its own failure")

        result = unittest.TestResult()
        Failing().run(result)
        self.assertEqual(result.errors, [])
        own, stop = [text for _, text in result.failures]
        self.assertIn("its own failure", own)
        self.assertIn("[alert] 1#1: something", stop)

    def test_exception_on_its_way_stays(self):
        self.write("[alert] 1#1: something")
        stderr = io.StringIO()
        with (
            contextlib.redirect_stderr(stderr),
            self.assertRaisesRegex(KeyboardInterrupt, "first"),
        ):
            try:
                raise KeyboardInterrupt("first")
            finally:
                self.nginx.stop()
        self.assertIn("[alert] 1#1: something", stderr.getvalue())
        self.assertFalse(self.nginx.work.exists())


class Framing(unittest.TestCase):
    """What the benchmark's client accepts, served by a plain socket."""

    PAGE = b"an ordinary page " * 10
    PACKED = gzip.compress(PAGE, mtime=0)
    HEAD = b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nTransfer-Encoding: chunked\r\n\r\n"
    CHUNK = b"%x\r\n%b" % (len(PACKED), PACKED)

    def get(self, wire):
        """Requests the page once from a server that answers with these bytes and closes."""
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        listener.settimeout(10)

        def answer():
            with listener.accept()[0] as peer:
                peer.recv(4096)
                peer.sendall(wire)

        thread = threading.Thread(target=answer)
        thread.start()
        self.addCleanup(thread.join)
        server = SimpleNamespace(port=listener.getsockname()[1], worker=lambda: None)
        client = Client(server, {len(self.PAGE): self.PAGE})
        with client.sock, client.stream:
            client.get(len(self.PAGE))

    def test_valid_framing(self):
        self.get(self.HEAD + self.CHUNK + b"\r\n0\r\n\r\n")

    def test_wrong_delimiter(self):
        with self.assertRaisesRegex(AssertionError, "not followed by CRLF"):
            self.get(self.HEAD + self.CHUNK + b"XX0\r\n\r\n")

    def test_missing_final_line(self):
        with self.assertRaisesRegex(AssertionError, "no empty line after the last chunk"):
            self.get(self.HEAD + self.CHUNK + b"\r\n0\r\n")

    def test_wrong_final_line(self):
        with self.assertRaisesRegex(AssertionError, "no empty line after the last chunk"):
            self.get(self.HEAD + self.CHUNK + b"\r\n0\r\nXX\r\n")

    def test_truncated_chunk(self):
        with self.assertRaisesRegex(AssertionError, "truncated chunk"):
            self.get(self.HEAD + self.CHUNK[:-10])


class ChunkedBody(unittest.TestCase):
    """Response.body tells a response that ends too early from one with wrong framing."""

    HEAD = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    WIRE = b"5\r\nhello\r\n10\r\n0123456789abcdef\r\n0\r\n\r\n"

    def body(self, wire):
        return harness.Response(self.HEAD + wire).body

    def test_whole(self):
        self.assertEqual(self.body(self.WIRE), b"hello0123456789abcdef")

    def test_cut_anywhere(self):
        for end in range(len(self.WIRE)):
            with self.subTest(end), self.assertRaisesRegex(AssertionError, "cut short"):
                self.body(self.WIRE[:end])

    def test_cut_says_where(self):
        with self.assertRaisesRegex(AssertionError, "in chunk 2, with 3 of 16 bytes"):
            self.body(b"5\r\nhello\r\n10\r\n012")

    def test_wrong_framing_is_no_cut(self):
        for wire, message in (
            (b"5\r\nhelloXX0\r\n\r\n", "chunk is not followed by CRLF"),
            (b"5\r\nhelloX", "chunk is not followed by CRLF"),
            (b"4\r\nhello\r\n0\r\n\r\n", "chunk is not followed by CRLF"),
            (b"5\r\nhello\r\nwrong", "not a chunk size"),
            (b"+5\r\nhello", "not a chunk size"),
            (b"0x5\r\nhello", "not a chunk size"),
            (b" 5\r\nhello", "not a chunk size"),
            (b"\r\nhello", "not a chunk size"),
            (b"-5\r\nhello\r\n0\r\n\r\n", "negative chunk size"),
            (b"0\r\nX", "data after the last chunk"),
            (b"0\r\n\r\nX", "data after the last chunk"),
        ):
            with self.subTest(wire), self.assertRaisesRegex(AssertionError, message):
                self.body(wire)


class Memcheck(unittest.TestCase):
    def test_ctrl_c_starts_no_other_group(self):
        files = {
            "test_first.py": STARTED.format(seconds=60).encode(),
            "test_second.py": STARTED.format(seconds=0).encode(),
        }
        root = web_root(files, self.addCleanup)
        tools = Path(__file__).parents[1] / "tools"
        run = subprocess.Popen(
            [sys.executable, "-c", MEMCHECK.format(tools=str(tools), root=str(root))],
            env={**os.environ, "CHECK_JOBS": "1", "TMPDIR": str(root), "NGINX_BIN": "/bin/true"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        with killed_at_end(run):
            wait_for((root / "test_first.py.started").exists, "the first group", 20)
            os.killpg(run.pid, signal.SIGINT)
            self.assertNotEqual(run.wait(20), 0)
        self.assertFalse((root / "test_second.py.started").exists())


class FreeMemory(unittest.TestCase):
    """How much memory memcheck.py finds, which sets how many parts run at once."""

    FREE_MIB = staticmethod(
        runpy.run_path(str(Path(__file__).parents[1] / "tools/memcheck.py"))["free_mib"]
    )

    def free(self, group, limits):
        """With 8 GiB free on the host and these limits, in MiB, by cgroup directory."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        proc, top = Path(directory.name, "proc"), Path(directory.name, "cgroup")
        (proc / "self").mkdir(parents=True)
        (proc / "meminfo").write_text("MemTotal: 9999999 kB\nMemAvailable: 8388608 kB\n")
        (proc / "self/cgroup").write_text(f"0::{group}\n")
        for name, limit in limits.items():
            (top / name).mkdir(parents=True, exist_ok=True)
            (top / name / "memory.max").write_text(f"{limit if limit == 'max' else limit << 20}\n")
            (top / name / "memory.current").write_text(f"{100 << 20}\n")
        return self.FREE_MIB(proc, top)

    def test_no_limit(self):
        self.assertEqual(self.free("/a/b", {"a": "max", "a/b": "max"}), 8192)

    def test_lowest_limit_counts(self):
        self.assertEqual(self.free("/a/b", {"a": 1100, "a/b": 2100}), 1000)
        self.assertEqual(self.free("/a/b", {"a": 2100, "a/b": 1100}), 1000)

    def test_container_is_its_own_top(self):
        self.assertEqual(self.free("/", {"": 1100}), 1000)

    def test_container_with_the_path_of_the_host(self):
        self.assertEqual(self.free("/system.slice/docker-1.scope", {"": 1100}), 1000)


class CompareModesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.judge = staticmethod(
            runpy.run_path(str(Path(__file__).with_name("compare-modes.py")))["judge"]
        )

    def verdict(self, *, rps=(100,) * 5, link=100, busy=1):
        results = {
            "auto": {
                "quiet": [{"link": link, "busy": 1}] * 5,
                "full": [{"rps": value, "busy": busy} for value in rps],
            },
            "fixed": {
                "quiet": [{"link": 100, "busy": 1}] * 5,
                "full": [{"rps": 100, "busy": 1}] * 5,
            },
        }
        with contextlib.redirect_stdout(io.StringIO()) as output:
            status = self.judge(results, "auto")
        return status, output.getvalue()

    def test_full_throughput_margin(self):
        for rps, expected, difference in (
            (95, 0, "5.0% worse"),
            (94, 1, "6.0% worse"),
            (106, 0, "6.0% better"),
        ):
            with self.subTest(rps=rps):
                status, output = self.verdict(rps=(rps,) * 5)
                self.assertEqual(status, expected, output)
                self.assertIn(f"requests per second: {difference} than fixed", output)

    def test_quiet_latency_margin(self):
        for link, expected in ((104, 0), (105, 0), (106, 1)):
            with self.subTest(link=link):
                status, output = self.verdict(link=link)
                self.assertEqual(status, expected, output)

    def test_full_inconclusive(self):
        status, output = self.verdict(busy=0.89)
        self.assertEqual(status, 2, output)
        self.assertIn("the worker was only 89% busy", output)

        status, output = self.verdict(rps=(90, 90, 95, 100, 100))
        self.assertEqual(status, 2, output)
        self.assertIn("the rounds differ too much", output)


if __name__ == "__main__":
    unittest.main()
