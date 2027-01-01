"""Worker memory and lifecycle: aborted clients, reload under load, flat memory.

ci/tools/memcheck.py runs the lifecycle part again, checking all memory.
"""

import base64
import contextlib
import gzip
import hashlib
import http.client
import mmap
import os
import random
import re
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import harness
from codings import decoder, unpack
from harness import GZIP, Flushes, Nginx, Upstream, connect, fetch, gunzip, wait_for, web_root

LEVELS = range(1, 10)
SIZES = (100, 8192, 100_000, 1 << 20)
# Hex digits shrink to about half, so large bodies need several buffers.
DATA = random.Random(3).randbytes(SIZES[-1] // 2).hex().encode()
NOISE = random.Random(4).randbytes(4 << 20)
WARMUP, REQUESTS, STEP = 1000, 10_000, 500
# A leaked compressor is over 100 KiB of touched memory, per request.
MAX_GROWTH = 2048  # KiB


# What turns each coding on, at a set level and with gzip_buffers as they are.
CODED = {
    "gzip": "gzip on;",
    "zstd": "autocompress on; autocompress_codings zstd; autocompress_test level=3 gzip_buffers;",
    "br": "autocompress on; autocompress_codings br; autocompress_test level=4 gzip_buffers;",
}
# An output buffer that no machine has the address space for, 1 PiB, so malloc() refuses it
# natively, with AddressSanitizer and under Valgrind.
REFUSED = 1 << 50


# The client is gone; lets the upstream end the response that it holds back.
gone = threading.Event()


def half(request):
    """Sends half of a small body of known length, then waits longer than any test does."""
    request.start(headers={"Content-Length": "1000"})
    request.wfile.write(DATA[:500])
    gone.wait(120)
    request.close_connection = True


def broken(request):
    """Stops in the middle of a chunked body."""
    request.start_chunked()
    request.chunk(DATA[:5000])
    request.close_connection = True


def cut(request):
    """Announces more than it sends."""
    request.start(headers={"Content-Length": "100000"})
    request.wfile.write(DATA[:5000])
    request.close_connection = True


class Held:
    """A route that sends its body once the client has the header, and never ends it."""

    def __init__(self):
        self.header_read = threading.Semaphore(0)

    def __call__(self, request):
        request.start_chunked()
        if self.header_read.acquire(timeout=120):
            request.chunk(NOISE[: 1 << 18])
            # Returns when nginx hangs up.
            request.rfile.read(1)
        request.close_connection = True


class Kept:
    """A route that sends half of its body, and goes on once the test says so. The last two
    parts of the path, "<coding>/<end>", name the response, so that the test wakes only the
    one it reads next: "end" goes on with the rest, "break" and "leave" with a closed
    connection."""

    ENDS = ("end", "break", "leave")

    def __init__(self):
        self.go = {f"{coding}/{end}": threading.Event() for coding in CODED for end in self.ENDS}

    def __call__(self, request):
        request.start_chunked()
        request.chunk(DATA[:5000])
        if self.go[request.argument].wait(120) and request.argument.endswith("/end"):
            request.chunk(DATA[5000:10000])
            request.chunk(b"")
        request.close_connection = True


def preloaded(source, work):
    """Compiles this file into a library for LD_PRELOAD, in this directory."""
    library = (work / source).with_suffix(".so")
    options = "-O1 -Wall -Wextra -Werror -shared -fPIC -Wl,-z,lazy".split()
    compiler = shlex.split(os.environ.get("CC", "cc"))
    path = Path(__file__).with_name(source)
    subprocess.run([*compiler, *options, "-o", library, path], check=True)
    return library


class SlowClock:
    """The clock of a busy host, with slow_clock.c: the module pauses each time that it looks
    how long it has worked. Without it a test only sees a pause if the host is slow."""

    def __init__(self, add_cleanup):
        work = Path(tempfile.mkdtemp(prefix="autocompress-clock-"))
        add_cleanup(shutil.rmtree, work)
        shared = work / "shared"
        shared.write_bytes(bytes(4))
        with shared.open("r+b") as file:
            self.shared = mmap.mmap(file.fileno(), 4)
        add_cleanup(self.shared.close)
        library = preloaded("slow_clock.c", work)
        self.environment = {"LD_PRELOAD": str(library), "SLOW_CLOCK": str(shared)}

    def slow(self, milliseconds=2):
        """How much later each reading is than the last; 0 is a clock that is right."""
        struct.pack_into("I", self.shared, 0, milliseconds)


class Origin:
    """An upstream that sends only what the test tells it to, at that moment. It has a Unix
    socket: what send() has written is in the socket that nginx reads, also while nginx is
    stopped, and up to ROOM bytes fit in there."""

    ROOM = 384 << 10

    def __init__(self, add_cleanup):
        work = Path(tempfile.mkdtemp(prefix="autocompress-origin-"))
        add_cleanup(shutil.rmtree, work)
        self.listener = socket.socket(socket.AF_UNIX)
        add_cleanup(self.listener.close)
        self.listener.settimeout(30)
        self.listener.bind(str(work / "socket"))
        self.listener.listen()
        self.url = f"http://unix:{work}/socket:/"
        self.add_cleanup = add_cleanup
        self.connection = None

    def accept(self):
        """Reads the next request that nginx passes on."""
        self.connection, _ = self.listener.accept()
        self.add_cleanup(self.connection.close)
        self.connection.settimeout(30)
        # The kernel takes less if this is over its limit, which leaves twice of that.
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        request = b""
        while b"\r\n\r\n" not in request:
            part = self.connection.recv(1 << 16)
            assert part, "nginx has closed the connection in its request"
            request += part

    def start(self, body=b"", length=None, headers=()):
        """The header and the start of the body, in one piece. Without a length the body goes
        on until end()."""
        size = "Transfer-Encoding: chunked" if length is None else f"Content-Length: {length}"
        lines = ["HTTP/1.1 200 OK", "Content-Type: text/html", size]
        lines += [f"{name}: {value}" for name, value in dict(headers).items()]
        head = "\r\n".join([*lines, "", ""]).encode()
        self.connection.sendall(head + (self.framed(body) if length is None else body))

    def send(self, body):
        self.connection.sendall(self.framed(body))

    def end(self, body=b""):
        """The rest of the body, and its end."""
        with self.connection:
            self.connection.sendall(self.framed(body) + b"0\r\n\r\n")

    @staticmethod
    def framed(body):
        return b"%x\r\n%b\r\n" % (len(body), body) if body else b""


class PoolFaults:
    """Refuses the module one piece of memory from nginx's pools, with pool_faults.c."""

    FUNCTIONS = (
        *("palloc", "pnalloc", "pcalloc", "pmemalign", "pool_cleanup_add", "create_temp_buf"),
        *("alloc_chain_link", "list_push", "array_push", "chain_add_copy"),
    )
    SHARED = struct.Struct("II32sIII")

    def __init__(self, add_cleanup):
        work = Path(tempfile.mkdtemp(prefix="autocompress-faults-"))
        add_cleanup(shutil.rmtree, work)
        library = preloaded("pool_faults.c", work)
        # The module, which asks for these functions by another name of the same length.
        original = Path(harness.MODULE_SO)
        (work / "testing").mkdir()
        for name in (original.name, f"testing/{original.name}"):
            module = (original.parent / name).read_bytes()
            for function in self.FUNCTIONS:
                module = module.replace(
                    b"\0ngx_%b\0" % function.encode(), b"\0flt_%b\0" % function.encode()
                )
            (work / name).write_bytes(module)
        self.module = str(work / original.name)
        shared = work / "shared"
        shared.write_bytes(bytes(self.SHARED.size))
        with shared.open("r+b") as file:
            self.shared = mmap.mmap(file.fileno(), self.SHARED.size)
        add_cleanup(self.shared.close)
        self.environment = {"LD_PRELOAD": str(library), "POOL_FAULTS": str(shared)}

    def refuse(self, number, again=False):
        """Counts from here on, and refuses this call; 0 is none. With `again` the body filters
        are called once more after an error."""
        self.SHARED.pack_into(self.shared, 0, number, 0, b"", again, 0, 0)

    def refused(self):
        """The function that was refused, or "" if there were not so many calls."""
        return self.SHARED.unpack_from(self.shared)[2].rstrip(b"\0").decode()

    def repeated(self):
        """How often the body filters were called again, and how many of those calls did not
        fail."""
        return self.SHARED.unpack_from(self.shared)[4:]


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

    def taken(self, start=0):
        """How many compressors the responses took since then."""
        log = self.nginx.module_log(start)
        return sum(m.startswith(("compressor created", "compressor reused")) for m in log)

    def returned(self):
        """How often a response that had a compressor has given back all."""
        log = self.nginx.module_log()
        return sum(m.startswith("other responses take") for m in log)

    def settled(self):
        """Whether every compressor is back and no response counts for memory any more. The
        line about that memory is the last one that a response writes."""
        counts = [m for m in self.nginx.module_log() if m.startswith("other responses take")]
        return len(counts) == self.taken() > 0 and counts[-1] == "other responses take 0 bytes"


class Lifecycle(Server):
    def workers(self):
        return set(self.nginx.workers())

    def serve_coded(self, locations, routes, listen="", outer=""):
        """Another server, with these locations for each coding: "{coding}", "{on}" for what
        turns it on, and "{origin}" for the upstream. And a page of each."""
        upstream = Upstream(routes, self.addCleanup)
        root = web_root({"page.html": DATA[: SIZES[2]]}, self.addCleanup)
        page = f"location /{{coding}}/ {{{{ {{on}} alias {root}/; }}}}"
        origin = f"proxy_pass http://127.0.0.1:{upstream.port}/;"
        config = "\n".join(
            text.format(coding=coding, on=on, origin=origin)
            for coding, on in CODED.items()
            for text in (page, *locations)
        )
        self.nginx = Nginx(config, root, self.addCleanup, listen=listen, outer=outer)

    @contextlib.contextmanager
    def stopped(self):
        """The worker does nothing meanwhile, so all that happens is there at once for it."""
        worker = self.nginx.worker()
        os.kill(worker, signal.SIGSTOP)
        try:
            stat = Path(f"/proc/{worker}/stat")
            wait_for(lambda: stat.read_text().rpartition(")")[2].split()[0] == "T", "the stop")
            yield
        finally:
            os.kill(worker, signal.SIGCONT)

    def read_head(self, sock):
        """All up to the end of the header, and what came with it."""
        head = b""
        while b"\r\n\r\n" not in head:
            part = sock.recv(1000)
            self.assertTrue(part, "the connection ended in the header")
            head += part
        return head

    def next_page(self, coding):
        """A whole response, and its end."""
        returned = self.returned()
        response = fetch(self.nginx.port, f"/{coding}/page.html", {"Accept-Encoding": coding})
        self.assertEqual(response.headers["content-encoding"], coding)
        self.assertTrue(unpack(response.body, coding) == DATA[: SIZES[2]])
        wait_for(lambda: self.returned() > returned, "the compressor to come back", 60)

    def next_response(self, coding):
        """The worker goes on: a whole response, after which nothing is left in use."""
        self.next_page(coding)
        wait_for(self.settled, "all memory of the responses to come back", 60)

    def cut_short(self, response, coding):
        """The client must see that this is not the whole body."""
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["content-encoding"], coding)
        self.assertEqual(response.headers["transfer-encoding"], "chunked")
        with self.assertRaisesRegex(AssertionError, "cut short"):
            _ = response.body

    def test_upstream_stops_halfway(self):
        buffering = [
            f"location /{{coding}}/{state}/ {{{{ {{on}} {{origin}} proxy_buffering {state}; }}}}"
            for state in ("on", "off")
        ]
        self.serve_coded(buffering, {"broken": broken, "cut": cut})
        worker = self.nginx.worker()
        for coding in CODED:
            for path in ("on/broken", "on/cut", "off/broken", "off/cut"):
                with self.subTest(coding=coding, path=path):
                    start = len(self.nginx.module_log())
                    accept = {"Accept-Encoding": coding}
                    self.cut_short(fetch(self.nginx.port, f"/{coding}/{path}", accept), coding)
                    wait_for(self.settled, "the compressor and its memory to come back", 60)
                    self.assertEqual(self.taken(start), 1)
                    self.next_response(coding)
        self.assertEqual(self.nginx.worker(), worker)

    def allow_refusals(self):
        """AddressSanitizer ends a process that asks for this much, unless it is told to
        return NULL as malloc() does. It writes a warning then, which ci/tools/memcheck.py
        would count as an error: these go to a directory of this test, which looks at them."""
        options = os.environ.get("ASAN_OPTIONS")
        if options is None:
            return
        reports = tempfile.TemporaryDirectory(prefix="autocompress-asan-")
        self.addCleanup(reports.cleanup)

        def only_refusals():
            warning = f"WARNING: AddressSanitizer failed to allocate {REFUSED:#x} bytes"
            text = "".join(path.read_text() for path in Path(reports.name).iterdir())
            lines = [re.sub(r"^==\d+==", "", line) for line in text.splitlines()]
            self.assertEqual(set(lines), {warning}, text[:6000])

        # Runs after the cleanup that stops nginx.
        self.addCleanup(only_refusals)
        options += f":log_path={reports.name}/log:allocator_may_return_null=1"
        patch = mock.patch.dict(os.environ, ASAN_OPTIONS=options)
        patch.start()
        self.addCleanup(patch.stop)

    def test_output_buffer_is_refused(self):
        """No memory for the first output buffer, before there is a compressor, and for the
        second, in the middle of its stream: the first of several is a small one. nginx
        flushes after each read from the upstream, so one read must overfill that."""
        held = Held()
        self.allow_refusals()
        buffers = [
            f"""location /{{coding}}/{number}/ {{{{
                {{on}} {{origin}} proxy_buffering off; proxy_buffer_size 64k; proxy_buffers 4 64k;
                gzip_buffers {number} {REFUSED >> 20}m;
            }}}}"""
            for number in (1, 2)
        ]
        self.serve_coded(buffers, {"held": held})
        worker = self.nginx.worker()
        for coding in CODED:
            for number, sizes in ((1, []), (2, [8192])):
                with self.subTest(coding=coding, number=number):
                    start, log = len(self.nginx.module_log()), len(self.nginx.log_text())
                    path = f"/{coding}/{number}/held"
                    with connect(self.nginx.port, path, {"Accept-Encoding": coding}) as sock:
                        head = self.read_head(sock)
                        held.header_read.release()
                        response = harness.Response(head + harness.read_all(sock))
                    self.cut_short(response, coding)
                    text = self.nginx.log_text()[log:]
                    self.assertEqual(text.count(f"malloc({REFUSED}) failed"), 1)
                    self.assertEqual(self.nginx.output_buffers(start), sizes)
                    self.assertEqual(self.taken(start), len(sizes))
                    self.next_response(coding)
        self.assertEqual(self.nginx.worker(), worker)

    def test_pool_memory_is_refused(self):
        """Every piece of memory that a response takes from a pool of nginx, one at a time."""
        faults = PoolFaults(self.addCleanup)

        # Set once the client has the header of the response at hand.
        header_read = threading.Event()

        def pieces(request):
            """Sends the header alone and the body in one piece. Whether nginx reads them apart
            otherwise depends on timing, and with it which call a number counts to."""
            read = header_read
            request.close_connection = True
            request.start_chunked()
            if read.wait(60):
                body = (DATA[:5000], DATA[5000:20000], b"")
                request.wfile.write(b"".join(b"%x\r\n%b\r\n" % (len(part), part) for part in body))

        flushed = "location /{coding}/up/ {{ {on} {origin} proxy_buffering off; }}"
        with (
            mock.patch.dict(os.environ, faults.environment),
            mock.patch.object(harness, "MODULE_SO", faults.module),
        ):
            self.serve_coded([flushed], {"pieces": pieces})
        worker = self.nginx.worker()
        # A header that comes alone goes out with an empty buffer, which the module takes too.
        paths = (("page.html", DATA[: SIZES[2]], set()), ("up/pieces", DATA[:20000], {"pcalloc"}))
        for coding in CODED:
            for path, plain, more in paths:
                self.next_response(coding)
                refused = []
                for number in range(1, 200):
                    faults.refuse(number)
                    header_read = threading.Event()
                    sock = connect(
                        self.nginx.port, f"/{coding}/{path}", {"Accept-Encoding": coding}
                    )
                    raw = b""
                    # The header, or the end of a response that got no memory before it.
                    while b"\r\n\r\n" not in raw and (part := sock.recv(1000)):
                        raw += part
                    header_read.set()
                    raw += harness.read_all(sock)
                    name = faults.refused()
                    faults.refuse(0)
                    with self.subTest(coding=coding, path=path, number=number, function=name):
                        if not name:
                            self.assertTrue(unpack(harness.Response(raw).body, coding) == plain)
                        elif raw:
                            self.cut_short(harness.Response(raw), coding)
                        self.next_response(coding)
                    if not name:
                        break
                    refused.append(name)
                # The context, the header, the input, and the output buffers with their links.
                self.assertEqual(refused[:2], ["pool_cleanup_add", "list_push"])
                self.assertEqual(
                    set(refused[2:]),
                    {"chain_add_copy", "create_temp_buf", "alloc_chain_link"} | more,
                )
                self.assertEqual(name, "", "the last request had all of its memory")
        self.assertEqual(self.nginx.worker(), worker)

    def test_client_aborts_in_a_flush(self):
        """The socket takes only a part of what is flushed, and the one buffer holds only a
        part of the rest, so the compressor waits with output when the client leaves."""
        held = Held()
        flushed = """location /{coding}/up/ {{
            {on} {origin} proxy_buffering off; proxy_buffer_size 64k; proxy_buffers 4 64k;
            gzip_buffers 1 1k;
        }}"""
        self.serve_coded([flushed], {"held": held}, listen="sndbuf=4k")
        worker = self.nginx.worker()

        def stuck(sock):
            """Whether nginx's end of the connection has bytes that only go once the client
            reads: timer 4 is the one that asks for room now and then."""
            ends = [f":{port:04X}" for port in (self.nginx.port, sock.getsockname()[1])]
            for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
                _, local, remote, _, queues, timer, *_ = line.split()
                if [local[-5:], remote[-5:]] == ends:
                    return int(queues.partition(":")[0], 16) > 0 and timer.startswith("04:")
            return False

        for coding in CODED:
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                accept = {"Accept-Encoding": coding}
                path = f"/{coding}/up/held"
                with connect(self.nginx.port, path, accept, receive_buffer=4096) as sock:
                    self.read_head(sock)
                    held.header_read.release()
                    wait_for(lambda s=sock: stuck(s), "a full socket", 60)
                    # Much more is to come than both sockets hold.
                    events = self.nginx.module_log(start)
                    self.assertFalse([m for m in events if m.startswith("compressor returned")])
                self.assertEqual(self.taken(start), 1)
                wait_for(self.settled, "the compressor and its memory to come back", 60)
                self.assertEqual(self.nginx.output_buffers(start), [1024])
                self.next_response(coding)
        self.assertEqual(self.nginx.worker(), worker)

    def serve_from_origin(
        self,
        extra="",
        cached=True,
        locations=(),
        listen="",
        br_level=4,
        buffers="16 32k",
        busy="448k",
    ):
        """A location of each coding, for an upstream that the test drives. All that it has sent
        fits in these buffers, so nginx passes it on in one call."""
        clock, origin = SlowClock(self.addCleanup), Origin(self.addCleanup)
        cache = tempfile.mkdtemp(prefix="autocompress-cache-")
        self.addCleanup(shutil.rmtree, cache)
        if cached:
            extra += """ proxy_cache pages; proxy_cache_valid 200 1h; proxy_cache_key $uri;
                add_header X-Cache $upstream_cache_status;"""
        up = f"""location /{{coding}}/up/ {{{{
            {{on}} proxy_pass {origin.url}; proxy_buffer_size 4k; proxy_buffers {buffers};
            proxy_busy_buffers_size {busy}; {extra}
        }}}}"""
        zone = f"proxy_cache_path {cache} keys_zone=pages:1m;"
        br = CODED["br"].replace("level=4", f"level={br_level}")
        with mock.patch.dict(os.environ, clock.environment), mock.patch.dict(CODED, br=br):
            self.serve_coded([up, *locations], {}, listen=listen, outer=zone)
        return clock, origin

    def pauses(self, start):
        """How often the module paused since then."""
        return sum(m.startswith("pause after") for m in self.nginx.module_log(start))

    def at_rest(self):
        """nginx has done all that it can with what it got so far."""
        wait_for(self.nginx._at_rest, "nginx to wait")

    def stored(self, path, coding, plain):
        """The cache has the whole response: nothing asks the upstream for it again. And all
        memory is back at the end."""
        self.at_rest()
        response = fetch(self.nginx.port, path, {"Accept-Encoding": coding})
        self.assertEqual(response.headers["x-cache"], "HIT")
        self.assertTrue(unpack(response.body, coding) == plain)
        wait_for(self.settled, "all memory of the responses to come back")

    def read_most(self, sock, coding, sent):
        """The response, its decoder, and what the client got of these bytes: all but what the
        coding can hold back."""
        response = http.client.HTTPResponse(sock)
        self.addCleanup(response.close)
        response.begin()
        self.assertEqual(response.headers["content-encoding"], coding)
        # zstd packs blocks of 128 KiB, and the end of one that is packed can wait in an output
        # buffer that is not full. The others hold back much less: Brotli at level 3.
        held = 256 << 10 if coding == "zstd" else 128 << 10
        unpacker, plain = decoder(coding), b""
        while len(plain) < sent - held:
            part = response.read1(1 << 16)
            self.assertTrue(part, "the response ended")
            plain += unpacker.decompress(part)
        return response, unpacker, plain

    def read_rest(self, sock):
        """The client takes all that nginx has for it so far. If the socket stayed full, nginx
        would not call the module for more."""
        sock.setblocking(False)

        def empty():
            rest = self.nginx._at_rest()
            try:
                while sock.recv(1 << 20):
                    rest = False
                self.fail("the response ended")
            except BlockingIOError:
                return rest

        wait_for(empty, "nginx to wait, with an empty socket")

    def test_client_leaves_a_response_for_the_cache(self):
        """nginx reads such a response to its end for the cache. The compressor and its memory
        come back when nothing more can go to the client, not only then. Here the module has
        paused when nginx sees that the client has gone."""
        clock, origin = self.serve_from_origin()
        worker = self.nginx.worker()
        first = 2 << 20
        second = first + origin.ROOM - 4096
        for coding in CODED:
            with self.subTest(coding=coding):
                clock.slow(0)
                start = len(self.nginx.module_log())
                path = f"/{coding}/up/page"
                with connect(self.nginx.port, path, {"Accept-Encoding": coding}) as sock:
                    origin.accept()
                    origin.start(NOISE[:first])
                    # Brotli can take 1 MiB before it gives the first output.
                    self.read_head(sock)
                    self.read_rest(sock)
                    self.assertEqual(self.taken(start), 1)
                    self.assertFalse(self.settled())
                    clock.slow()
                    paused = len(self.nginx.module_log())
                    with self.stopped():
                        # nginx sees these in this order. That the client sends no more is the
                        # end of it for nginx. A socket that is closed at both sides could fail
                        # at the first output, before the module pauses.
                        origin.send(NOISE[first:second])
                        sock.shutdown(socket.SHUT_WR)
                    # The upstream does not end its response before this.
                    wait_for(self.settled, "the compressor and its memory to come back", 30)
                self.assertGreater(self.pauses(paused), 0)
                self.next_response(coding)
                origin.end(NOISE[second:])
                self.stored(path, coding, NOISE)
        self.assertEqual(self.nginx.worker(), worker)

    def test_upstream_waits_after_the_client_left(self):
        """The compressor has done all that it can when the client leaves, and the upstream says
        nothing more. No filter is called then."""
        _, origin = self.serve_from_origin()
        worker = self.nginx.worker()
        first = 100 << 10
        for coding in CODED:
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                path = f"/{coding}/up/page"
                with connect(self.nginx.port, path, {"Accept-Encoding": coding}):
                    origin.accept()
                    origin.start(DATA[:first])
                    wait_for(lambda first=start: self.taken(first), "the compressor to run")
                    self.at_rest()
                    self.assertFalse(self.settled())
                # The upstream does not end its response before this.
                wait_for(self.settled, "the compressor and its memory to come back", 30)
                self.next_response(coding)
                origin.end(DATA[first:])
                self.stored(path, coding, DATA)
        self.assertEqual(self.nginx.worker(), worker)

    def test_client_leaves_before_the_body(self):
        """A response counts for memory as soon as it has a header. If the client leaves while the
        upstream has not sent any of the body, no filter is called for it. The upstream can be
        that of a part of a page, and that page the one that is compressed."""
        pages = {
            f"{coding}.html": f'<!--# include virtual="/{coding}/up/part" -->'.encode()
            for coding in CODED
        }
        root = web_root(pages, self.addCleanup)
        page = f"location /{{coding}}/page/ {{{{ {{on}} ssi on; alias {root}/; }}}}"
        # With "gzip on;" alone a response does not count for memory.
        counting = CODED["zstd"].replace("zstd", "gzip")
        with mock.patch.dict(CODED, gzip=counting):
            _, origin = self.serve_from_origin(locations=[page])
        worker = self.nginx.worker()

        def counted(coding):
            """What responses count for, which only one with a compressor writes at its end."""
            self.next_page(coding)
            log = self.nginx.module_log()
            return [m for m in log if m.startswith("other responses take")][-1]

        nothing = "other responses take 0 bytes"
        for coding in CODED:
            for path, upstream in ((f"page/{coding}.html", "part"), ("up/page", "page")):
                with self.subTest(coding=coding, path=path):
                    accept = {"Accept-Encoding": coding}
                    with connect(self.nginx.port, f"/{coding}/{path}", accept):
                        origin.accept()
                        origin.start()
                        self.at_rest()
                        self.assertNotEqual(counted(coding), nothing)
                    wait_for(
                        lambda name=coding: counted(name) == nothing, "the memory to come back", 30
                    )
                    origin.end(DATA)
                    self.stored(f"/{coding}/up/{upstream}", coding, DATA)
        self.assertEqual(self.nginx.worker(), worker)

    def test_upstream_goes_on_after_the_client_left(self):
        """Nothing is compressed any more for a client of which nginx knows that it has gone. The
        first output would fail, but Brotli can take much before it gives any."""
        _, origin = self.serve_from_origin()
        worker = self.nginx.worker()
        first, second = 100 << 10, 356 << 10
        for coding in CODED:
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                path = f"/{coding}/up/page"
                with connect(self.nginx.port, path, {"Accept-Encoding": coding}) as sock:
                    origin.accept()
                    origin.start(NOISE[:first])
                    wait_for(lambda first=start: self.taken(first), "the compressor to run")
                    self.at_rest()
                    with self.stopped():
                        # nginx sees these in this order.
                        sock.close()
                        origin.send(NOISE[first:second])
                # In the call for these bytes, not up to a second later.
                self.at_rest()
                self.assertTrue(self.settled())
                origin.end(NOISE[second : 1 << 20])
                self.stored(path, coding, NOISE[: 1 << 20])
        self.assertEqual(self.nginx.worker(), worker)

    def test_client_stops_reading(self):
        """nginx gives up a client that takes nothing for send_timeout, and only marks the
        connection: it still reads the response for its cache."""
        _, origin = self.serve_from_origin("send_timeout 1s;", listen="sndbuf=4k", br_level=3)
        worker = self.nginx.worker()
        first = origin.ROOM - 4096
        for coding in CODED:
            with self.subTest(coding=coding):
                start, log = len(self.nginx.module_log()), len(self.nginx.log_text())
                path = f"/{coding}/up/page"
                accept = {"Accept-Encoding": coding}
                with connect(self.nginx.port, path, accept, receive_buffer=4096):
                    origin.accept()
                    origin.start(DATA[:first])
                    wait_for(lambda first=start: self.taken(first), "the compressor to run")
                    wait_for(self.settled, "the compressor and its memory to come back", 30)
                self.assertIn("client timed out", self.nginx.log_text()[log:])
                origin.end(DATA[first:])
                self.stored(path, coding, DATA)
        self.assertEqual(self.nginx.worker(), worker)

    def test_upstream_waits_after_a_pause(self):
        """The module pauses in the middle of what the upstream has sent, and nothing more comes.
        The client gets the rest of it all the same, up to what the coding holds back."""
        clock, origin = self.serve_from_origin(br_level=3)
        clock.slow()
        worker = self.nginx.worker()
        first = origin.ROOM - 4096
        for coding in CODED:
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                path = f"/{coding}/up/page"
                with connect(self.nginx.port, path, {"Accept-Encoding": coding}) as sock:
                    origin.accept()
                    with self.stopped():
                        origin.start(DATA[:first])
                    response, unpacker, plain = self.read_most(sock, coding, first)
                    self.assertGreater(self.pauses(start), 0)
                    origin.end(DATA[first:])
                    plain += unpacker.decompress(response.read())
                self.assertTrue(plain == DATA)
                self.assertTrue(unpacker.eof)
                self.stored(path, coding, DATA)
        self.assertEqual(self.nginx.worker(), worker)

    def test_upstream_waits_with_all_buffers_in_use(self):
        """The module pauses with as much as nginx hands out at a time, once or more often: that
        depends on how much it is. nginx takes the buffers back after the last pause, and reads
        what is still in its socket."""
        for busy in range(32, 72, 8):
            clock, origin = self.serve_from_origin(
                cached=False, br_level=3, buffers="16 8k", busy=f"{busy}k"
            )
            clock.slow()
            worker = self.nginx.worker()
            body = DATA[: origin.ROOM - 4096]
            for coding in CODED:
                with self.subTest(coding=coding, busy=busy):
                    start = len(self.nginx.module_log())
                    accept = {"Accept-Encoding": coding}
                    with connect(self.nginx.port, f"/{coding}/up/page", accept) as sock:
                        origin.accept()
                        with self.stopped():
                            origin.start(body, length=len(body))
                        # The upstream leaves the connection open, but this is the whole body.
                        response = harness.Response(harness.read_all(sock))
                    self.assertTrue(unpack(response.body, coding) == body)
                    self.assertGreater(self.pauses(start), 1)
                    wait_for(self.settled, "all memory of the response to come back")
            self.assertEqual(self.nginx.worker(), worker)

    def test_filters_before_it_go_on_after_a_pause(self):
        """nginx unpacks the gzip of the upstream first. Its buffers are all with the module when
        that pauses, and it holds the rest of what the upstream has sent. A response for the
        cache comes from a file, which does not count as a buffer in use."""
        clock, origin = self.serve_from_origin("gunzip on;", br_level=3)
        clock.slow()
        worker = self.nginx.worker()
        packed = gzip.compress(DATA[: 1 << 19], 1)
        first = len(packed) - 1000
        self.assertLess(first, origin.ROOM - 4096)
        sent = len(decoder("gzip").decompress(packed[:first]))
        for coding in ("zstd", "br"):
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                path = f"/{coding}/up/page"
                with connect(self.nginx.port, path, {"Accept-Encoding": coding}) as sock:
                    origin.accept()
                    with self.stopped():
                        origin.start(packed[:first], headers={"Content-Encoding": "gzip"})
                    response, unpacker, plain = self.read_most(sock, coding, sent)
                    self.assertGreater(self.pauses(start), 1)
                    origin.end(packed[first:])
                    plain += unpacker.decompress(response.read())
                self.assertTrue(plain == DATA[: 1 << 19])
                self.assertTrue(unpacker.eof)
                self.stored(path, coding, plain)
        self.assertEqual(self.nginx.worker(), worker)

    def test_page_goes_on_while_a_part_waits(self):
        """The module pauses in the text of a page, and nginx turns to the part after it. The
        client gets the text while the upstream has not answered yet."""
        text = DATA[:600_000]
        pages = {
            f"{coding}.html": text + f'<!--# include virtual="/{coding}/up/part" -->'.encode()
            for coding in CODED
        }
        root = web_root(pages, self.addCleanup)
        # nginx reads the whole page at once.
        page = f"location /{{coding}}/page/ {{{{ {{on}} ssi on; output_buffers 1 1m; alias {root}/; }}}}"
        clock, origin = self.serve_from_origin(cached=False, br_level=3, locations=[page])
        clock.slow()
        worker = self.nginx.worker()
        for coding in CODED:
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                accept = {"Accept-Encoding": coding}
                path = f"/{coding}/page/{coding}.html"
                with connect(self.nginx.port, path, accept) as sock:
                    origin.accept()
                    response, unpacker, plain = self.read_most(sock, coding, len(text))
                    self.assertGreater(self.pauses(start), 0)
                    origin.start(b"the part")
                    origin.end()
                    plain += unpacker.decompress(response.read())
                self.assertTrue(plain == text + b"the part")
                self.assertTrue(unpacker.eof)
                wait_for(self.settled, "all memory of the response to come back")
        self.assertEqual(self.nginx.worker(), worker)

    def test_failure_after_a_pause_ends_the_response(self):
        """The first output finds a client that has gone, which only an error of the socket
        tells: nginx has been told not to look. All of the body is with the module then, so the
        event after a pause is where the error comes. nginx leaves the upstream, which waits."""
        # Brotli holds back all of a body like NOISE while the upstream waits, and then no output
        # finds out.
        clock, origin = self.serve_from_origin(
            "proxy_ignore_client_abort on;", cached=False, br_level=3
        )
        clock.slow()
        worker = self.nginx.worker()
        for coding in CODED:
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                accept = {"Accept-Encoding": coding}
                with connect(self.nginx.port, f"/{coding}/up/page", accept) as sock:
                    origin.accept()
                    with self.stopped():
                        origin.start(DATA[: origin.ROOM - 4096])
                        sock.close()
                self.assertEqual(origin.connection.recv(1), b"")
                self.assertGreater(self.pauses(start), 0)
                self.next_response(coding)
        self.assertEqual(self.nginx.worker(), worker)

    def test_output_fits_exactly(self):
        """A body that just fits in one output buffer, that is a byte longer or shorter, and
        one with the smallest buffers: the module takes 1 KiB for all that are smaller."""
        path, page = "page.html", DATA[:3000]
        self.serve_coded([], {})
        root = web_root({path: page}, self.addCleanup)
        cases = {}
        for coding, on in CODED.items():
            # As long as with these small buffers, but in one piece.
            self.nginx = Nginx(f"{on} gzip_buffers 1 64k;", root, self.addCleanup)
            length = len(fetch(self.nginx.port, f"/{path}", {"Accept-Encoding": coding}).body)
            for size in (1, 1024, length - 1, length, length + 1):
                for number in (1, 2):
                    cases[coding, number, size] = length
        locations = "\n".join(
            f"location /{coding}/{number}/{size}/ {{ {CODED[coding]} alias {root}/; "
            f"gzip_buffers {number} {size}; }}"
            for coding, number, size in cases
        )
        self.nginx = Nginx(locations, root, self.addCleanup)
        for (coding, number, size), length in cases.items():
            with self.subTest(coding=coding, number=number, size=size, length=length):
                start = len(self.nginx.module_log())
                url = f"/{coding}/{number}/{size}/{path}"
                body = fetch(self.nginx.port, url, {"Accept-Encoding": coding}).body
                self.assertEqual(len(body), length)
                self.assertTrue(unpack(body, coding) == page)
                wait_for(self.settled, "all memory of the response to come back", 60)
                buffers = [max(size, 1024)] * (1 if size >= length else number)
                self.assertEqual(self.nginx.output_buffers(start), buffers)

    def test_body_splits_at_a_boundary(self):
        """The first piece ends just before, at or after the end of a buffer. The client has
        all of it before the next one is sent, and all of that before the end."""
        pieces = Flushes(DATA, 120)
        split = """location /{coding}/up/ {{
            {on} {origin} proxy_buffering off; proxy_buffer_size 64k; proxy_buffers 4 64k;
            gzip_buffers 2 4k; gzip_http_version 1.0;
        }}"""
        self.serve_coded([split], {"pieces": pieces})
        sizes = [size + more for size in (1024, 4096, 8192, 32768) for more in (-1, 0, 1)]
        for coding in CODED:
            for size in (1, *sizes):
                with self.subTest(coding=coding, size=size):
                    pieces.pieces = [DATA[:size], DATA[size : 2 * size]]
                    # HTTP/1.0: the body is the bare stream.
                    url, accept = f"/{coding}/up/pieces", {"Accept-Encoding": coding}
                    with connect(self.nginx.port, url, accept, version="1.0") as sock:
                        part = self.read_head(sock).partition(b"\r\n\r\n")[2]
                        stream = decoder(coding)
                        for piece in pieces.pieces:
                            plain = stream.decompress(part) if part else b""
                            while len(plain) < len(piece):
                                part = sock.recv(1 << 16)
                                self.assertTrue(part, "the body ended early")
                                plain += stream.decompress(part)
                            self.assertTrue(plain == piece)
                            self.assertFalse(stream.eof)
                            part = b""
                            pieces.decoded.release()
                        self.assertEqual(stream.decompress(harness.read_all(sock)), b"")
                        self.assertTrue(stream.eof)
                    self.next_response(coding)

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

    def test_reload_with_broken_responses(self):
        """The old worker still has responses that end well, that the upstream breaks off
        and whose client leaves. It gives everything back and exits."""
        kept = Kept()
        held = "location /{coding}/up/ {{ {on} {origin} proxy_buffering off; }}"
        self.serve_coded([held], {"kept": kept})
        old = self.nginx.worker()
        cases = [(coding, end) for coding in CODED for end in Kept.ENDS]
        socks = {}
        for coding, end in cases:
            path, accept = f"/{coding}/up/kept/{coding}/{end}", {"Accept-Encoding": coding}
            socks[coding, end] = connect(self.nginx.port, path, accept)
            self.addCleanup(socks[coding, end].close)
        wait_for(lambda: self.taken() == len(cases), "a compressor for each response", 60)
        self.nginx.process.send_signal(signal.SIGHUP)
        wait_for(lambda: self.workers() - {old}, "the new worker", 60)
        wait_for(lambda: "gracefully shutting down" in self.nginx.log_text(), "the old one", 60)
        self.assertIn(old, self.workers())
        self.assertFalse(
            [m for m in self.nginx.module_log() if m.startswith("compressor returned")]
        )

        for (coding, end), sock in socks.items():
            if end == "leave":
                sock.close()
                continue
            kept.go[f"{coding}/{end}"].set()
            with self.subTest(coding=coding, end=end):
                response = harness.Response(harness.read_all(sock))
                if end == "break":
                    self.cut_short(response, coding)
                else:
                    self.assertTrue(unpack(response.body, coding) == DATA[:10000])
        wait_for(lambda: old not in self.workers(), "the old worker to exit", 60)
        self.assertTrue(self.settled())
        self.assertEqual(self.taken(), len(cases))
        worker = self.nginx.worker()
        for coding in CODED:
            self.next_response(coding)
        self.assertEqual(self.nginx.worker(), worker)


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


class Abandoned(Server):
    """For a client that leaves while the upstream waits. It has the helpers of Lifecycle,
    without its tests."""

    serve_coded = Lifecycle.serve_coded
    serve_from_origin = Lifecycle.serve_from_origin
    at_rest = Lifecycle.at_rest
    read_most = Lifecycle.read_most
    FIRST = Origin.ROOM - 4096

    def free(self):
        """Whether no response holds a compressor or memory. Another response takes one and
        gives it back, and the last line that it writes tells what the others count for."""
        fetch(self.nginx.port, "/gzip/page.html", GZIP)
        return self.settled()

    def idle(self):
        """Longer than the timer that looks at the client, so that it has run."""
        threading.Event().wait(1.5)
        self.at_rest()

    def rest_arrives(self, origin, sock, coding, sent, before=b"", after=b""):
        """The client stays, the upstream waits for a while and then ends: nothing is lost."""
        response, unpacker, plain = self.read_most(sock, coding, len(before) + sent)
        self.idle()
        origin.end(DATA[sent:])
        plain += unpacker.decompress(response.read())
        self.assertTrue(plain == before + DATA + after)
        self.assertTrue(unpacker.eof)


class LostUnbuffered(Abandoned):
    """proxy_buffering off for a response that is also for the cache: nginx notes that the
    client has gone, and calls no filter before the upstream sends more."""

    def test_client_leaves(self):
        _, origin = self.serve_from_origin("proxy_buffering off;", br_level=3)
        worker = self.nginx.worker()
        for coding in CODED:
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                accept = {"Accept-Encoding": coding}
                with connect(self.nginx.port, f"/{coding}/up/page", accept) as sock:
                    origin.accept()
                    origin.start(DATA[: self.FIRST])
                    response, *_ = self.read_most(sock, coding, self.FIRST)
                    self.at_rest()
                    self.assertEqual(self.taken(start), 1)
                    self.assertFalse(self.free())
                    response.close()
                wait_for(self.free, "the compressor and its memory to come back", 30)
                origin.end()
                self.at_rest()
                wait_for(self.free, "nothing to be left in use")
        self.assertEqual(self.nginx.worker(), worker)

    def test_client_stays(self):
        _, origin = self.serve_from_origin("proxy_buffering off;", br_level=3)
        for coding in CODED:
            with self.subTest(coding=coding):
                accept = {"Accept-Encoding": coding}
                with connect(self.nginx.port, f"/{coding}/up/page", accept) as sock:
                    origin.accept()
                    origin.start(DATA[: self.FIRST])
                    self.rest_arrives(origin, sock, coding, self.FIRST)
                wait_for(self.free, "nothing to be left in use")


class LostStored(Abandoned):
    """proxy_store, for which nginx does not watch the client. A reset of an HTTP/2 stream
    still marks the request, and nothing else happens before the upstream sends more."""

    def serve_coded(self, locations, routes, listen="", outer=""):
        Lifecycle.serve_coded(self, locations, routes, listen, f"http2 on;\n{outer}")

    def serve_stored(self):
        store = Path(tempfile.mkdtemp(prefix="autocompress-store-"))
        self.addCleanup(shutil.rmtree, store)
        _, origin = self.serve_from_origin(f"proxy_store {store}$uri;", cached=False, br_level=3)
        return origin, store

    def assert_stored(self, store, coding):
        file = store / coding / "up" / "page"
        wait_for(file.exists, "the stored file")
        self.assertTrue(file.read_bytes() == DATA)
        wait_for(self.free, "nothing to be left in use")

    def test_client_leaves(self):
        from test_http2 import END_HEADERS, END_STREAM, H2, HEADERS, WINDOW_UPDATE, literal

        origin, store = self.serve_stored()
        worker = self.nginx.worker()
        for coding in CODED:
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                # Keep both HTTP/2 windows open while the upstream waits for the reset.
                client = H2(self.nginx.port, window=1 << 20)
                with contextlib.closing(client):
                    client.send(WINDOW_UPDATE, 0, 0, struct.pack("!I", client.window))
                    block = b"\x82\x86" + literal(4, f"/{coding}/up/page")
                    block += literal(1, "test") + literal(16, coding)
                    state = {"body": b"", "window": client.window, "done": False}
                    client.streams[1] = state
                    client.send(HEADERS, END_STREAM | END_HEADERS, 1, block)
                    origin.accept()
                    origin.start(DATA[: self.FIRST])
                    unpacker, plain = decoder(coding), b""
                    while len(plain) < self.FIRST // 4:
                        stream, data = client.next_data()
                        client.grant(stream, len(data))
                        plain += unpacker.decompress(data)
                    self.at_rest()
                    self.assertEqual(self.taken(start), 1)
                    self.assertFalse(self.free())
                    client.reset(1)
                    wait_for(self.free, "the compressor and its memory to come back", 30)
                    origin.end(DATA[self.FIRST :])
                    self.assert_stored(store, coding)
        self.assertEqual(self.nginx.worker(), worker)

    def test_client_stays(self):
        origin, store = self.serve_stored()
        for coding in CODED:
            with self.subTest(coding=coding):
                accept = {"Accept-Encoding": coding}
                with connect(self.nginx.port, f"/{coding}/up/page", accept) as sock:
                    origin.accept()
                    origin.start(DATA[: self.FIRST])
                    self.rest_arrives(origin, sock, coding, self.FIRST)
                self.assert_stored(store, coding)


class LostSubrequest(Abandoned):
    """An included part that is for the cache. The compressor belongs to the page, which has
    no upstream of its own."""

    BEFORE, AFTER = b"before ", b" after"

    def serve_page(self):
        include = '<!--# include virtual="/{coding}/up/page" -->'
        page = f"""location = /{{coding}}/page {{{{
            {{on}} ssi on; default_type text/html;
            return 200 '{self.BEFORE.decode()}{include}{self.AFTER.decode()}';
        }}}}"""
        _, origin = self.serve_from_origin(locations=[page], br_level=3)
        return origin

    def assert_cached(self, coding):
        self.at_rest()
        response = fetch(self.nginx.port, f"/{coding}/up/page", {"Accept-Encoding": coding})
        self.assertEqual(response.headers["x-cache"], "HIT")
        self.assertTrue(unpack(response.body, coding) == DATA)
        wait_for(self.free, "nothing to be left in use")

    def test_client_leaves(self):
        origin = self.serve_page()
        worker = self.nginx.worker()
        for coding in CODED:
            with self.subTest(coding=coding):
                start = len(self.nginx.module_log())
                accept = {"Accept-Encoding": coding}
                with connect(self.nginx.port, f"/{coding}/page", accept) as sock:
                    origin.accept()
                    origin.start(DATA[: self.FIRST])
                    response, *_ = self.read_most(sock, coding, len(self.BEFORE) + self.FIRST)
                    self.at_rest()
                    self.assertEqual(self.taken(start), 1)
                    self.assertFalse(self.free())
                    response.close()
                wait_for(self.free, "the compressor and its memory to come back", 30)
                origin.end(DATA[self.FIRST :])
                self.assert_cached(coding)
        self.assertEqual(self.nginx.worker(), worker)

    def test_client_stays(self):
        origin = self.serve_page()
        for coding in CODED:
            with self.subTest(coding=coding):
                accept = {"Accept-Encoding": coding}
                with connect(self.nginx.port, f"/{coding}/page", accept) as sock:
                    origin.accept()
                    origin.start(DATA[: self.FIRST])
                    self.rest_arrives(origin, sock, coding, self.FIRST, self.BEFORE, self.AFTER)
                self.assert_cached(coding)


class LostUnpacked(Abandoned):
    """A packed response for the cache, which is unpacked for this client: the decoder alone
    for a client that takes no coding, and both stages for one that takes another."""

    ALONE = (("br", None), ("zstd", None))
    BOTH = (("br", "gzip"), ("zstd", "gzip"), ("zstd", "br"))

    def serve_packed(self):
        _, origin = self.serve_from_origin("autocompress_decompress on;", br_level=3)
        return origin

    def ask(self, origin, packing, coding):
        """A request that the upstream answers with the first half of a packed body."""
        from test_decompress import PACK

        packed = PACK[packing](DATA)
        path = f"/{coding or 'gzip'}/up/{packing}"
        accept = {"Accept-Encoding": coding} if coding else {}
        sock = connect(self.nginx.port, path, accept)
        self.addCleanup(sock.close)
        origin.accept()
        origin.start(packed[: len(packed) // 2], headers={"Content-Encoding": packing})
        response = http.client.HTTPResponse(sock)
        self.addCleanup(response.close)
        response.begin()
        self.assertEqual(response.headers["content-encoding"], coding)
        return path, sock, response, packed[len(packed) // 2 :]

    def assert_cached(self, path):
        self.at_rest()
        response = fetch(self.nginx.port, path, {})
        self.assertEqual(response.headers["x-cache"], "HIT")
        self.assertTrue(response.body == DATA)
        wait_for(self.free, "nothing to be left in use")

    def leave(self, cases):
        origin = self.serve_packed()
        worker = self.nginx.worker()
        for packing, coding in cases:
            with self.subTest(packing=packing, coding=coding):
                start = len(self.nginx.module_log())
                path, sock, response, rest = self.ask(origin, packing, coding)
                self.at_rest()
                self.assertEqual(self.taken(start), 1 if coding else 0)
                self.assertFalse(self.free())
                response.close()
                sock.close()
                wait_for(self.free, "the decoder and the compressor to come back", 30)
                origin.end(rest)
                self.assert_cached(path)
        self.assertEqual(self.nginx.worker(), worker)

    def stay(self, cases):
        origin = self.serve_packed()
        for packing, coding in cases:
            with self.subTest(packing=packing, coding=coding):
                path, _, response, rest = self.ask(origin, packing, coding)
                self.idle()
                origin.end(rest)
                body = response.read()
                self.assertTrue((unpack(body, coding) if coding else body) == DATA)
                self.assert_cached(path)

    def test_client_leaves_the_decoder_alone(self):
        self.leave(self.ALONE)

    def test_client_leaves_both_stages(self):
        self.leave(self.BOTH)

    def test_client_stays_with_the_decoder_alone(self):
        self.stay(self.ALONE)

    def test_client_stays_with_both_stages(self):
        self.stay(self.BOTH)


class LostDictionary(Abandoned):
    """Compressors with a dictionary, for a response that is also for the cache. Brotli at level 10
    also counts for memory that it only needs for a moment."""

    BODY = DATA[:16_000]
    DICTIONARY = DATA[4000:24_000]
    # The names of the locations, with the coding and the level of each.
    CASES = {"dcz": ("dcz", 3), "dcb": ("dcb", 5), "dcb10": ("dcb", 10)}

    def serve_dictionary(self):
        root = web_root({"a.dict": self.DICTIONARY}, self.addCleanup)
        file = f"zstd_dcz_dict_file {root}/a.dict; zstd_dcz_assume_secure_transport on;"
        coded = {
            name: f"zstd on; brotli on; zstd_comp_level {level}; brotli_comp_level {level}; {file}"
            for name, (_, level) in self.CASES.items()
        }
        with mock.patch.dict(CODED, coded):
            _, origin = self.serve_from_origin()
        return origin

    def ask(self, origin, name):
        """The connection of a client whose compressor has half of the body."""
        coding, level = self.CASES[name]
        start = len(self.nginx.module_log())
        sock = connect(self.nginx.port, f"/{name}/up/page", self.accept(coding))
        self.addCleanup(sock.close)
        origin.accept()
        origin.start(self.BODY[:8000], length=len(self.BODY))
        wait_for(lambda: self.taken(start), "the compressor to run")
        self.at_rest()
        log = self.nginx.module_log(start)
        self.assertEqual([m for m in log if m.endswith(f", level {level}")], log[-1:])
        self.assertFalse(self.free())
        return sock

    def accept(self, coding):
        digest = base64.b64encode(hashlib.sha256(self.DICTIONARY).digest()).decode()
        return {"Accept-Encoding": coding, "Available-Dictionary": f":{digest}:"}

    def end(self, origin):
        with origin.connection:
            origin.connection.sendall(self.BODY[8000:])

    def assert_whole(self, response, coding):
        from test_dictionaries import DCB_MAGIC, unbrotli, unzstd

        self.assertEqual(response.headers["content-encoding"], coding)
        if coding == "dcb":
            self.assertEqual(
                response.body[:36], DCB_MAGIC + hashlib.sha256(self.DICTIONARY).digest()
            )
        # libzstd skips what goes before a dcz body.
        packed = response.body[36:] if coding == "dcb" else response.body
        unpacked = (unbrotli if coding == "dcb" else unzstd)(packed, self.DICTIONARY)
        self.assertTrue(unpacked == self.BODY)

    def assert_cached(self, name):
        coding, _ = self.CASES[name]
        self.at_rest()
        response = fetch(self.nginx.port, f"/{name}/up/page", self.accept(coding))
        self.assertEqual(response.headers["x-cache"], "HIT")
        self.assert_whole(response, coding)
        wait_for(self.free, "nothing to be left in use")

    def test_client_leaves(self):
        origin = self.serve_dictionary()
        worker = self.nginx.worker()
        for name in self.CASES:
            with self.subTest(name=name):
                self.ask(origin, name).close()
                # The upstream does not go on before this.
                wait_for(self.free, "the compressor and its memory to come back", 30)
                self.end(origin)
                self.assert_cached(name)
        self.assertEqual(self.nginx.worker(), worker)

    def test_client_stays(self):
        origin = self.serve_dictionary()
        for name, (coding, _) in self.CASES.items():
            with self.subTest(name=name):
                sock = self.ask(origin, name)
                self.idle()
                self.end(origin)
                self.assert_whole(harness.Response(harness.read_all(sock)), coding)
                self.assert_cached(name)


if __name__ == "__main__":
    unittest.main()
