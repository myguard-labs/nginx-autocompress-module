"""The test harness itself: what it leaves behind, and what it accepts."""

import contextlib
import gzip
import os
import runpy
import select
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
from harness import Nginx, wait_for, web_root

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
        self.addCleanup(nginx.stop)
        handles = [self.watch(pid) for pid in (nginx.process.pid, *nginx.workers())]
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

    def test_stop_kills_the_workers_of_a_paused_master(self):
        nginx, handles = self.start()
        os.kill(nginx.process.pid, signal.SIGSTOP)
        with mock.patch.object(harness, "STOP_SECONDS", 0.5):
            nginx.stop()
        self.assertEqual(nginx.process.returncode, -signal.SIGKILL)
        self.assert_all_ended(handles)

    def test_stop_kills_the_workers_of_a_dead_master(self):
        nginx, handles = self.start()
        signal.pidfd_send_signal(handles[0], signal.SIGKILL)
        self.assertTrue(self.ended(handles[0]))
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

        def pause_instead(nginx):
            """Pauses the master once it has a worker, and never reports that worker."""
            children = nginx.workers()
            if children and nginx.process.pid not in paused:
                paused.add(nginx.process.pid)
                handles.extend(self.watch(pid) for pid in (nginx.process.pid, *children))
                os.kill(nginx.process.pid, signal.SIGSTOP)

        with (
            mock.patch.object(harness, "START_SECONDS", 1),
            mock.patch.object(Nginx, "worker", pause_instead),
            self.assertRaisesRegex(RuntimeError, "nginx did not start"),
        ):
            Nginx("", self.root)
        self.assertTrue(handles, "no attempt got a worker")
        self.assert_all_ended(handles)

    def check_signalled_test_run(self, number):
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
            # The whole group, as a terminal does.
            os.killpg(holder.pid, number)
            holder.wait(20)
        self.assert_all_ended(handles)

    def test_ctrl_c_stops_nginx(self):
        self.check_signalled_test_run(signal.SIGINT)

    def test_sigterm_stops_nginx(self):
        self.check_signalled_test_run(signal.SIGTERM)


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


if __name__ == "__main__":
    unittest.main()
