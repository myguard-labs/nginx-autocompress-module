"""HTTP/2 for "compare-modes.py --matrix --dimension http2": the same traffic with several
streams of a connection at once, and the latency of each record of a streamed response over
HTTP/1.1 and HTTP/2.

The headers of HTTP/2 need the Python package hpack, which only a run with a server imports.
"""

import json
import random
import re
import secrets
import socket
import statistics
import struct
import threading
import time
from pathlib import Path

from codings import decoder
from harness import MAX_RESPONSE, Upstream
from test_http2 import (
    ACK,
    DATA,
    END_HEADERS,
    END_STREAM,
    GOAWAY,
    H2,
    HEADERS,
    INITIAL_WINDOW_SIZE,
    PING,
    RST_STREAM,
    SETTINGS,
    WINDOW_UPDATE,
    field,
    literal,
)

# How many requests of a connection are on their way at once, under full load.
STREAMS = 8
# Large enough that no stream of a response of the corpus waits for a window.
WINDOW = 1 << 24
DEFAULT_WINDOW = 65535
# What the files upstream is asked with.
TOKEN = secrets.token_hex(16)
RECORDS = 20
# Seconds a client waits for a record. The server sends the next one only after that.
PATIENCE = 30
CODINGS = ("gzip", "br", "zstd", None)


def header_decoder():
    from hpack import Decoder

    return Decoder()


class Stream:
    def __init__(self, path, accept):
        self.path, self.accept = path, accept
        self.start = time.monotonic()
        self.first = None
        self.headers = {}
        self.parts = []
        self.length = self.wire = 0
        self.done = False

    @property
    def body(self):
        return b"".join(self.parts)

    @property
    def coding(self):
        return self.headers.get("content-encoding")


class Connection(H2):
    """An HTTP/2 connection, cleartext with prior knowledge, that reads any number of
    streams and decodes their response headers."""

    def __init__(self, port, decode=None, sock=None):
        self.sock = sock or socket.create_connection(("127.0.0.1", port), PATIENCE)
        if not sock:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.headers = decode or header_decoder()
        self.next_id = 1
        self.streams = {}
        self.first = None
        self.sock.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
        self.send(SETTINGS, 0, 0, struct.pack("!HI", INITIAL_WINDOW_SIZE, WINDOW))
        # That setting is for streams; the window of the connection grows by an update.
        self.send(WINDOW_UPDATE, 0, 0, struct.pack("!I", WINDOW - DEFAULT_WINDOW))

    def request(self, path, accept):
        number, self.next_id = self.next_id, self.next_id + 2
        # :method GET and :scheme http are whole entries of the static table.
        block = b"\x82\x86" + literal(4, path) + literal(1, "test")
        if accept:
            block += field("accept-encoding", accept)
        self.streams[number] = Stream(path, accept)
        self.send(HEADERS, END_STREAM | END_HEADERS, number, block)
        return number

    def frame(self):
        """Reads one frame: returns the stream it is about, or None, and its data."""
        head = self.exactly(9)
        # When the first bytes of the frame were there, as over HTTP/1.1.
        arrived = time.monotonic()
        size = int.from_bytes(head[:3], "big")
        kind, flags, number = struct.unpack("!BBI", head[3:])
        payload = self.exactly(size)
        if kind == SETTINGS and not flags & ACK:
            self.send(SETTINGS, ACK, 0)
        elif kind == PING and not flags & ACK:
            self.send(PING, ACK, 0, payload)
        elif kind in (GOAWAY, RST_STREAM):
            raise AssertionError(f"frame {kind} on stream {number}: {payload!r}")
        if kind not in (HEADERS, DATA):
            return None, b""
        stream = self.streams[number]
        stream.wire += 9 + size
        data = b""
        if kind == HEADERS:
            if not flags & END_HEADERS:
                raise AssertionError("response headers in more than one frame")
            # In the order of arrival, as the table of the decoder is built from all of them.
            stream.headers = dict(self.headers.decode(payload))
            stream.first = arrived
            if stream.headers.get(":status") != "200":
                raise AssertionError(f"{stream.path}: status {stream.headers.get(':status')}")
        elif size:
            data = payload
            stream.parts.append(payload)
            stream.length += size
            if stream.length > MAX_RESPONSE:
                raise AssertionError(f"{stream.path}: the response is too large")
            # Both windows are refilled at once: none is under test here.
            update = struct.pack("!I", size)
            self.send(WINDOW_UPDATE, 0, 0, update)
            if not flags & END_STREAM:
                self.send(WINDOW_UPDATE, 0, number, update)
        if flags & END_STREAM:
            if not stream.first:
                raise AssertionError(f"{stream.path}: data without response headers")
            declared = stream.headers.get("content-length")
            if declared is not None and int(declared) != stream.length:
                raise AssertionError(f"truncated response: {stream.length} of {declared} bytes")
            stream.done = True
        return number, data

    def get(self, path, accept):
        """As Connection.get() of compare-modes.py: one request and its whole response."""
        number = self.request(path, accept)
        while not self.streams[number].done:
            self.frame()
        stream = self.streams.pop(number)
        self.first = stream.first
        return stream.coding, stream.body, stream.wire


def client(port, requests, first, begin, counted, end, interval):
    """As client() of compare-modes.py, with STREAMS requests of the connection in flight
    under full load. A quiet client, which has an interval, sends one at a time."""
    connection = Connection(port)
    results, bodies = [], {}
    number, due = first, begin
    time.sleep(max(0.0, begin - time.monotonic()))
    while True:
        while len(connection.streams) < (1 if interval else STREAMS):
            if interval:
                time.sleep(max(0.0, due - time.monotonic()))
                due += interval
            if time.monotonic() >= end:
                break
            connection.request(*requests[number % len(requests)])
            number += 1
        if not connection.streams:
            connection.sock.close()
            return results, bodies
        stream_id, _ = connection.frame()
        if stream_id is None or not connection.streams[stream_id].done:
            continue
        stream, done = connection.streams.pop(stream_id), time.monotonic()
        bodies.setdefault((stream.path, stream.accept, stream.coding), stream.body)
        if stream.start >= counted and done <= end:
            fallback = stream.coding is None and stream.accept is not None
            results.append(
                (done - stream.start, stream.wire, stream.first - stream.start, fallback)
            )


class Records:
    """An upstream that sends NDJSON records, each only after the client has decoded the one
    before, so that a server which holds one back is seen."""

    def __init__(self):
        rng = random.Random(1)
        self.lines = [
            (json.dumps({"n": n, "pad": rng.randbytes(40).hex()}) + "\n").encode()
            for n in range(RECORDS)
        ]
        self.responses = {}

    def open(self, key):
        self.responses[key] = {"release": threading.Semaphore(0), "sent": []}
        return f"/records/{key}"

    def __call__(self, request):
        response = self.responses[request.argument]
        # A record must not wait for the acknowledgment of the one before.
        request.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        request.start(headers={"Transfer-Encoding": "chunked", "Content-Type": "application/json"})
        for line in self.lines:
            response["sent"].append(time.monotonic())
            request.chunk(line)
            if not response["release"].acquire(timeout=PATIENCE):
                request.close_connection = True
                return
        request.chunk(b"")


class Reader:
    """Turns the pieces of one response body back into the records that were sent."""

    def __init__(self, records, key, coding):
        self.lines = records.lines
        self.response = records.responses[key]
        self.coding = coding
        self.unpack = decoder(coding).decompress if coding else bytes
        self.decoder = self.unpack.__self__ if coding else None
        self.pending = b""
        self.times = []

    def feed(self, data):
        self.pending += self.unpack(data)
        while b"\n" in self.pending:
            line, _, self.pending = self.pending.partition(b"\n")
            count = len(self.times)
            if count >= len(self.lines) or line + b"\n" != self.lines[count]:
                raise AssertionError(f"record {count} differs: {line[:60]!r}")
            self.times.append(time.monotonic())
            self.response["release"].release()

    def check(self):
        if len(self.times) != len(self.lines) or self.pending:
            raise AssertionError(f"{len(self.times)} of {len(self.lines)} records")
        if self.coding and not self.decoder.eof:
            raise AssertionError(f"the {self.coding} body has no end")
        if self.coding and self.decoder.unused_data:
            raise AssertionError(f"the {self.coding} body goes on after its end")


def h1_records(port, path, accept, reader):
    """Streams one response over HTTP/1.1 and returns its coding."""
    with socket.create_connection(("127.0.0.1", port), PATIENCE) as sock:
        header = f"Accept-Encoding: {accept}\r\n" if accept else ""
        sock.sendall(f"GET {path} HTTP/1.1\r\nHost: test\r\n{header}\r\n".encode())
        stream = sock.makefile("rb")
        status = stream.readline(1024)
        if not status.startswith(b"HTTP/1.1 200 "):
            raise AssertionError(f"{path}: {status!r}")
        headers = {}
        while (line := stream.readline(8192)) != b"\r\n":
            if not line.endswith(b"\r\n"):
                raise AssertionError(f"{path}: no complete response head")
            name, _, value = line.decode("latin-1").partition(":")
            headers[name.lower()] = value.strip()
        if headers.get("transfer-encoding") != "chunked":
            raise AssertionError(f"{path}: the response is not streamed")
        coding = headers.get("content-encoding")
        if coding != reader.coding:
            raise AssertionError(f"{path}: {coding} for a client that takes {accept}")
        while True:
            length = int(stream.readline(1024), 16)
            if length > MAX_RESPONSE:
                raise AssertionError(f"{path}: the response is too large")
            chunk = stream.read(length + 2)
            if len(chunk) != length + 2 or not chunk.endswith(b"\r\n"):
                raise AssertionError(f"{path}: truncated response")
            if not length:
                return coding
            reader.feed(chunk[:-2])


def h2_records(port, path, accept, reader):
    connection = Connection(port)
    number = connection.request(path, accept)
    stream = connection.streams[number]
    while not stream.done:
        _, data = connection.frame()
        if data:
            if stream.coding != reader.coding:
                raise AssertionError(f"{path}: {stream.coding} for a client that takes {accept}")
            reader.feed(data)
    connection.sock.close()
    return stream.coding


FETCH = {"http/1.1": h1_records, "h2": h2_records}


def timing(values):
    ms = [round(value * 1000, 3) for value in values]
    return ms, round(statistics.median(ms), 3)


def measure_records(port, records, policy, rounds, fetch=None):
    """One row for each protocol and coding, in the fields of the HTTP/3 latency file:
    the time to the first record, from record to record, and from the upstream to the
    client, over `rounds` responses."""
    rows = []
    for protocol, run in (fetch or FETCH).items():
        for coding in CODINGS:
            first, gaps, latency = [], [], []
            for number in range(rounds):
                key = f"{policy}-{protocol.replace('/', '')}-{coding}-{number}"
                path = records.open(key)
                reader = Reader(records, key, coding)
                started = time.monotonic()
                run(port, path, coding, reader)
                reader.check()
                sent = records.responses[key]["sent"]
                first.append(reader.times[0] - started)
                gaps += [b - a for a, b in zip(reader.times, reader.times[1:], strict=False)]
                latency += [b - a for a, b in zip(sent, reader.times, strict=True)]
            row = {"protocol": protocol, "policy": policy, "coding": coding or "identity"}
            row["first_record_ms"], row["first_record_median_ms"] = timing(first)
            row["inter_record_ms"], row["inter_record_median_ms"] = timing(gaps)
            row["record_latency_ms"], row["record_latency_median_ms"] = timing(latency)
            rows.append(row)
    return rows


# Bytes of each chunk of a proxied file.
CHUNK = 4096
# Those of the server block of compare-modes.py, which the policies compress.
CONTENT_TYPES = {
    "html": "text/html",
    "json": "application/json",
    "js": "application/javascript",
    "css": "text/css",
    "svg": "image/svg+xml",
    "txt": "text/plain",
    "png": "image/png",
}


def file_route(request):
    """Answers /file/NAME with the file of the directory in X-Root, chunked."""
    name = request.argument
    # Any local process can ask: only the nginx of this run knows the token.
    if request.headers.get("X-Token") != TOKEN or not re.fullmatch(r"[0-9]+\.[a-z]+", name):
        request.start(status=403, headers={"Content-Length": "0"})
        return
    body = (Path(request.headers["X-Root"]) / name).read_bytes()
    # Otherwise the end of a response can wait for an acknowledgment.
    request.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    kind = CONTENT_TYPES[name.rpartition(".")[2]]
    request.start(headers={"Transfer-Encoding": "chunked", "Content-Type": kind})
    for at in range(0, len(body), CHUNK):
        request.chunk(body[at : at + CHUNK])
    request.chunk(b"")


def files_upstream(add_cleanup):
    return Upstream({"file": file_route}, add_cleanup)


def proxied(port):
    """The directives that have every response come from that upstream, as it arrives."""
    return (
        f"location / {{ proxy_pass http://127.0.0.1:{port}/file/; proxy_buffering off;"
        " proxy_http_version 1.1; proxy_set_header X-Root $document_root;"
        f" proxy_set_header X-Token {TOKEN}; }}\n"
    )


def upstream(records, add_cleanup):
    return Upstream({"records": records}, add_cleanup)
