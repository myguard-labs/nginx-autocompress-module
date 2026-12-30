"""Test servers and a raw HTTP client, standard library only."""

import atexit
import contextlib
import os
import random
import re
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

NGINX_BIN = os.environ["NGINX_BIN"]
MODULE_SO = os.environ["MODULE_SO"]

# Quotes start at argument boundaries. Quoted arguments, comments and braced variables
# can contain directive-like text. A closing brace inside an argument is literal.
CONFIG_TOKEN = re.compile(
    r"""(?P<comment>\#[^\r\n]*) | (?P<delimiter>[;{}]) |
    (?P<word>"[^"\\]*(?:\\.[^"\\]*)*" | '[^'\\]*(?:\\.[^'\\]*)*' |
        (?!["'])(?:\\.|\$\{\w+\}|[^\s;{\\])+)""",
    re.VERBOSE | re.DOTALL,
)


def module_for(config):
    """The module that is for people, or the one with the directive autocompress_test, which
    ci/tools/env.sh builds next to it, for a configuration that has that."""
    directive = True
    for token in CONFIG_TOKEN.finditer(config):
        if token.lastgroup == "comment":
            continue
        if directive and token[0] in (
            "autocompress_test",
            '"autocompress_test"',
            "'autocompress_test'",
        ):
            module = Path(MODULE_SO)
            return module.parent / "testing" / module.name
        directive = token.lastgroup == "delimiter"
    return MODULE_SO


# A broken filter can send without end. The tests must fail then, not use up the
# machine's memory: no response, packed or unpacked, may be larger than this.
MAX_RESPONSE = 64 << 20

# The backstop for everything else, per process; nginx inherits it.
MAX_MEMORY = 2 << 30
if "ASAN_OPTIONS" not in os.environ:
    # AddressSanitizer reserves terabytes of address space.
    resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY, MAX_MEMORY))

GZIP = {"Accept-Encoding": "gzip"}

# How long nginx may take to get a worker and answer; Valgrind runs use the same code.
START_SECONDS = 60

# How long the master may take to stop before its process group is killed, which fails the
# test. Long, so that a slow host or Valgrind's leak check is not taken for a hang.
STOP_SECONDS = 60
# The same when Python exits, after an interrupted run: ci/run.sh kills a part that still
# runs 15 seconds after SIGTERM, and nginx would be left behind then.
EXIT_SECONDS = 10

# A crash or a fault that a client cannot see, for example after the response is out.
# stop() fails when the error log has a line with one of these.
BAD_LOG = ("exited on signal", "[alert]", "autocompress: panic")

# A finally or atexit handler only runs if SIGTERM ends Python the normal way. As a
# KeyboardInterrupt, because unittest catches SystemExit in a test and goes on.
signal.signal(signal.SIGTERM, signal.default_int_handler)


def _ports():
    """The larger part above port 9999 that the kernel never gives out by itself: an
    outgoing connection or a bind to port 0 cannot take a port from there. A host that
    gives out nearly all of them leaves every one from 10000 on."""
    low, high = map(int, Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split())
    ports = max(range(10000, low), range(max(high + 1, 10000), 65536), key=len)
    return ports if len(ports) >= 1000 else range(10000, 65536)


PORTS = _ports()
# The claims of this process, by port.
_claims = {}


def free_port():
    """A port that no other test gets while this process holds its claim: a name in the
    abstract socket namespace, which has the same scope as the ports, the network
    namespace, for all users, and ends with the process. The bind sees a server without
    a claim, on the loopback address or on all.

    The port is free for TCP and for UDP, which QUIC takes.

    nginx that does not start on its port ends with its memory not freed, which Valgrind
    reports as lost."""
    for port in random.SystemRandom().sample(PORTS, len(PORTS)):
        claim = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            claim.bind(f"\0autocompress-test-port-{port}")
            with socket.socket() as sock, socket.socket(type=socket.SOCK_DGRAM) as udp:
                sock.bind(("0.0.0.0", port))
                udp.bind(("0.0.0.0", port))
        except OSError:
            claim.close()
            continue
        _claims[port] = claim
        return port
    raise RuntimeError(f"no free port in {PORTS}")


def web_root(files, add_cleanup):
    """A temporary directory with these files, for as long as the test needs it."""
    root = Path(tempfile.mkdtemp(prefix="autocompress-root-"))
    add_cleanup(shutil.rmtree, root)
    for name, body in files.items():
        (root / name).write_bytes(body)
    return root


def wait_for(condition, what, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


class Nginx:
    """One nginx with a single worker on a free loopback port.

    add_cleanup takes its stop(); without one, the caller stops it. Without the module's
    own directives the same configuration works without the module; nginx's own gzip then
    does the work. With quic the port also takes QUIC, on UDP.
    """

    def __init__(self, http, root, add_cleanup=None, module=True, listen="", outer="", quic=False):
        self.quic = quic
        self.work = Path(tempfile.mkdtemp(prefix="autocompress-test-"))
        self.log = self.work / "error.log"
        self.process = None
        self.claim = None
        self.expected_log = []
        atexit.register(self.stop, EXIT_SECONDS)
        for _ in range(5):
            self.port = free_port()
            if self._start(http, root, module, listen, outer):
                # Until stop(); those of other ports and failed starts until the end.
                self.claim = _claims.pop(self.port, None)
                if add_cleanup:
                    add_cleanup(self.stop)
                return
        raise RuntimeError(f"nginx did not start:\n{self.log_text()}")

    def _config(self, http, root, module, listen, outer):
        """The text of nginx.conf. It must have the port, the log and "daemon off"."""
        temp = "".join(
            f"{name}_temp_path {self.work}/{name};\n"
            for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
        )
        directives = "\n".join((outer, http))
        return f"""{f"load_module {module_for(directives)};" if module else ""}
daemon off;
{"user root;" if os.geteuid() == 0 else ""}
worker_processes 1;
pid {self.work}/nginx.pid;
error_log {self.log} debug;
events {{}}
http {{
    access_log off;
    {temp}
    types {{ text/html html; text/plain txt; application/octet-stream bin; }}
    default_type text/html;
    root {root};
    {outer}
    server {{
        listen 127.0.0.1:{self.port} {listen};
        {f"listen 127.0.0.1:{self.port} quic;" if self.quic else ""}
        {http}
    }}
}}
"""

    def _start(self, *config):
        path = self.work / "nginx.conf"
        path.write_text(self._config(*config))
        self.process = subprocess.Popen(
            [NGINX_BIN, "-p", self.work, "-c", path, "-e", self.log],
            # In CI NGINX names the server to test. nginx reads it as a list of sockets to take over.
            env={name: value for name, value in os.environ.items() if name != "NGINX"},
            stderr=subprocess.DEVNULL,
            # A group of its own, so that the workers can be killed with the master.
            # A Ctrl-C does not reach it then: atexit stops it.
            start_new_session=True,
        )
        deadline = time.monotonic() + START_SECONDS
        # A master that ended, or never gets a worker: the caller tries another port.
        while not self._exited() and time.monotonic() <= deadline:
            try:
                if self._listens() and self._probe(deadline) and self.worker():
                    return True
            except OSError:
                pass
            time.sleep(0.02)
        self._kill()
        return False

    def _listens(self):
        """Whether the port is this nginx's: it writes its pid file once it has bound that.
        Until then the port can be that of another test, which took it after free_port(). A
        probe would leave a line in that server's log, and nginx tries to bind for seconds."""
        return (self.work / "nginx.pid").read_text().strip() == str(self.process.pid)

    def _probe(self, deadline):
        """Opens a connection, sends nothing, and waits until nginx has closed it.

        The port answers before the worker exists. A server that is stopped with the
        connection still open leaves its memory behind, which Valgrind reports as lost.
        """
        with socket.create_connection(("127.0.0.1", self.port), 1) as sock:
            sock.shutdown(socket.SHUT_WR)
            # Short, so that a master that ended or the deadline is seen.
            sock.settimeout(0.1)
            while not self._exited() and time.monotonic() <= deadline:
                try:
                    return sock.recv(1) == b""
                except TimeoutError:
                    pass
        return False

    def _exited(self):
        """Whether the master has ended. It is not reaped: until then its group ID is ours."""
        if self.process.returncode is not None:
            return True
        options = os.WEXITED | os.WNOHANG | os.WNOWAIT
        return os.waitid(os.P_PID, self.process.pid, options) is not None

    def _kill(self):
        """Kills what is left of nginx's process group and reaps the master."""
        # After the reaping, the group ID can belong to someone else.
        if self.process.returncode is None:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait()

    def workers(self):
        """The process IDs of the workers, more than one during a reload."""
        children = Path(f"/proc/{self.process.pid}/task/{self.process.pid}/children")
        return [int(pid) for pid in children.read_text().split()]

    def worker(self):
        """The process ID of the first worker, or None."""
        return next(iter(self.workers()), None)

    def log_text(self):
        return self.log.read_text(errors="replace") if self.log.exists() else ""

    def module_log(self, start=0):
        """This module's log messages, from the given message on."""
        return re.findall(
            r"autocompress: ([^\n]*?)(?:,? (?:while|client:)[^\n]*)?\n", self.log_text()
        )[start:]

    def output_buffers(self, start=0):
        """The sizes of the output buffers allocated since then, in order."""
        log = "\n".join(self.module_log(start))
        return [int(size) for size in re.findall(r"output buffer \d+, (\d+) bytes", log)]

    def expect_log(self, text):
        """Lets stop() accept the error log lines with this text, which a test provokes."""
        # A part of a marker would accept every line with that marker.
        if any(text in marker for marker in BAD_LOG):
            raise ValueError(f"{text!r} does not name one line")
        self.expected_log.append(text)

    def _bad_log_lines(self):
        if not self.log.exists():
            return []
        with self.log.open(errors="replace") as log:
            return [
                line.rstrip("\n")
                for line in log
                if any(marker in line for marker in BAD_LOG)
                and not any(text in line for text in self.expected_log)
            ]

    def _at_rest(self):
        """Whether every worker waits for events: it has seen all that its clients did."""
        for pid in self.workers():
            # One that has just ended.
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                stat = Path(f"/proc/{pid}/stat").read_text()
                if stat.rpartition(")")[2].split()[0] != "S":
                    return False
        return True

    def stop(self, seconds=None):
        """Stops nginx and removes its directory, then fails if it did not stop cleanly
        or its error log has a bad line. While another exception is on its way, that is
        only printed, so that it does not take the other's place."""
        problems = []
        # A reaped master was already looked at.
        if self.process and self.process.returncode is None:
            if not self._exited():
                seconds = STOP_SECONDS if seconds is None else seconds
                deadline = time.monotonic() + seconds
                # A busy worker ends at a SIGTERM without a look at what is new. It leaves the
                # memory of a connection behind then that its client has closed already. One
                # that stays busy still gets half of the time to end.
                busy_until = deadline - seconds / 2
                while not (self._exited() or self._at_rest()) and time.monotonic() < busy_until:
                    time.sleep(0.02)
                # After a SIGTERM to the master, that kills a worker which needs more than 1.5
                # seconds to end, as a leak check on a busy host can. After a SIGQUIT it does
                # not. The workers still get a SIGTERM, and first, so that they do not wait for
                # connections. If the master starts another worker then, the SIGQUIT ends it.
                for pid in self.workers():
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGTERM)
                # Not send_signal(): that reaps a master which has just ended.
                os.kill(self.process.pid, signal.SIGQUIT)
                while not self._exited() and time.monotonic() < deadline:
                    time.sleep(0.02)
            self._kill()
            # Not 0 after a crash, and when it had to be killed here.
            if self.process.returncode:
                problems.append(f"nginx did not stop cleanly: status {self.process.returncode}")
        if self.claim:
            self.claim.close()
        try:
            problems += self._bad_log_lines()
        finally:
            shutil.rmtree(self.work, ignore_errors=True)
        if problems:
            message = "\n".join([f"nginx in {self.work} failed:", *problems[:20]])
            if sys.exc_info()[1] is None:
                raise AssertionError(message)
            print(message, file=sys.stderr)


class Upstream(ThreadingHTTPServer):
    """An origin whose answers are plain functions of the request handler."""

    daemon_threads = True

    def __init__(self, routes, add_cleanup):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                name, _, self.argument = self.path.strip("/").partition("/")
                try:
                    routes[name](self)
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True

            def start(self, status=200, headers=()):
                self.send_response(status)
                for name, value in {"Content-Type": "text/html", **dict(headers)}.items():
                    self.send_header(name, value)
                self.end_headers()

            def reply(self, body, headers=(), status=200):
                """A whole reply with its length. The length comes after the other
                headers, or where they have "Content-Length": None."""
                headers = dict(headers)
                headers["Content-Length"] = str(len(body))
                self.start(status, headers)
                self.wfile.write(body)

            def chunks(self, pieces):
                """A whole chunked reply, each piece in a chunk of its own."""
                self.start_chunked()
                for piece in pieces:
                    self.chunk(piece)
                self.chunk(b"")

            def start_chunked(self):
                self.start(headers={"Transfer-Encoding": "chunked"})

            def chunk(self, data):
                self.wfile.write(b"%x\r\n%b\r\n" % (len(data), data))

            def log_message(self, *_):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        self.port = self.server_address[1]
        threading.Thread(target=self.serve_forever, daemon=True).start()
        add_cleanup(self.stop)

    def stop(self):
        self.shutdown()
        self.server_close()


class Flushes:
    """A route that sends a piece only after the client has decoded the one before,
    which the client says with decoded.release()."""

    def __init__(self, noise, patience):
        self.pieces = [noise[:size] for size in (1, 5000, 8192, 1, 60000, 100)]
        self.patience = patience
        self.decoded = threading.Semaphore(0)

    def __call__(self, request):
        request.start_chunked()
        for piece in self.pieces:
            request.chunk(piece)
            if not self.decoded.acquire(timeout=self.patience):
                request.close_connection = True
                return
        request.chunk(b"")


class Response:
    def __init__(self, raw):
        self.raw = raw
        head, separator, self.wire = raw.partition(b"\r\n\r\n")
        if not separator:
            raise AssertionError(f"no complete response head: {raw[:200]!r}")
        status, *lines = head.decode("latin-1").split("\r\n")
        self.status = int(status.split()[1])
        self.headers = {}
        for line in lines:
            name, _, value = line.partition(": ")
            self.headers[name.lower()] = value

    @property
    def body(self):
        """The body without chunked framing, which must be complete."""
        if self.headers.get("transfer-encoding") != "chunked":
            return self.wire
        parts, position = [], 0
        while True:
            line_end = self.wire.find(b"\r\n", position)
            line = self.wire[position : line_end if line_end >= 0 else None]
            if line_end < 0:
                if not re.fullmatch(rb"[0-9A-Fa-f]*\r?", line):
                    raise AssertionError(f"not a chunk size: {line[:200]!r}")
                raise self.cut_short(f"in or before the size of chunk {len(parts) + 1}")
            if re.fullmatch(rb"-[0-9A-Fa-f]+", line):
                raise AssertionError(f"negative chunk size: {line!r}")
            # int() also takes a sign, spaces, "0x" and "_".
            if not re.fullmatch(rb"[0-9A-Fa-f]+", line):
                raise AssertionError(f"not a chunk size: {line[:200]!r}")
            size = int(line, 16)
            position = line_end + 2
            if size == 0:
                rest = self.wire[position:]
                if rest in (b"", b"\r"):
                    raise self.cut_short("after the last chunk, before the final empty line")
                if rest != b"\r\n":
                    raise AssertionError("data after the last chunk")
                return b"".join(parts)
            data = self.wire[position : position + size]
            parts.append(data)
            position += size
            delimiter = self.wire[position : position + 2]
            if delimiter in (b"", b"\r"):
                raise self.cut_short(f"in chunk {len(parts)}, with {len(data)} of {size} bytes")
            if delimiter != b"\r\n":
                raise AssertionError(
                    f"a chunk is not followed by CRLF: chunk {len(parts)}, {delimiter!r}"
                )
            position += 2

    def cut_short(self, where):
        """All framing up to the end is right, but the connection closed too early: look
        for a timeout or a reset, not for wrong bytes."""
        return AssertionError(f"the response was cut short after {len(self.raw)} bytes, {where}")


def gunzip(data):
    """Decompresses exactly one complete gzip member."""
    decoder = zlib.decompressobj(31)
    plain = decoder.decompress(data, MAX_RESPONSE)
    if not decoder.eof or decoder.unused_data:
        raise AssertionError("not exactly one complete gzip member")
    return plain


def unpacks_in_window(data, bits):
    """Whether a client that keeps only the last 2**bits bytes can unpack this member."""
    decoder = zlib.decompressobj(16 + bits)
    try:
        # One byte at a time: zlib can also look back in the output of the same call.
        for start in range(0, len(data), 256):
            piece = data[start : start + 256]
            while decoder.decompress(piece, 1) or decoder.unconsumed_tail:
                piece = decoder.unconsumed_tail
    except zlib.error:
        return False
    if not decoder.eof:
        raise AssertionError("not a complete gzip member")
    return True


def connect(port, path, headers=(), method="GET", version="1.1", receive_buffer=None):
    """Sends a request and returns the socket. The headers are a dict, or pairs if a name
    comes more than once."""
    sock = socket.socket()
    if receive_buffer:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, receive_buffer)
    sock.settimeout(30)
    sock.connect(("127.0.0.1", port))
    pairs = headers.items() if isinstance(headers, dict) else headers
    lines = [f"{method} {path} HTTP/{version}", "Host: test", "Connection: close"]
    lines += [f"{name}: {value}" for name, value in pairs]
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
    return sock


def read_all(sock):
    parts, size = [], 0
    with sock:
        while part := sock.recv(1 << 18):
            parts.append(part)
            size += len(part)
            if size > MAX_RESPONSE:
                raise AssertionError(f"response is larger than {MAX_RESPONSE} bytes")
    return b"".join(parts)


def fetch(port, path, headers=(), **options):
    return Response(read_all(connect(port, path, headers, **options)))
