"""Over HTTP/2: whole and flushed responses, resets, several streams and small windows.
For gzip, and for the coding that CODING names."""

import ctypes
import os
import random
import re
import signal
import socket
import struct
import subprocess
import threading
import unittest
from pathlib import Path
from unittest import mock

import harness
from codings import CODING, TUNED, Buffer, decoder, function, unpack
from harness import Flushes, Nginx, Upstream, fetch, wait_for, web_root
from test_cdn_check import brotli, zstd
from test_memory import PoolFaults

# Frame types and flags, RFC 9113 section 6.
DATA, HEADERS, RST_STREAM, SETTINGS, PING, GOAWAY, WINDOW_UPDATE = 0, 1, 3, 4, 6, 7, 8
END_STREAM = ACK = 0x1
END_HEADERS = 0x4
INITIAL_WINDOW_SIZE = 4
INTERNAL_ERROR, CANCEL = 2, 8
WINDOW = 65535  # the protocol's default

# Long enough for a loaded host under Valgrind.
PATIENCE = 120
# For what must not wait for another stream.
SOON = 30

NOISE = random.Random(3).randbytes(1 << 20)
# Each is its own page, and much more than the buffers of its location hold.
STREAMS = {f"/few/{n}.html": random.Random(10 + n).randbytes(60_000) for n in range(6)}


def flushed_zstd(data):
    """In zstd, with a flush before the end: a block of its own ends the body."""
    room = ctypes.create_string_buffer(len(data) + 1024)
    source = ctypes.create_string_buffer(data, len(data))
    output = Buffer(ctypes.addressof(room), len(room), 0)
    input_ = Buffer(ctypes.addressof(source), len(data), 0)
    context = ctypes.c_void_p(function("zstd", "ZSTD_createCCtx", ctypes.c_void_p)())
    types = [ctypes.c_void_p, *[ctypes.POINTER(Buffer)] * 2, ctypes.c_int]
    compress = function("zstd", "ZSTD_compressStream2", ctypes.c_size_t, *types)
    for step in (1, 2):  # ZSTD_e_flush, ZSTD_e_end
        assert compress(context, output, input_, step) == 0
    function("zstd", "ZSTD_freeCCtx", ctypes.c_size_t, ctypes.c_void_p)(context)
    return room.raw[: output.pos]


# In a coding that this client does not take. Without its last byte it is cut off.
OTHER, pack, pack_short = ("zstd", zstd, flushed_zstd) if CODING == "br" else ("br", brotli, brotli)
PLAIN = NOISE.hex().encode()
PACKED = pack(PLAIN)
# One read of nginx. Without its last byte, a decoder still gives nearly all of it: Brotli does so
# within a block, zstd only at the end of one, so the body in zstd is flushed.
SHORT = pack_short(NOISE[:1000].hex().encode())
# Not the start of anything in that coding, and more than one buffer of nginx.
NONSENSE = b"\xff" * 20_000

flushes = Flushes(NOISE, PATIENCE)


def other(request):
    """/other/whole, /other/cut or /other/short, which is cut off too"""
    body = {"whole": PACKED, "cut": PACKED[:-1], "short": SHORT[:-1]}[request.argument]
    request.reply(body, {"Content-Encoding": OTHER})


class Late:
    """Sends the body that the path names, but its end only after end.release()."""

    BODIES = {"cut": SHORT[:-1], "nonsense": NONSENSE}

    def __init__(self):
        self.end = threading.Semaphore(0)
        self.sent = threading.Semaphore(0)

    def __call__(self, request):
        request.start(headers={"Transfer-Encoding": "chunked", "Content-Encoding": OTHER})
        request.chunk(self.BODIES[request.argument])
        if self.end.acquire(timeout=PATIENCE):
            request.chunk(b"")
            self.sent.release()
        else:
            request.close_connection = True


late, pair = Late(), Late()


def literal(index, value):
    """A header without the dynamic table, its name taken from the static one."""
    name = bytes([index]) if index < 15 else bytes([15, index - 15])
    assert len(value) < 127
    return name + bytes([len(value)]) + value.encode()


def field(name, value):
    """A header without the dynamic table, its name written out."""
    assert len(name) < 127 and len(value) < 127
    return b"\0" + bytes([len(name)]) + name.encode() + bytes([len(value)]) + value.encode()


class Reset(AssertionError):
    """nginx gave up a stream of which the client still wants the rest."""

    def __init__(self, stream, code):
        super().__init__(f"nginx reset stream {stream} with error {code}")
        self.stream, self.code = stream, code


class H2:
    """As much of HTTP/2 over cleartext, with prior knowledge, as these tests need."""

    def __init__(self, port, window=WINDOW):
        self.sock = socket.create_connection(("127.0.0.1", port), PATIENCE)
        # Window updates are tiny; Nagle would hold every second one back.
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.window = window
        self.next_id = 1
        self.streams = {}
        self.sock.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
        self.send(SETTINGS, 0, 0, struct.pack("!HI", INITIAL_WINDOW_SIZE, window))

    def close(self):
        self.sock.close()

    def send(self, kind, flags, stream, payload=b""):
        head = struct.pack("!I", len(payload))[1:] + struct.pack("!BBI", kind, flags, stream)
        self.sock.sendall(head + payload)

    def request(self, path, headers=()):
        """A GET from a client that takes this coding. headers are pairs, with lower-case names."""
        stream, self.next_id = self.next_id, self.next_id + 2
        # :method GET and :scheme http are whole entries of the static table.
        block = b"\x82\x86" + literal(4, path) + literal(1, "test") + literal(16, CODING)
        block += b"".join(field(name, value) for name, value in headers)
        self.streams[stream] = {"body": b"", "window": self.window, "done": False, "headers": b""}
        self.send(HEADERS, END_STREAM | END_HEADERS, stream, block)
        return stream

    def exactly(self, size):
        data = b""
        while len(data) < size:
            part = self.sock.recv(size - len(data))
            if not part:
                raise AssertionError("nginx closed the connection")
            data += part
        return data

    def next_data(self):
        """Reads frames up to the next DATA one: returns its stream and its data."""
        while True:
            head = self.exactly(9)
            size = int.from_bytes(head[:3], "big")
            kind, flags, stream = struct.unpack("!BBI", head[3:])
            payload = self.exactly(size)
            state = self.streams.get(stream)
            if kind == SETTINGS and not flags & ACK:
                self.send(SETTINGS, ACK, 0)
            elif kind == PING and not flags & ACK:
                self.send(PING, ACK, 0, payload)
            elif kind == GOAWAY:
                raise AssertionError(f"nginx ends the connection: {payload!r}")
            elif kind == RST_STREAM and not state.get("reset"):
                raise Reset(stream, int.from_bytes(payload, "big"))
            elif kind == HEADERS:
                if not flags & END_HEADERS:
                    raise AssertionError("response headers in more than one frame")
                state["headers"] = payload
            elif kind == DATA:
                if size:
                    # The connection's window is never the one under test.
                    self.send(WINDOW_UPDATE, 0, 0, struct.pack("!I", size))
                state["window"] -= size
                if state["window"] < 0:
                    raise AssertionError(f"stream {stream} got more than its window allows")
                state["body"] += payload
                state["done"] = bool(flags & END_STREAM)
                return stream, payload
            if state and flags & END_STREAM and kind == HEADERS:
                state["done"] = True

    def grant(self, stream, size):
        """Lets nginx send that much more on the stream."""
        if size and not self.streams[stream]["done"]:
            self.streams[stream]["window"] += size
            self.send(WINDOW_UPDATE, 0, stream, struct.pack("!I", size))

    def reset(self, stream):
        self.streams[stream]["reset"] = True
        self.send(RST_STREAM, 0, stream, struct.pack("!I", CANCEL))

    def finish(self, *streams):
        """Reads until these streams have ended, giving back what they use."""
        while not all(self.streams[stream]["done"] for stream in streams):
            stream, data = self.next_data()
            self.grant(stream, len(data))

    def body(self, stream):
        state = self.streams[stream]
        # :status 200 is entry 8 of the static table.
        if 0x88 not in state["headers"][:4]:
            raise AssertionError(f"not a 200: {state['headers'][:16]!r}")
        return unpack(state["body"])


def setUpModule():
    global nginx, rate_log, upstream
    pages = {"noise.html": NOISE, "small.html": b"small page " * 100}
    root = web_root(pages, unittest.addModuleCleanup)
    (root / "few").mkdir()
    for path, body in STREAMS.items():
        (root / path[1:]).write_bytes(body)
    upstream = Upstream(
        {"flushes": flushes, "other": other, "late": late, "pair": pair},
        unittest.addModuleCleanup,
    )
    rate_log = root / "rate.log"
    ratio = "$gzip_ratio" if CODING == "gzip" else "$autocompress_ratio"
    nginx = Nginx(
        f"""
        http2 on;
        {TUNED}
        gzip_min_length 0;
        location /limited/ {{
            alias {root}/;
            limit_rate $rate;
            access_log {rate_log} rate;
        }}
        location /few/ {{ gzip_buffers 4 1k; }}
        location /flushes {{ proxy_pass http://127.0.0.1:{upstream.port}; proxy_buffering off; }}
        location /other/ {{
            autocompress_decompress on;
            proxy_pass http://127.0.0.1:{upstream.port};
        }}
        location /late/ {{
            autocompress_decompress on;
            proxy_buffering off;
            proxy_pass http://127.0.0.1:{upstream.port};
        }}
        location /pair/ {{
            autocompress_decompress on;
            proxy_buffering off;
            proxy_pass http://127.0.0.1:{upstream.port};
        }}
        # Hardly more goes out than the client allows.
        location = /held {{
            gzip_buffers 4 1k;
            autocompress_decompress on;
            proxy_pass http://127.0.0.1:{upstream.port}/other/cut;
        }}
        location = /with_a_part.html {{ alias {root}/small.html; add_after_body /late/cut; }}
        location /late/nonsense {{
            autocompress_decompress on;
            proxy_cache kept;
            proxy_cache_valid 1m;
            proxy_pass http://127.0.0.1:{upstream.port};
        }}
        # Much longer than SOON: a reset that waits for this comes too late.
        send_timeout 10m;
        """,
        root,
        unittest.addModuleCleanup,
        # 100m only without a ratio, after the header went out: in the body filter.
        # Both rates are too high to slow a test down.
        outer=f"""
        map "{ratio} $bytes_sent" $rate {{ "~^ [1-9]" 100m; default 200m; }}
        log_format rate "$rate";
        proxy_cache_path {root}/kept keys_zone=kept:1m;
        """,
    )


class Http2(unittest.TestCase):
    def connect(self, **options):
        client = H2(nginx.port, **options)
        self.addCleanup(client.close)
        return client

    def events(self, start):
        """Which compressors have been taken and given back since then, in order."""
        return re.findall(
            "compressor (created|reused|returned)", "\n".join(nginx.module_log(start))
        )

    def test_whole_response(self):
        client = self.connect()
        stream = client.request("/noise.html")
        client.finish(stream)
        self.assertTrue(client.body(stream) == NOISE)

    def test_headers_say_so(self):
        """curl reads the header block, which the small client above does not."""
        result = subprocess.run(
            ["curl", "-sS", "--http2-prior-knowledge", "-m", str(PATIENCE), "-D", "-"]
            + ["-H", f"Accept-Encoding: {CODING}", f"http://127.0.0.1:{nginx.port}/small.html"],
            capture_output=True,
            check=True,
        )
        head, _, body = result.stdout.partition(b"\r\n\r\n")
        lines = head.lower().split(b"\r\n")
        self.assertEqual(lines[0].split()[:2], [b"http/2", b"200"])
        encodings = [line for line in lines if line.startswith(b"content-encoding:")]
        self.assertEqual(encodings, [f"content-encoding: {CODING}".encode()])
        self.assertIn(b"vary: accept-encoding", lines)
        self.assertEqual(unpack(body), b"small page " * 100)

    def test_not_modified(self):
        """The Vary and the ETag of the 200, which nginx writes in another function here."""
        heads = []
        condition = "If-None-Match: *"
        for more in ([], ["-H", condition]):
            result = subprocess.run(
                ["curl", "-sS", "--http2-prior-knowledge", "-m", str(PATIENCE), "-I", *more]
                + ["-H", f"Accept-Encoding: {CODING}", f"http://127.0.0.1:{nginx.port}/small.html"],
                capture_output=True,
                check=True,
            )
            status, *lines = result.stdout.split(b"\r\n")
            fields = {}
            for line in lines:
                name, separator, value = line.partition(b":")
                if separator:
                    fields.setdefault(name.lower(), []).append(value.strip())
            heads.append((status.lower().split()[:2], fields))
        (full_status, full), (changed_status, changed) = heads
        self.assertEqual(full_status, [b"http/2", b"200"])
        self.assertEqual(changed_status, [b"http/2", b"304"])
        self.assertEqual([value.lower() for value in full[b"vary"]], [b"accept-encoding"])
        self.assertEqual(changed[b"vary"], full[b"vary"])
        self.assertNotIn(b"content-encoding", changed)
        (etag,) = full[b"etag"]
        self.assertTrue(etag.startswith(b'W/"'), etag)
        self.assertEqual(changed[b"etag"], [etag])

    def test_limit_rate_reads_the_ratio_in_the_body_filter(self):
        """nginx asks for the ratio while the filter sends its first output.

        The log has the rate that nginx used, or finds it now if it used none, when
        the ratio is known.
        """
        client = self.connect()
        stream = client.request("/limited/noise.html")
        client.finish(stream)
        self.assertTrue(client.body(stream) == NOISE)
        wait_for(lambda: rate_log.read_text().endswith("\n"), "the log line", PATIENCE)
        self.assertEqual(rate_log.read_text(), "100m\n")

    def test_flushed_data_arrives_before_the_response_ends(self):
        client = self.connect()
        stream = client.request("/flushes")
        unpacker = decoder()
        for number, piece in enumerate(flushes.pieces):
            plain = b""
            while len(plain) < len(piece):
                _, data = client.next_data()
                client.grant(stream, len(data))
                plain += unpacker.decompress(data)
                self.assertFalse(client.streams[stream]["done"], f"ended at piece {number}")
            self.assertTrue(plain == piece, f"piece {number} differs")
            flushes.decoded.release()
        client.finish(stream)
        self.assertTrue(client.body(stream) == b"".join(flushes.pieces))

    def test_small_window(self):
        """The filter fills its buffers, waits for the window, and goes on."""
        start = len(nginx.module_log())
        client = self.connect(window=100)
        stream = client.request("/few/0.html")
        _, first = client.next_data()
        wait_for(lambda: len(nginx.output_buffers(start)) == 4, "all buffers in use", PATIENCE)
        self.assertNotIn("returned", self.events(start))
        client.grant(stream, len(first))
        client.finish(stream)
        self.assertTrue(client.body(stream) == STREAMS["/few/0.html"])

    def test_streams_stay_apart(self):
        start = len(nginx.module_log())
        client = self.connect(window=100)
        streams = {client.request(path): path for path in STREAMS}
        # Nothing has been given back to any stream, so all are in the middle.
        held = {}
        while len(held) < len(streams):
            stream, data = client.next_data()
            held[stream] = held.get(stream, 0) + len(data)
        wait_for(lambda: len(self.events(start)) >= len(streams), "all compressors", PATIENCE)
        self.assertNotIn("returned", self.events(start))
        for stream, size in held.items():
            client.grant(stream, size)
        client.finish(*streams)
        for stream, path in streams.items():
            self.assertTrue(client.body(stream) == STREAMS[path], path)

    def test_reset_stream_gives_the_compressor_back(self):
        start = len(nginx.module_log())
        client = self.connect(window=100)
        stream = client.request("/few/1.html")
        client.next_data()
        self.assertNotIn("returned", self.events(start))
        client.reset(stream)
        wait_for(lambda: "returned" in self.events(start), "the compressor", PATIENCE)
        # The connection goes on, with that compressor or another idle one.
        after = client.request("/few/2.html")
        client.finish(after)
        self.assertTrue(client.body(after) == STREAMS["/few/2.html"])
        # Brotli's compressors are used once.
        self.assertEqual(self.events(start)[2], "created" if CODING == "br" else "reused")

    def test_a_body_that_cannot_be_unpacked(self):
        """Only its own stream ends, and not as a whole response. The one next to it is in the
        middle then, and goes on."""
        client = self.connect(window=100)
        beside = client.request("/few/3.html")
        _, first = client.next_data()
        whole = client.request("/other/whole")
        client.grant(whole, WINDOW)
        client.finish(whole)
        self.assertTrue(client.body(whole) == PLAIN)
        cut = client.request("/other/cut")
        client.grant(cut, WINDOW)
        with self.assertRaises(Reset) as caught:
            client.finish(cut)
        self.assertEqual((caught.exception.stream, caught.exception.code), (cut, INTERNAL_ERROR))
        self.assertTrue(client.streams[cut]["body"])
        self.assertFalse(client.streams[beside]["done"])
        client.grant(beside, len(first))
        after = client.request("/few/4.html")
        client.finish(beside, after)
        self.assertTrue(client.body(beside) == STREAMS["/few/3.html"])
        self.assertTrue(client.body(after) == STREAMS["/few/4.html"])

    def test_the_reset_of_the_only_stream(self):
        """The connection takes the next request after it."""
        client = self.connect()
        cut = client.request("/other/cut")
        with self.assertRaises(Reset) as caught:
            client.finish(cut)
        self.assertEqual((caught.exception.stream, caught.exception.code), (cut, INTERNAL_ERROR))
        after = client.request("/few/4.html")
        client.finish(after)
        self.assertTrue(client.body(after) == STREAMS["/few/4.html"])

    def test_two_resets_at_once(self):
        """Two responses fail in the same round of nginx's event loop, next to a stream that
        waits for its window. The client sends nothing, and gets both resets."""
        client = self.connect(window=100)
        beside = client.request("/few/5.html")
        _, first = client.next_data()
        failing = {client.request("/pair/cut") for _ in range(2)}
        for stream in failing:
            client.grant(stream, WINDOW)
        while not all(client.streams[stream]["body"] for stream in failing):
            client.next_data()
        worker = nginx.worker()

        def stopped():
            stat = Path(f"/proc/{worker}/stat").read_text()
            return stat.rpartition(")")[2].split()[0] == "T"

        # The ends of both are there when nginx goes on.
        os.kill(worker, signal.SIGSTOP)
        try:
            wait_for(stopped, "the worker to stop", PATIENCE)
            pair.end.release(2)
            for _ in failing:
                self.assertTrue(pair.sent.acquire(timeout=PATIENCE))
        finally:
            os.kill(worker, signal.SIGCONT)
        client.sock.settimeout(SOON)
        resets = set()
        for _ in range(2):
            with self.assertRaises(Reset) as caught:
                client.finish(*failing)
            resets.add((caught.exception.stream, caught.exception.code))
        self.assertEqual(resets, {(stream, INTERNAL_ERROR) for stream in failing})
        self.assertEqual(client.streams[beside]["body"], first)
        client.sock.settimeout(PATIENCE)
        client.grant(beside, len(first))
        client.finish(beside)
        self.assertTrue(client.body(beside) == STREAMS["/few/5.html"])

    def reset_beside_an_idle_stream(self, path, before_the_end, window=WINDOW):
        """That response fails while a stream next to it waits for its window, and the client
        sends nothing. Its reset comes all the same, and the other stream goes on."""
        client = self.connect(window=100)
        beside = client.request("/few/5.html")
        _, first = client.next_data()
        failing = client.request(path)
        client.grant(failing, window)
        before_the_end(client, failing)
        client.sock.settimeout(SOON)
        # The whole body of /held is there already.
        if path != "/held":
            late.end.release()
        with self.assertRaises(Reset) as caught:
            client.finish(failing)
        # Left over, it would end the body of a later test too soon.
        self.assertFalse(late.end.acquire(blocking=False))
        self.assertEqual(
            (caught.exception.stream, caught.exception.code), (failing, INTERNAL_ERROR)
        )
        self.assertEqual(client.streams[beside]["body"], first)
        client.sock.settimeout(PATIENCE)
        client.grant(beside, len(first))
        client.finish(beside)
        self.assertTrue(client.body(beside) == STREAMS["/few/5.html"])

    def test_the_reset_does_not_wait_for_another_stream(self):
        """All that nginx has of the response is out when the end shows that it is cut off."""

        def read_all(client, failing):
            stream, data = client.next_data()
            self.assertEqual(stream, failing)
            self.assertTrue(data)

        self.reset_beside_an_idle_stream("/late/cut", read_all)

    def test_the_reset_does_not_wait_when_the_client_lets_nginx_go_on(self):
        """nginx sends as much as the client allows, and the failure comes while it handles a
        frame that allows more."""

        def fill_the_window(client, failing):
            stream, data = client.next_data()
            self.assertEqual((stream, len(data)), (failing, 100))
            # No more than the socket takes, or nginx goes on after it has handled the frame.
            client.grant(failing, 8000)

        self.reset_beside_an_idle_stream("/held", fill_the_window, window=0)

    def test_the_reset_does_not_wait_when_a_part_of_the_page_fails(self):
        """The page itself is compressed, and is whole. The response that nginx adds is not."""
        self.reset_beside_an_idle_stream(
            "/with_a_part.html", lambda client, _failing: client.next_data()
        )

    def test_the_reset_does_not_wait_when_nginx_reads_on_for_its_cache(self):
        """The response fails long before nginx ends the request."""
        start = len(nginx.module_log())

        def failed(_client, _failing):
            wait_for(
                lambda: any("cannot unpack" in line for line in nginx.module_log(start)),
                "the failure",
                PATIENCE,
            )

        self.reset_beside_an_idle_stream("/late/nonsense", failed)


def unsent(port, peer):
    """How much the kernel still holds of what was sent from this port of the loopback."""
    ends = [f"0100007F:{port:04X}", f"0100007F:{peer:04X}"]
    for line in Path("/proc/net/tcp").read_text().splitlines()[1:]:
        fields = line.split()
        if fields[1:3] == ends:
            return int(fields[4].partition(":")[0], 16)
    return 0


class Silent:
    """A route that sends this much of PLAIN and then nothing, on an open connection, until the
    test says so. A path that it has served already, it answers as a later request."""

    def __init__(self):
        self.responses = {}

    def open(self, key, size):
        """What tells that the noise is out, and what ends the response."""
        sent, end = threading.Event(), threading.Event()
        self.responses[key] = (size, sent, end)
        return sent, end

    def __call__(self, request):
        response = self.responses.pop(request.argument, None)
        if response is None:
            # Not for a cache: what is stored can only be the first response.
            request.reply(b"asked again", {"Cache-Control": "no-store"})
            return
        size, sent, end = response
        request.start_chunked()
        request.chunk(PLAIN[:size])
        sent.set()
        if not end.wait(PATIENCE):
            # The tests look at this: memory that comes back from here on proves nothing.
            end.set()
        request.chunk(b"")
        request.close_connection = True


class LostClient(unittest.TestCase):
    """The client wants no more of a response while its upstream says nothing. nginx then
    calls no body filter, and the compressor and its memory must come back all the same."""

    def serve(self, listen=""):
        self.silent = Silent()
        upstream = Upstream({"silent": self.silent}, self.addCleanup)
        root = web_root({"small.html": b"small page " * 100}, self.addCleanup)
        self.log = root / "ended.log"
        origin = f"proxy_pass http://127.0.0.1:{upstream.port}/;"
        self.server = Nginx(
            f"""
            http2 on;
            {TUNED}
            gzip_min_length 0;
            send_timeout 10m;
            proxy_read_timeout {2 * PATIENCE}s;
            access_log {self.log} ended;
            location /kept/ {{
                {origin}
                proxy_cache lost;
                proxy_cache_valid 200 1h;
                proxy_cache_key $uri;
                add_header X-Cache $upstream_cache_status;
            }}
            location /passed/ {{ {origin} }}
            """,
            root,
            self.addCleanup,
            listen=listen,
            outer=f"""
            log_format ended "$uri";
            proxy_cache_path {root}/lost keys_zone=lost:1m;
            """,
        )
        # Its cleanup runs before that of the server: no upstream outlasts its test.
        self.addCleanup(lambda: [end.set() for end in self.ends])
        self.ends = []

    def open(self, key, size):
        sent, end = self.silent.open(key, size)
        self.ends.append(end)
        return sent, end

    def taken(self, start):
        log = self.server.module_log(start)
        return sum(line.startswith(("compressor created", "compressor reused")) for line in log)

    def settled(self, start):
        """Whether every compressor since then is back and no response counts for memory."""
        log = self.server.module_log(start)
        counts = [line for line in log if line.startswith("other responses take")]
        returned = sum(line.startswith("compressor returned") for line in log)
        return (
            self.taken(start) == returned == len(counts) > 0
            and counts[-1] == "other responses take 0 bytes"
        )

    def whole_response(self, client, start):
        stream = client.request("/small.html")
        client.finish(stream)
        self.assertTrue(client.body(stream) == b"small page " * 100)
        wait_for(lambda: self.settled(start), "all memory to come back", SOON)

    def request_ends(self, end, path):
        """The upstream ends its response, and with it nginx ends the request."""
        end.set()
        wait_for(
            lambda: self.log.exists() and path in self.log.read_text().split(),
            "the end of the request",
            SOON,
        )

    def stored(self, path, size):
        """The cache has all of it, not what the lost client got."""

        def hit():
            response = fetch(self.server.port, path, {"Accept-Encoding": CODING})
            if response.headers.get("x-cache") != "HIT":
                return False
            self.assertTrue(unpack(response.body) == PLAIN[:size])
            return True

        wait_for(hit, "the whole response in the cache", SOON)

    def test_reset_of_a_cached_response_while_the_upstream_is_silent(self):
        self.serve()
        worker = self.server.worker()
        sent, end = self.open("reset", 1 << 16)
        start = len(self.server.module_log())
        client = H2(self.server.port, window=100)
        self.addCleanup(client.close)
        stream = client.request("/kept/silent/reset")
        self.assertTrue(sent.wait(PATIENCE))
        wait_for(lambda: self.taken(start), "the compressor to run", PATIENCE)
        self.assertFalse(self.settled(start))
        client.reset(stream)
        wait_for(lambda: self.settled(start), "the compressor and its memory", SOON)
        # The upstream has not ended: nothing else can have given it back.
        self.assertFalse(end.is_set())
        self.whole_response(client, start)
        self.request_ends(end, "/kept/silent/reset")
        self.whole_response(client, start)
        self.stored("/kept/silent/reset", 1 << 16)
        self.assertEqual(self.server.worker(), worker)

    def test_connection_closed_while_the_window_is_full(self):
        """The stream waits for its window, and nothing of it is in the queue of the
        connection: nginx only marks the response when the client goes, and calls no
        filter."""
        self.serve()
        worker = self.server.worker()
        sent, end = self.open("full", 1 << 16)
        start = len(self.server.module_log())
        client = H2(self.server.port, window=100)
        self.addCleanup(client.close)
        client.request("/kept/silent/full")
        self.assertTrue(sent.wait(PATIENCE))
        wait_for(lambda: self.taken(start), "the compressor to run", PATIENCE)
        wait_for(self.server._at_rest, "nginx to wait", PATIENCE)
        self.assertFalse(self.settled(start))
        client.close()
        wait_for(lambda: self.settled(start), "the compressor and its memory", SOON)
        self.assertFalse(end.is_set())
        self.request_ends(end, "/kept/silent/full")
        after = H2(self.server.port)
        self.addCleanup(after.close)
        self.whole_response(after, start)
        self.stored("/kept/silent/full", 1 << 16)
        self.assertEqual(self.server.worker(), worker)

    def test_connection_closed_while_frames_are_queued(self):
        """Here nginx does call the body filter after the client has gone, for the frames
        it still holds. That call fails, and the compressor and its memory must come back
        with it: this holds without the watch on a paused response too."""
        # Little fits in the socket, and the client reads nothing.
        self.serve(listen="sndbuf=16k")
        worker = self.server.worker()
        for location in ("kept", "passed"):
            with self.subTest(location=location):
                self.close_with_queued_frames(location)
                self.assertEqual(self.server.worker(), worker)

    def close_with_queued_frames(self, location):
        path = f"/{location}/silent/{location}"
        sent, end = self.open(location, 1 << 21)
        start = len(self.server.module_log())
        client = H2(self.server.port, window=1 << 30)
        self.addCleanup(client.close)
        client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        client.send(WINDOW_UPDATE, 0, 0, struct.pack("!I", 1 << 30))
        client.request(path)
        self.assertTrue(sent.wait(PATIENCE))
        wait_for(lambda: self.taken(start), "the compressor to run", PATIENCE)

        # The client allows everything: only the full socket holds the frames back.
        peer = client.sock.getsockname()[1]
        wait_for(
            lambda: unsent(self.server.port, peer) and self.server._at_rest(),
            "queued frames",
            PATIENCE,
        )
        self.assertFalse(self.settled(start))
        client.close()
        wait_for(lambda: self.settled(start), "the compressor and its memory", SOON)
        self.assertFalse(end.is_set())
        self.request_ends(end, path)
        after = H2(self.server.port)
        self.addCleanup(after.close)
        self.whole_response(after, start)
        if location == "kept":
            self.stored(path, 1 << 21)


class PoolMemory(unittest.TestCase):
    """nginx has no memory for one of the pieces that a response takes from its pools."""

    def test_a_reset_without_memory(self):
        """Each piece in turn, for a response that is cut off. The last one is for the reset
        itself, which comes without it too. The connection goes on."""
        faults = PoolFaults(self.addCleanup)
        root = web_root({"small.html": b"small page " * 100}, self.addCleanup)
        with (
            mock.patch.dict(os.environ, faults.environment),
            mock.patch.object(harness, "MODULE_SO", faults.module),
        ):
            server = Nginx(
                f"""
                http2 on;
                {TUNED}
                gzip_min_length 0;
                location /other/ {{
                    autocompress_decompress on;
                    proxy_pass http://127.0.0.1:{upstream.port};
                }}
                """,
                root,
                self.addCleanup,
            )
        client = H2(server.port)
        self.addCleanup(client.close)
        refused = []
        for number in range(1, 500):
            faults.refuse(number)
            cut = client.request("/other/short")
            with self.assertRaises(Reset) as caught:
                client.finish(cut)
            name = faults.refused()
            faults.refuse(0)
            with self.subTest(number=number, function=name):
                self.assertEqual(
                    (caught.exception.stream, caught.exception.code), (cut, INTERNAL_ERROR)
                )
                after = client.request("/small.html")
                client.finish(after)
                self.assertTrue(client.body(after) == b"small page " * 100)
            if not name:
                break
            refused.append(name)
        self.assertEqual(name, "", "the last request had all of its memory")
        self.assertEqual(refused[-1], "pool_cleanup_add")


if __name__ == "__main__":
    unittest.main()
