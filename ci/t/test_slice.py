"""A large body must not hold up the other connections of the worker: the filter pauses, and
goes on when nginx's event loop comes back. For gzip, and for the coding that CODING names.
"""

import os
import random
import re
import signal
import socket
import struct
import threading
import unittest

from codings import ACCEPT, CODING, TUNED, decoder, unpack
from harness import Nginx, Response, Upstream, connect, fetch, read_all, wait_for, web_root

MIB = 1 << 20
# Hex digits, which are hard work, and in one buffer: nginx gives the filter all of it at once.
DATA = random.Random(1).randbytes(8 * MIB).hex().encode()
SMALL = b"small page " * 100
# What the upstream of /waits/ sends before it waits for the client.
EARLY = 4 * MIB

go_on = threading.Semaphore(0)


def large(request):
    request.reply(DATA)


def chunked(request):
    request.chunks([DATA[: 8 * MIB], DATA[8 * MIB :]])


def waits(request):
    """Sends the rest once the client has unpacked most of what came before."""
    request.start_chunked()
    request.chunk(DATA[:EARLY])
    go_on.acquire(timeout=60)
    request.chunk(DATA[EARLY:])
    request.chunk(b"")


class FastCgi:
    """An application that sends DATA. As much of the protocol as nginx needs for that."""

    STDIN, STDOUT, END_REQUEST = 5, 6, 3

    def __init__(self, add_cleanup):
        self.listener = socket.create_server(("127.0.0.1", 0))
        add_cleanup(self.listener.close)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            with sock, sock.makefile("rb") as stream:
                # The request ends with an empty record for its body.
                while True:
                    _, kind, _, length, padding, _ = struct.unpack("!BBHHBB", stream.read(8))
                    stream.read(length + padding)
                    if kind == self.STDIN and not length:
                        break
                body = b"Content-Type: text/html\r\n\r\n" + DATA
                for start in range(0, len(body), 32768):
                    self.record(sock, self.STDOUT, body[start : start + 32768])
                self.record(sock, self.STDOUT, b"")
                self.record(sock, self.END_REQUEST, bytes(8))

    @staticmethod
    def record(sock, kind, data):
        sock.sendall(struct.pack("!BBHHBB", 1, kind, 1, len(data), 0, 0) + data)


def setUpModule():
    global nginx
    root = web_root({"large.html": DATA, "small.html": SMALL}, unittest.addModuleCleanup)
    upstream = Upstream(
        {"large": large, "chunked": chunked, "waits": waits}, unittest.addModuleCleanup
    )
    application = FastCgi(unittest.addModuleCleanup)
    up = f"proxy_pass http://127.0.0.1:{upstream.port}/;"
    # The buffers are large, so that not nginx makes the pauses. nginx also holds back one that
    # is not full: however slowly the upstream sends, the filter gets 1 MiB of the body at once,
    # which takes the compressor longer than its time slice.
    nginx = Nginx(
        f"""
        {TUNED}
        gzip_http_version 1.0;
        gzip_buffers 64 256k;
        output_buffers 1 32m;
        location /proxy/ {{ {up} proxy_buffers 16 1m; proxy_busy_buffers_size 8m; }}
        location /flushed/ {{ {up} proxy_buffering off; }}
        location /no_buffer/ {{
            {up}
            gzip_no_buffer on;
            # nginx itself holds back one that is not full.
            proxy_buffers 256 32k;
            proxy_busy_buffers_size 7m;
        }}
        location /fastcgi {{
            fastcgi_pass 127.0.0.1:{application.port};
            fastcgi_buffers 16 1m;
            fastcgi_busy_buffers_size 8m;
        }}
        location /small_buffers {{ fastcgi_pass 127.0.0.1:{application.port}; }}
        """,
        root,
        unittest.addModuleCleanup,
    )


class Slice(unittest.TestCase):
    def pauses(self, start):
        """How many bytes there were in each slice since then."""
        log = "\n".join(nginx.module_log(start))
        return [int(size) for size in re.findall(r"pause after (\d+) bytes", log)]

    def test_body_is_whole_after_many_pauses(self):
        for path in ("/large.html", "/proxy/large", "/proxy/chunked", "/fastcgi"):
            with self.subTest(path):
                start = len(nginx.module_log())
                self.assertTrue(unpack(fetch(nginx.port, path, ACCEPT).body) == DATA)
                self.assertGreater(len(self.pauses(start)), 5)

    def test_without_large_buffers(self):
        """nginx has little of the body at a time then. How often the filter pauses depends on how
        fast the upstream sends, and there may be no pause."""
        for path in ("/flushed/large", "/flushed/chunked", "/small_buffers"):
            with self.subTest(path):
                self.assertTrue(unpack(fetch(nginx.port, path, ACCEPT).body) == DATA)

    def test_other_connections_get_their_turn(self):
        """Without the pause the filter would compress all of the large body in one go: nginx
        has it in one buffer, and there are enough output buffers."""
        socks = [socket.create_connection(("127.0.0.1", nginx.port), 30) for _ in range(11)]
        for sock in socks:
            self.addCleanup(sock.close)
        large_sock, *others = socks
        # nginx has accepted them once it answers a later one.
        self.assertEqual(unpack(fetch(nginx.port, "/small.html", ACCEPT).body), SMALL)
        worker = nginx.worker()
        headers = {"Host": "test", **ACCEPT, "Connection": "close"}
        lines = "".join(f"{name}: {value}\r\n" for name, value in headers.items())

        def stopped():
            with open(f"/proc/{worker}/stat") as stat:
                return stat.read().rpartition(")")[2].split()[0] == "T"

        start = len(nginx.module_log())
        # All requests are there when nginx goes on, the large one first, however slow this
        # process is: nginx takes them up in this order.
        os.kill(worker, signal.SIGSTOP)
        try:
            wait_for(stopped, "the worker to stop", 60)
            large_sock.sendall(f"GET /large.html HTTP/1.1\r\n{lines}\r\n".encode())
            for sock in others:
                sock.sendall(f"GET /small.html HTTP/1.1\r\n{lines}\r\n".encode())
        finally:
            os.kill(worker, signal.SIGCONT)
        bodies = []
        reader = threading.Thread(target=lambda: bodies.append(read_all(large_sock)))
        reader.start()
        self.addCleanup(reader.join)
        for sock in others:
            head = read_all(sock).partition(b"\r\n\r\n")[0] + b"\r\n"
            self.assertTrue(head.startswith(b"HTTP/1.1 200 "), head)
            self.assertIn(b"\r\nContent-Encoding: %b\r\n" % CODING.encode(), head)
        reader.join()
        self.assertTrue(bodies, "the large response failed, see the output above")
        self.assertTrue(unpack(Response(bodies[0]).body) == DATA)
        log = nginx.module_log(start)
        # Only the large response has buffers of this size, and only that is long enough to
        # pause. Without a pause they come one right after the other.
        large_one = [
            n
            for n, line in enumerate(log)
            if re.match(r"output buffer \d+, 262144|pause after", line)
        ]
        between = log[large_one[0] : large_one[-1]]
        served = sum("compressor returned" in line for line in between)
        self.assertGreaterEqual(served, len(others))

    def test_client_that_leaves_during_a_pause(self):
        """nginx still has the event of the pause then. Valgrind sees what is used after it
        was freed."""
        for _ in range(10):
            begin = len(nginx.module_log())
            sock = connect(nginx.port, "/large.html", ACCEPT)
            wait_for(lambda first=begin: self.pauses(first), "a pause", 60)
            # A reset, so that nginx finds out at the next write.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.close()
            wait_for(
                lambda first=begin: "returned" in "\n".join(nginx.module_log(first)),
                "the compressor",
                60,
            )
        start = len(nginx.module_log())
        self.assertEqual(unpack(fetch(nginx.port, "/small.html", ACCEPT).body), SMALL)

        def left():
            log = "\n".join(nginx.module_log(start))
            return re.findall(r"other responses take (\d+) bytes", log)

        wait_for(left, "the small response's compressor", 60)
        # The last line is that of the small response: nothing of the large ones is counted.
        self.assertEqual(left()[-1], "0")

    def test_no_buffer_and_an_upstream_that_waits(self):
        """Fails with a pause here: what is left of the input would wait with the upstream."""
        # HTTP/1.0: the body is the bare stream.
        with connect(nginx.port, "/no_buffer/waits", ACCEPT, version="1.0") as sock:
            try:
                head = b""
                while b"\r\n\r\n" not in head:
                    part = sock.recv(1)
                    self.assertTrue(part, "the header ended before its blank line")
                    head += part
                stream = decoder()
                plain = b""
                # The compressor itself can hold up to a window.
                while len(plain) < EARLY - MIB:
                    part = sock.recv(65536)
                    self.assertTrue(part, "the response ended early")
                    plain += stream.decompress(part)
            finally:
                go_on.release()
            plain += stream.decompress(read_all(sock))
        self.assertTrue(stream.eof)
        self.assertTrue(plain == DATA)


if __name__ == "__main__":
    unittest.main()
