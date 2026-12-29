"""tools/cdn-check.py against a local origin and a small reverse cache. Needs no nginx."""

import ctypes
import ctypes.util
import gzip
import http.client
import importlib.util
import io
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[2] / "tools" / "cdn-check.py"
spec = importlib.util.spec_from_file_location("cdn_check", TOOL)
cdn_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cdn_check)

BODY = b"".join(b"line %d of a stable resource\n" % number for number in range(400))


def c_library(name):
    return ctypes.CDLL(ctypes.util.find_library(name))


def brotli(data):
    encode = c_library("brotlienc").BrotliEncoderCompress
    encode.argtypes = (
        [ctypes.c_int] * 3 + [ctypes.c_size_t, ctypes.c_char_p] + [ctypes.c_void_p] * 2
    )
    room = ctypes.create_string_buffer(len(data) + 1024)
    size = ctypes.c_size_t(len(room))
    done = encode(5, 22, 0, len(data), data, ctypes.byref(size), room)
    assert done
    return room.raw[: size.value]


def zstd(data):
    encode = c_library("zstd").ZSTD_compress
    encode.restype = ctypes.c_size_t
    encode.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
    encode.argtypes += [ctypes.c_int]
    room = ctypes.create_string_buffer(len(data) + 1024)
    size = encode(room, len(room), data, len(data), 3)
    return room.raw[:size]


ENCODERS = {"gzip": lambda data: gzip.compress(data, mtime=0), "br": brotli, "zstd": zstd}


class Server:
    """One handler function on a loopback port. It gets (method, headers) and returns
    (status, headers, body). Records the paths asked for."""

    def __init__(self, answer):
        self.seen = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                outer.seen.append(self.path)
                status, headers, body = answer(self.command, self.headers)
                try:
                    self.send_response(status)
                    for name, value in headers.items():
                        self.send_header(name, value)
                    if "Content-Length" not in headers and status != 304:
                        self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(body)
                except OSError:
                    pass

            do_HEAD = do_GET

            def log_message(self, *arguments):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/resource"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def origin(body=BODY, etag=True, vary=True):
    """Compresses what the client asks for."""

    def answer(method, headers):
        coding = headers.get("Accept-Encoding", "identity")
        data = ENCODERS[coding](body) if coding in ENCODERS else body
        sent = {}
        if coding in ENCODERS:
            sent["Content-Encoding"] = coding
        if vary:
            sent["Vary"] = "Accept-Encoding"
        if etag:
            sent["ETag"] = f'"{coding}"'
            if headers.get("If-None-Match") == sent["ETag"]:
                return 304, sent, b""
        return 200, sent, data

    return answer


def reverse_cache(upstream, ignores_coding=False, change=None):
    """Fills from the origin server and keeps the answer, keyed on Accept-Encoding, unless told
    to ignore it. change(headers, body) edits what is stored."""
    stored = {}

    def answer(method, headers):
        coding = headers.get("Accept-Encoding", "identity")
        key = None if ignores_coding else coding
        if key not in stored:
            request = urllib.request.Request(upstream.url, headers={"Accept-Encoding": coding})
            # No proxy from the environment, as for the tool.
            direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with direct.open(request, timeout=10) as response:
                kept = {
                    name: value
                    for name, value in response.headers.items()
                    if name in ("Content-Encoding", "Vary", "ETag")
                }
                body = response.read()
            stored[key] = change(kept, body) if change else (kept, body)
        kept, body = stored[key]
        if "ETag" in kept and headers.get("If-None-Match") == kept["ETag"]:
            return 304, kept, b""
        return 200, kept, body

    return answer


def one_slow_response(test, context=None):
    """A server that sends a body without a length a byte at a time. Returns its port."""
    listener = socket.create_server(("127.0.0.1", 0))
    test.addCleanup(listener.close)

    def trickle():
        try:
            client, _ = listener.accept()
            if context:
                client = context.wrap_socket(client, server_side=True)
            with client:
                client.recv(4096)
                client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                for _ in range(100):
                    client.sendall(b"x")
                    time.sleep(0.05)
        except OSError:
            pass

    threading.Thread(target=trickle, daemon=True).start()
    return listener.getsockname()[1]


class CdnCheck(unittest.TestCase):
    def serve(self, answer):
        server = Server(answer)
        self.addCleanup(server.close)
        return server

    def check(self, cdn=None, source=None, **options):
        """Runs the check, returns the exit status, the lines by (endpoint, coding) and the
        whole output."""
        first = self.serve(source or origin())
        second = self.serve(cdn(first) if cdn else reverse_cache(first))
        out = io.StringIO()
        limits = cdn_check.Limits(**{"timeout": 5, "wire": 1 << 20, "decoded": 1 << 20, **options})
        status = cdn_check.run({"origin": first.url, "cdn": second.url}, limits, out)
        text = out.getvalue()
        lines = {tuple(line.split()[:2]): line for line in text.splitlines()[:8]}
        return status, lines, text

    def assertVerdict(self, lines, endpoint, coding, verdict, detail=""):
        line = lines[(endpoint, coding)]
        self.assertEqual(line.split()[2].rstrip(":"), verdict, line)
        self.assertIn(detail, line)

    def test_healthy_cache_passes(self):
        status, lines, text = self.check()
        self.assertEqual(status, 0, text)
        self.assertEqual(text.splitlines()[-1], "result: pass")
        self.assertEqual(len(lines), 8)

    def test_command_line(self):
        first = self.serve(origin())
        second = self.serve(reverse_cache(first))
        done = subprocess.run(
            [sys.executable, TOOL, first.url, second.url],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("result: pass", done.stdout)

    def test_usage_errors(self):
        for arguments in (
            ["ftp://host/a", "http://host/a"],
            ["http://user:secret@host/a", "http://host/a"],
            ["http://host/a b", "http://host/a"],
            ["http://host:x/a", "http://host/a"],
            ["http://host/a"],
            ["http://host/a", "http://host/a", "--timeout", "0"],
            ["http://host/a", "http://host/a", "--timeout", "3000000"],
            ["http://host/a", "http://host/a", "--max-decoded", "-1"],
        ):
            with self.subTest(arguments=arguments):
                done = subprocess.run(
                    [sys.executable, TOOL, *arguments], capture_output=True, text=True, timeout=60
                )
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertNotIn("secret", done.stderr)

    def test_harmless_edge_changes_are_transformations(self):
        def recode(headers, body):
            if headers.get("Content-Encoding") == "gzip":
                body = gzip.compress(BODY, 1, mtime=0)
            return {**headers, "ETag": 'W/"edge"'}, body

        status, lines, text = self.check(lambda o: reverse_cache(o, change=recode))
        self.assertEqual(status, 0, text)
        self.assertVerdict(lines, "cdn", "gzip", "expected-transformation", "other encoded bytes")
        self.assertVerdict(lines, "cdn", "br", "expected-transformation", "other ETag")
        self.assertVerdict(lines, "origin", "gzip", "pass")

    def test_cache_that_ignores_accept_encoding(self):
        status, lines, text = self.check(lambda o: reverse_cache(o, ignores_coding=True))
        self.assertEqual(status, 1, text)
        self.assertVerdict(lines, "cdn", "gzip", "pass")
        for coding in ("br", "zstd", "identity"):
            self.assertVerdict(lines, "cdn", coding, "mismatch", "'gzip' sent to a client")

    def test_corrupted_body(self):
        for coding in ("gzip", "br", "zstd", "identity"):
            for name, damage in (
                ("truncated", lambda body: body[:-5]),
                ("trailing", lambda body: body + b"junk"),
                ("flipped", lambda body: bytes([body[0] ^ 0xFF]) + body[1:]),
            ):
                with self.subTest(coding=coding, damage=name):

                    def change(headers, body, coding=coding, damage=damage):
                        if headers.get("ETag") == f'"{coding}"':
                            body = damage(body)
                        return headers, body

                    status, lines, text = self.check(
                        lambda o, change=change: reverse_cache(o, change=change)
                    )
                    self.assertEqual(status, 1, text)
                    self.assertVerdict(lines, "cdn", coding, "mismatch", "decode")
                    self.assertVerdict(lines, "origin", coding, "pass")

    def test_wrong_cached_variant(self):
        def change(headers, body):
            if headers.get("Content-Encoding") == "br":
                body = brotli(b"an older version")
            return headers, body

        status, lines, text = self.check(lambda o: reverse_cache(o, change=change))
        self.assertEqual(status, 1, text)
        self.assertVerdict(lines, "cdn", "br", "mismatch", "differs from origin identity")

    def test_missing_vary(self):
        def change(headers, body):
            return {name: value for name, value in headers.items() if name != "Vary"}, body

        status, lines, text = self.check(lambda o: reverse_cache(o, change=change))
        self.assertEqual(status, 1, text)
        self.assertVerdict(lines, "cdn", "zstd", "mismatch", "without Vary")
        self.assertVerdict(lines, "cdn", "identity", "pass")

    def test_status_and_validators(self):
        def fixed(status, headers=None):
            return lambda o: lambda method, sent: (status, headers or {}, b"no")

        for status, verdict, code in (
            (404, "mismatch", 1),
            (503, "inconclusive", 3),
            (302, "inconclusive", 3),
        ):
            with self.subTest(status=status):
                code_got, lines, text = self.check(fixed(status))
                self.assertEqual(code_got, code, text)
                self.assertVerdict(lines, "cdn", "br", verdict, f"status {status}")

        def ignores_condition(upstream):
            answer = origin()
            return lambda method, headers: answer(method, {**headers, "If-None-Match": ""})

        status, lines, text = self.check(ignores_condition)
        self.assertEqual(status, 1, text)
        self.assertVerdict(lines, "cdn", "gzip", "mismatch", "own validator")

        status, lines, text = self.check(source=origin(etag=False))
        self.assertEqual(status, 3, text)
        self.assertVerdict(lines, "origin", "gzip", "inconclusive", "no ETag or Last-Modified")

    def test_redirect_is_not_followed(self):
        elsewhere = self.serve(origin())
        location = f"{elsewhere.url}/secret?token=secret"
        status, _, text = self.check(
            lambda o: lambda method, sent: (301, {"Location": location}, b"")
        )
        self.assertEqual(status, 3, text)
        self.assertEqual(elsewhere.seen, [])
        self.assertIn("not followed", text)
        self.assertNotIn("secret", text)

    def test_timeout_and_slow_body(self):
        def silent(method, headers):
            time.sleep(1)
            return 200, {}, BODY

        started = time.monotonic()
        status, lines, text = self.check(lambda o: silent, timeout=0.1)
        self.assertEqual(status, 3, text)
        self.assertVerdict(lines, "cdn", "br", "inconclusive", "within 0.1 s")
        self.assertLess(time.monotonic() - started, 8)

    def assertEndsAtDeadline(self, address):
        started = time.monotonic()
        # Without a length the end of the stream looks like the end of the body.
        with self.assertRaisesRegex(cdn_check.Failed, "within 0.3 s"):
            cdn_check.fetch(address, "GET", {}, cdn_check.Limits(0.3, 1 << 20, 1 << 20))
        self.assertLess(time.monotonic() - started, 3)

    def test_trickled_response_ends_at_the_deadline(self):
        self.assertEndsAtDeadline(f"http://127.0.0.1:{one_slow_response(self)}/")

    def test_tls(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        key, certificate = f"{directory.name}/key", f"{directory.name}/certificate"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1"]
            + ["-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1"]
            + ["-keyout", key, "-out", certificate],
            check=True,
            capture_output=True,
            timeout=60,
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)

        address = f"https://127.0.0.1:{one_slow_response(self, context)}/"
        with self.assertRaisesRegex(cdn_check.Failed, "CERTIFICATE_VERIFY_FAILED"):
            cdn_check.fetch(address, "GET", {}, cdn_check.Limits(5, 1 << 20, 1 << 20))

        address = f"https://127.0.0.1:{one_slow_response(self, context)}/"
        with patch.dict(os.environ, {"SSL_CERT_FILE": certificate}):
            self.assertEndsAtDeadline(address)

    def test_connecting_does_not_use_the_response_time(self):
        server = self.serve(origin())
        connect = http.client.HTTPConnection.connect

        def slow(connection):
            connect(connection)
            time.sleep(0.6)

        with patch.object(http.client.HTTPConnection, "connect", slow):
            reply = cdn_check.fetch(server.url, "GET", {}, cdn_check.Limits(0.5, 1 << 20, 1 << 20))
        self.assertEqual(reply.body, BODY)

    def test_change_before_the_conditional_get_is_no_mismatch(self):
        # From the third request on: after the GET and HEAD of the origin's gzip probe.
        count = []

        def deployed(method, headers):
            count.append(1)
            if len(count) < 4:
                return origin()(method, headers)
            status, sent, body = origin(BODY + b"new")(method, {**headers, "If-None-Match": ""})
            return status, {**sent, "ETag": '"new"'}, body

        status, lines, text = self.check(source=deployed)
        self.assertEqual(status, 3, text)
        self.assertVerdict(lines, "origin", "gzip", "inconclusive", "own validator")

    def test_server_text_is_not_printed(self):
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)

        def garbage():
            client, _ = listener.accept()
            with client:
                client.recv(4096)
                client.sendall(b"secret-token\r\n\r\n")

        threading.Thread(target=garbage, daemon=True).start()
        address = f"http://127.0.0.1:{listener.getsockname()[1]}/"
        with self.assertRaises(cdn_check.Failed) as caught:
            cdn_check.fetch(address, "GET", {}, cdn_check.Limits(5, 1 << 20, 1 << 20))
        self.assertNotIn("secret", str(caught.exception))

    def test_304_without_the_etag(self):
        def dropped(upstream):
            answer = reverse_cache(upstream)

            def without(method, headers):
                status, sent, body = answer(method, headers)
                if status == 304:
                    sent = {name: value for name, value in sent.items() if name != "ETag"}
                return status, sent, body

            return without

        status, lines, text = self.check(dropped)
        self.assertEqual(status, 1, text)
        self.assertVerdict(lines, "cdn", "br", "mismatch", "another ETag or none")

    def test_head_content_length(self):
        def with_length(spelled):
            def upstream_answer(upstream):
                answer = reverse_cache(upstream)

                def changed(method, headers):
                    status, sent, body = answer(method, headers)
                    if method == "HEAD" and "Content-Encoding" not in sent:
                        sent = {**sent, "Content-Length": spelled}
                    return status, sent, body

                return changed

            return upstream_answer

        status, _, text = self.check(with_length(f"000{len(BODY)}"))
        self.assertEqual(status, 0, text)
        status, lines, text = self.check(with_length("5"))
        self.assertEqual(status, 1, text)
        self.assertVerdict(lines, "cdn", "identity", "mismatch", "Content-Length")

    def test_last_modified_is_the_validator_without_an_etag(self):
        stamp = "Mon, 28 Dec 2026 10:00:00 GMT"
        asked = []

        def dated(method, headers):
            status, sent, body = origin(etag=False)(method, headers)
            sent["Last-Modified"] = stamp
            if headers.get("If-Modified-Since") == stamp:
                asked.append(1)
                return 304, sent, b""
            return status, sent, body

        status, _, text = self.check(lambda o: dated, source=dated)
        self.assertEqual(status, 0, text)
        self.assertEqual(len(asked), 8)

    def test_no_identity_body_from_the_origin(self):
        def broken(method, headers):
            if headers.get("Accept-Encoding") == "identity":
                return 500, {}, b""
            return origin()(method, {**headers, "If-None-Match": ""})

        _, lines, _ = self.check(lambda o: origin(), source=broken)
        self.assertVerdict(lines, "origin", "gzip", "inconclusive", "own validator")
        self.assertVerdict(lines, "cdn", "gzip", "inconclusive", "nothing to compare")

    def test_ipv6_address_without_a_port(self):
        used = []

        def refused(address, *arguments, **options):
            used.append(address)
            raise ConnectionRefusedError

        with patch.object(socket, "create_connection", refused):
            for url, default in (("http://[2001:db8::80]/a", 80), ("https://[::1]/a", 443)):
                with self.assertRaises(cdn_check.Failed):
                    cdn_check.fetch(url, "GET", {}, cdn_check.Limits(1, 100, 100))
                self.assertEqual(used[-1][1], default)
        self.assertEqual(used[0][0], "2001:db8::80")

    def test_short_body_is_not_complete(self):
        def short(method, headers):
            return 200, {"Content-Length": "100"}, b"short"

        server = self.serve(short)
        with self.assertRaisesRegex(cdn_check.Failed, "before the whole body"):
            cdn_check.fetch(server.url, "GET", {}, cdn_check.Limits(5, 1 << 20, 1 << 20))

    def test_size_limits(self):
        status, lines, text = self.check(wire=1000)
        self.assertEqual(status, 3, text)
        self.assertVerdict(lines, "origin", "identity", "inconclusive", "--max-bytes")

        status, lines, text = self.check(source=origin(bytes(1 << 19)), decoded=1 << 16)
        self.assertEqual(status, 3, text)
        for coding in ("gzip", "br", "zstd", "identity"):
            self.assertVerdict(lines, "origin", coding, "inconclusive", "decompression bomb")

    def test_decoders_at_the_limit(self):
        for coding, encode in ENCODERS.items():
            with self.subTest(coding=coding):
                data = encode(BODY)
                self.assertEqual(cdn_check.decode(coding, data, len(BODY)), BODY)
                with self.assertRaises(cdn_check.TooLarge):
                    cdn_check.decode(coding, data, len(BODY) - 1)
                with self.assertRaises(cdn_check.Corrupt):
                    cdn_check.decode(coding, b"", len(BODY))
        twice = ENCODERS["gzip"](b"a") + ENCODERS["gzip"](b"b")
        self.assertEqual(cdn_check.decode("gzip", twice, 2), b"ab")
        with self.assertRaises(cdn_check.TooLarge):
            cdn_check.decode("gzip", ENCODERS["gzip"](b"") * 1001, 2)

    def test_missing_decoder_is_inconclusive(self):
        real = cdn_check.library
        with patch.object(cdn_check, "library", lambda coding: None):
            status, lines, text = self.check()
        self.assertIs(cdn_check.library, real)
        self.assertEqual(status, 3, text)
        for endpoint in ("origin", "cdn"):
            for coding in ("br", "zstd"):
                self.assertVerdict(lines, endpoint, coding, "inconclusive", "no decoder")
            self.assertVerdict(lines, endpoint, "gzip", "pass")

    def test_changing_resource_is_inconclusive(self):
        count = []

        def changing(method, headers):
            count.append(1)
            return origin(BODY + b"%d" % len(count))(method, headers)

        status, _, text = self.check(source=changing)
        self.assertEqual(status, 3, text)
        self.assertIn("no stable resource", text)

    def test_change_during_the_probes_is_no_mismatch(self):
        # A new version from the second request on, then from the one after the origin's
        # gzip, br and zstd probes, three requests each.
        for first_new in (2, 11):
            with self.subTest(first_new=first_new):
                count = []

                def deployed(method, headers, count=count, first_new=first_new):
                    count.append(1)
                    return origin(BODY + b"new" * (len(count) >= first_new))(method, headers)

                status, _, text = self.check(source=deployed)
                self.assertEqual(status, 3, text)
                self.assertNotIn(": mismatch", text.split("cdn ")[0])
                self.assertIn("no stable resource", text)

    def test_unstable_origin_does_not_hide_a_header_mismatch(self):
        count = []

        def changing(method, headers):
            count.append(1)
            return origin(BODY + b"%d" % len(count), vary=False)(method, headers)

        status, lines, text = self.check(source=changing)
        self.assertEqual(status, 1, text)
        self.assertVerdict(lines, "origin", "br", "mismatch", "without Vary")


if __name__ == "__main__":
    unittest.main()
