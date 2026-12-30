"""Worker memory and lifecycle: aborted clients, reload under load, flat memory.

ci/tools/memcheck.py runs the lifecycle part again, checking all memory.
"""

import mmap
import os
import random
import re
import shlex
import shutil
import signal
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
        source, library = Path(__file__).with_name("pool_faults.c"), work / "pool_faults.so"
        options = "-O1 -Wall -Wextra -Werror -shared -fPIC -Wl,-z,lazy".split()
        compiler = shlex.split(os.environ.get("CC", "cc"))
        subprocess.run([*compiler, *options, "-o", library, source], check=True)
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

    def read_head(self, sock):
        """All up to the end of the header, and what came with it."""
        head = b""
        while b"\r\n\r\n" not in head:
            part = sock.recv(1000)
            self.assertTrue(part, "the connection ended in the header")
            head += part
        return head

    def next_response(self, coding):
        """The worker goes on: a whole response, after which nothing is left in use."""
        response = fetch(self.nginx.port, f"/{coding}/page.html", {"Accept-Encoding": coding})
        self.assertEqual(response.headers["content-encoding"], coding)
        self.assertTrue(unpack(response.body, coding) == DATA[: SIZES[2]])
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

    def test_client_leaves_a_response_for_the_cache(self):
        """nginx reads such a response to its end for the cache. The compressor and its memory
        come back when nothing more can go to the client, not only then."""
        read, over, asked = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(over.set)
        self.addCleanup(read.set)

        def slow(request):
            if asked.is_set():
                # Not for the cache: what is there can only come from the first response.
                request.reply(b"asked again", {"Cache-Control": "no-store"})
                return
            asked.set()
            request.start_chunked()
            # Brotli can take 1 MiB before it gives the first output.
            request.chunk(NOISE[: 1 << 21])
            read.wait(120)
            request.chunk(NOISE[1 << 21 :])
            over.wait(120)
            request.chunk(b"")
            request.close_connection = True

        cache = tempfile.mkdtemp(prefix="autocompress-cache-")
        self.addCleanup(shutil.rmtree, cache)
        zone = f"proxy_cache_path {cache} keys_zone=pages:1m;"
        cached = """location /{coding}/up/ {{
            {on} {origin} proxy_cache pages; proxy_cache_valid 200 1h; proxy_cache_key $uri;
            add_header X-Cache $upstream_cache_status;
        }}"""
        self.serve_coded([cached], {"slow": slow}, outer=zone)
        worker = self.nginx.worker()
        for coding in CODED:
            with self.subTest(coding=coding):
                read.clear()
                over.clear()
                asked.clear()
                start = len(self.nginx.module_log())
                accept = {"Accept-Encoding": coding}
                path = f"/{coding}/up/slow"
                with connect(self.nginx.port, path, accept, receive_buffer=4096) as sock:
                    self.read_head(sock)
                    wait_for(lambda first=start: self.taken(first), "the compressor to run")
                    self.assertFalse(self.settled())
                read.set()
                # The upstream does not end its response before this.
                wait_for(self.settled, "the compressor and its memory to come back", 30)
                self.next_response(coding)
                over.set()

                def hit(path=path, coding=coding):
                    response = fetch(self.nginx.port, path, {"Accept-Encoding": coding})
                    if response.headers["x-cache"] != "HIT":
                        return False
                    self.assertTrue(unpack(response.body, coding) == NOISE)
                    return True

                wait_for(hit, "the whole response in the cache", 30)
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


if __name__ == "__main__":
    unittest.main()
