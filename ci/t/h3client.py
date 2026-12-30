"""The HTTP/3 client of test_http3.py, on aioquic, and an HTTP/2 client over TLS for its
latency numbers.

No asyncio: the test drives the connection itself, and every piece of a body comes with the
time at which its datagram arrived. It speaks QUIC and nothing else, so it cannot fall back.
"""

import collections
import select
import socket
import ssl
import struct
import time

from aioquic.h3.connection import H3_ALPN, ErrorCode, H3Connection
from aioquic.h3.events import DataReceived, HeadersReceived
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import (
    ConnectionTerminated,
    HandshakeCompleted,
    ProtocolNegotiated,
    StreamReset,
)
from test_http2 import H2, INITIAL_WINDOW_SIZE, SETTINGS, WINDOW, Reset, literal

# The name in the test server's certificate.
HOST = "test"
# So long without a datagram: nginx has sent all it has, and has its acknowledgements.
QUIET = 0.3


class NoQuic(AssertionError):
    """The server did not give an HTTP/3 connection."""


class H3:
    """One QUIC connection to 127.0.0.1, with HTTP/3."""

    def __init__(self, port, certificate, patience):
        configuration = QuicConfiguration(is_client=True, alpn_protocols=H3_ALPN, server_name=HOST)
        configuration.load_verify_locations(str(certificate))
        self.patience = patience
        self.address = ("127.0.0.1", port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.connect(self.address)
        self.quic = QuicConnection(configuration=configuration)
        self.h3 = None
        self.alpn = None
        self.connected = False
        self.streams = {}
        # (stream, data, arrival time) not yet taken with next_data().
        self.pieces = collections.deque()
        try:
            self.quic.connect(self.address, now=time.monotonic())
            self.pump_until(lambda: self.connected, "the QUIC handshake")
        except (ConnectionRefusedError, AssertionError) as error:
            self.sock.close()
            raise NoQuic(f"no HTTP/3 on UDP port {port}: {error!r}") from error

    def close(self):
        try:
            self.quic.close()
            self.transmit()
        except OSError:
            pass
        self.sock.close()

    def transmit(self):
        for data, _ in self.quic.datagrams_to_send(now=time.monotonic()):
            self.sock.send(data)

    def pump(self, deadline):
        """Sends what is due, then waits for one datagram or for the connection's timer.
        Returns whether there was a datagram."""
        self.transmit()
        timer = self.quic.get_timer()
        wake = deadline if timer is None else min(deadline, timer)
        received = self.receive(wake)
        arrived = time.monotonic()
        timer = self.quic.get_timer()
        if timer is not None and timer <= arrived:
            self.quic.handle_timer(now=arrived)
        self.handle_events(arrived)
        self.transmit()
        return received

    def receive(self, deadline):
        """Waits for one datagram, and returns whether there was one."""
        if not select.select([self.sock], [], [], max(0, deadline - time.monotonic()))[0]:
            return False
        data = self.sock.recv(65536)
        self.quic.receive_datagram(data, self.address, now=time.monotonic())
        return True

    def handle_events(self, arrived):
        while event := self.quic.next_event():
            self.handle(event, arrived)

    def handle(self, event, arrived):
        if isinstance(event, ProtocolNegotiated):
            self.alpn = event.alpn_protocol
            if self.alpn not in H3_ALPN:
                raise AssertionError(f"not HTTP/3: ALPN {self.alpn!r}")
            self.h3 = H3Connection(self.quic)
        elif isinstance(event, HandshakeCompleted):
            self.connected = self.h3 is not None
        elif isinstance(event, ConnectionTerminated):
            raise AssertionError(f"connection closed: {event.error_code} {event.reason_phrase}")
        elif isinstance(event, StreamReset) and event.stream_id in self.streams:
            if not self.streams[event.stream_id]["cancelled"]:
                raise Reset(event.stream_id, event.error_code)
        for part in self.h3.handle_event(event) if self.h3 else ():
            state = self.streams.get(part.stream_id)
            if state is None or state["cancelled"]:
                continue
            if isinstance(part, HeadersReceived):
                state["headers"] = dict(part.headers)
            elif isinstance(part, DataReceived) and part.data:
                state["body"] += part.data
                self.pieces.append((part.stream_id, part.data, arrived))
            state["done"] = state["done"] or part.stream_ended

    def pump_until(self, done, what, patience=None):
        deadline = time.monotonic() + (patience or self.patience)
        while not done():
            if time.monotonic() >= deadline:
                raise AssertionError(f"waited too long for {what}")
            self.pump(deadline)

    def settle(self):
        """Reads until nginx has nothing more to send."""
        deadline = time.monotonic() + self.patience
        quiet = time.monotonic() + QUIET
        while time.monotonic() < quiet:
            # Without a datagram it was a timer of this client, or all of the time is over.
            if self.pump(quiet):
                quiet = time.monotonic() + QUIET
            if time.monotonic() >= deadline:
                raise AssertionError("waited too long for nginx to be quiet")

    def finish_in_silence(self, stream, patience):
        """Reads until this stream has ended, and sends nothing, not even an acknowledgement:
        a datagram from the client could make nginx send what it has kept back."""
        deadline = time.monotonic() + patience
        while not self.streams[stream]["done"]:
            if time.monotonic() >= deadline or not self.receive(deadline):
                raise AssertionError(f"waited too long for the end of stream {stream}")
            self.handle_events(time.monotonic())

    def request(self, path, coding=None):
        """A GET from a client that takes this coding, or with None no coding."""
        stream = self.quic.get_next_available_stream_id()
        headers = [
            (b":method", b"GET"),
            (b":scheme", b"https"),
            (b":authority", HOST.encode()),
            (b":path", path.encode()),
        ]
        if coding:
            headers.append((b"accept-encoding", coding.encode()))
        self.h3.send_headers(stream, headers, end_stream=True)
        self.streams[stream] = {"headers": {}, "body": b"", "done": False, "cancelled": False}
        self.transmit()
        return stream

    def next_data(self, patience=None):
        """The next piece of any body: its stream, its data and when that arrived."""
        self.pump_until(lambda: self.pieces, "body data", patience)
        return self.pieces.popleft()

    def cancel(self, stream):
        """Cancels a response: STOP_SENDING with H3_REQUEST_CANCELLED. The request has been
        acknowledged by then, so QUIC has nothing left to reset in that direction.

        nginx notices at its next write, unlike a reset of an HTTP/2 stream."""
        self.streams[stream]["cancelled"] = True
        self.pieces = collections.deque(part for part in self.pieces if part[0] != stream)
        self.quic.stop_stream(stream, ErrorCode.H3_REQUEST_CANCELLED)
        self.transmit()

    def finish(self, *streams):
        """Reads until these streams have ended; next_data() then has nothing more of them."""
        self.pump_until(lambda: all(self.streams[stream]["done"] for stream in streams), "the end")
        self.pieces = collections.deque(part for part in self.pieces if part[0] not in streams)


class TlsH2(H2):
    """HTTP/2 as test_http2.py speaks it, over TLS, with next_data() and request() as H3's."""

    def __init__(self, port, certificate, patience):
        context = ssl.create_default_context(cafile=str(certificate))
        context.set_alpn_protocols(["h2"])
        plain = socket.create_connection(("127.0.0.1", port), patience)
        plain.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock = context.wrap_socket(plain, server_hostname=HOST)
        self.alpn = self.sock.selected_alpn_protocol()
        self.window = WINDOW
        self.next_id = 1
        self.streams = {}
        self.sock.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
        self.send(SETTINGS, 0, 0, struct.pack("!HI", INITIAL_WINDOW_SIZE, WINDOW))

    def request(self, path, coding=None):
        stream, self.next_id = self.next_id, self.next_id + 2
        # :method GET and :scheme https are whole entries of the static table.
        block = b"\x82\x87" + literal(4, path) + literal(1, HOST)
        if coding:
            block += literal(16, coding)
        self.streams[stream] = {"body": b"", "window": self.window, "done": False, "headers": b""}
        # END_STREAM and END_HEADERS.
        self.send(1, 0x5, stream, block)
        return stream

    def finish(self, *streams):
        while not all(self.streams[stream]["done"] for stream in streams):
            stream, data = super().next_data()
            self.grant(stream, len(data))

    def next_data(self):
        while True:
            stream, data = super().next_data()
            arrived = time.monotonic()
            self.grant(stream, len(data))
            if data:
                return stream, data, arrived
