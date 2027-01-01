"""Compression over HTTP/3: a QUIC connection, NDJSON records that the client decodes one
by one before the upstream sends the next, streams side by side, a cancelled one, responses
that fail, and the latency of the records next to HTTP/2.

Needs nginx with --with-http_v3_module and the client of http3-requirements.txt:
ci/run.sh http3 makes both.
"""

import json
import os
import socket
import statistics
import subprocess
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import harness
from aioquic.h3.connection import ErrorCode
from codings import decoder, unpack
from h3client import H3, HOST, NoQuic, TlsH2
from harness import Nginx, Upstream, free_port, wait_for, web_root
from test_http2 import PLAIN, Late, Reset, Silent

# Long enough for a loaded host.
PATIENCE = 60
# How long a withheld record is waited for. Nothing is sent meanwhile, so more time would
# not change the outcome.
WITHHELD = 3
# For what must not wait for another stream. Less than the idle timeout of the connection.
SOON = 30
CODINGS = ("gzip", "br", "zstd", None)
RECORDS = 6
ROUNDS = 5
PAGE = b"<p>an ordinary page</p>\n" * 200
ROOT = Path(__file__).resolve().parents[2]


def name(coding):
    return coding or "identity"


class Records:
    """A route that sends NDJSON records, each only after the one before was released.

    The argument is the name of one response; open() makes it known.
    """

    def __init__(self):
        self.responses = {}
        self.number = 0

    def open(self, label):
        self.number += 1
        key = f"{label}-{self.number}"
        self.responses[key] = {
            "lines": [
                (json.dumps({"key": key, "n": n, "pad": os.urandom(40).hex()}) + "\n").encode()
                for n in range(RECORDS)
            ],
            "release": threading.Semaphore(0),
            "sent": 0,
            "written": 0,
            "timed_out": False,
        }
        return key

    def __call__(self, request):
        response = self.responses[request.argument]
        request.start(
            headers={"Transfer-Encoding": "chunked", "Content-Type": "application/x-ndjson"}
        )
        for line in response["lines"]:
            # Before the write: the client must never see a record that is not counted.
            response["sent"] += 1
            request.chunk(line)
            response["written"] += 1
            # Longer than the client waits, so that its failure says what did not happen.
            if not response["release"].acquire(timeout=2 * PATIENCE):
                response["timed_out"] = True
                request.close_connection = True
                return
        request.chunk(b"")


class Reader:
    """Turns the pieces of one response body back into its records."""

    def __init__(self, records, key, coding):
        self.response = records.responses[key]
        self.unpack = decoder(coding).decompress if coding else bytes
        self.pending = b""
        self.times = []

    def feed(self, data, arrived):
        """The records that are complete now: each must be the one the upstream waits on."""
        self.pending += self.unpack(data)
        count = 0
        while b"\n" in self.pending:
            line, _, self.pending = self.pending.partition(b"\n")
            number = len(self.times)
            if line + b"\n" != self.response["lines"][number]:
                raise AssertionError(f"record {number} differs: {line[:80]!r}")
            if self.response["sent"] != number + 1:
                raise AssertionError(f"record {number + 1} was sent before {number} was decoded")
            self.times.append(arrived)
            count += 1
        return count

    def whole(self, body, coding):
        """The finished body is every record and nothing more, in one complete stream."""
        if unpack(body, coding) != b"".join(self.response["lines"]):
            raise AssertionError("the body is not exactly the records of the upstream")

    def release(self):
        self.response["release"].release()


def certificate(root):
    key, cert = root / "key.pem", root / "cert.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1"]
        + ["-nodes", "-days", "2", "-subj", f"/CN={HOST}"]
        + ["-addext", f"subjectAltName=DNS:{HOST}", "-keyout", key, "-out", cert],
        check=True,
        capture_output=True,
    )
    return cert, key


def setUpModule():
    global cert, records, late, silent, upstream, server, tcp_only, access_log, tcp_log
    root = web_root({"page.html": PAGE}, unittest.addModuleCleanup)
    # Not in the document root: the server must not give out its key.
    cert, key = certificate(web_root({}, unittest.addModuleCleanup))
    records = Records()
    late = Late()
    silent = Silent()
    upstream = Upstream(
        {"records": records, "late": late, "silent": silent}, unittest.addModuleCleanup
    )
    access_log, tcp_log = root / "access.log", root / "tcp.log"
    proxy = f"proxy_pass http://127.0.0.1:{upstream.port};"

    def start(log, **options):
        return Nginx(
            f"""
            http2 on;
            ssl_certificate {cert};
            ssl_certificate_key {key};
            ssl_protocols TLSv1.3;
            autocompress on;
            autocompress_codings zstd br gzip;
            gzip_types application/x-ndjson;
            # Longer than the client waits too: a stream that is held open stays open.
            proxy_read_timeout {2 * PATIENCE}s;
            access_log {log} protocol;
            location /records/ {{ {proxy} proxy_buffering off; }}
            # For the control: nginx keeps the records until its buffer is full.
            location /held/ {{ rewrite ^/held/(.*) /records/$1 break; {proxy} }}
            # What cannot be unpacked.
            location /late/ {{ autocompress_decompress on; {proxy} proxy_buffering off; }}
            location = /with_a_part.html {{ alias {root}/page.html; add_after_body /late/cut; }}
            location /late/nonsense {{
                autocompress_decompress on;
                proxy_cache kept;
                proxy_cache_valid 1m;
                {proxy}
            }}
            # For a client that leaves while the upstream says nothing.
            location /gone/passed/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}
            location /gone/kept/ {{
                proxy_pass http://127.0.0.1:{upstream.port}/;
                proxy_cache kept;
                proxy_cache_valid 200 1h;
                proxy_cache_key $uri;
                add_header X-Cache $upstream_cache_status;
            }}
            """,
            root,
            unittest.addModuleCleanup,
            listen="ssl",
            outer=f"""
            log_format protocol "$server_protocol $uri $sent_http_content_encoding";
            proxy_cache_path {log}.kept keys_zone=kept:1m;
            """,
            **options,
        )

    server = start(access_log, quic=True)
    # The same, without QUIC.
    tcp_only = start(tcp_log)


def require_h3(alpn, protocols):
    """What proves HTTP/3: the client's ALPN, and $server_protocol of every request."""
    if alpn != "h3":
        raise AssertionError(f"the client's connection is not HTTP/3: ALPN {alpn!r}")
    if not protocols or set(protocols) != {"HTTP/3.0"}:
        raise AssertionError(f"nginx did not serve all of it over HTTP/3: {protocols}")


def log_lines(path, count):
    """The log, once it has this many lines: nginx writes one when a request ends."""
    wait_for(lambda: len(path.read_text().splitlines()) >= count, f"{count} log lines", PATIENCE)
    return [line.split() for line in path.read_text().splitlines()]


def events(start):
    """How often a compressor was given back since then."""
    return sum("compressor returned" in message for message in server.module_log(start))


def settled(start):
    """Whether every compressor since then is back and no response counts for memory."""
    log = server.module_log(start)
    taken = sum(line.startswith(("compressor created", "compressor reused")) for line in log)
    returned = sum(line.startswith("compressor returned") for line in log)
    counts = [line for line in log if line.startswith("other responses take")]
    return taken == returned == len(counts) > 0 and counts[-1] == "other responses take 0 bytes"


class Http3(unittest.TestCase):
    def setUp(self):
        access_log.write_text("")

    def connect(self, kind=H3, port=None):
        client = kind(port or server.port, cert, PATIENCE)
        self.addCleanup(client.close)
        return client

    def test_quic_is_negotiated(self):
        client = self.connect()
        stream = client.request("/page.html", "gzip")
        client.finish(stream)
        headers = client.streams[stream]["headers"]
        self.assertEqual((headers[b":status"], headers[b"content-encoding"]), (b"200", b"gzip"))
        self.assertEqual(decoder("gzip").decompress(client.streams[stream]["body"]), PAGE)
        require_h3(client.alpn, [line[0] for line in log_lines(access_log, 1)])

    def test_the_key_is_not_served(self):
        client = self.connect()
        stream = client.request("/key.pem")
        client.finish(stream)
        self.assertEqual(client.streams[stream]["headers"][b":status"], b"404")

    def release_until_given_back(self, client, reader, start):
        """Releases records of a cancelled stream until its compressor is returned.

        nginx learns of the cancel when it next writes, and a record can reach it before
        the STOP_SENDING does, so one more record may be needed. Too few are released to
        complete the response, which would return the compressor without a cancel.
        """
        deadline = time.monotonic() + PATIENCE
        for _ in range(RECORDS - 2):
            reader.release()
            again = min(time.monotonic() + 1, deadline)
            while time.monotonic() < again:
                if events(start) == 1:
                    return
                client.pump(again)
        wait_for(lambda: events(start) == 1, "the cancelled stream's compressor", PATIENCE)

    def whole_page(self, client, start):
        stream = client.request("/page.html", "gzip")
        client.finish(stream)
        self.assertEqual(decoder("gzip").decompress(client.streams[stream]["body"]), PAGE)
        wait_for(lambda: settled(start), "all memory to come back", SOON)

    def stored(self, client, path, coding, size):
        """The cache has all of it, not what the client that left got."""

        def hit():
            stream = client.request(path, coding)
            client.finish(stream)
            state = client.streams[stream]
            if state["headers"].get(b"x-cache") != b"HIT":
                return False
            self.assertTrue(unpack(state["body"], coding) == PLAIN[:size])
            return True

        wait_for(hit, "the whole response in the cache", SOON)

    def test_stop_sending_while_the_upstream_is_silent(self):
        """The client wants no more of one response, and keeps the connection. nginx then
        calls no body filter, and the compressor and its memory must come back all the
        same."""
        worker = server.worker()
        for location in ("passed", "kept"):
            for coding in ("gzip", "br", "zstd"):
                with self.subTest(location=location, coding=coding):
                    self.stop_sending(location, coding)
                    self.assertEqual(server.worker(), worker)

    def stop_sending(self, location, coding):
        size = 1 << 16
        path = f"/gone/{location}/silent/{location}-{coding}"
        sent, end = silent.open(f"{location}-{coding}", size)
        self.addCleanup(end.set)
        start = len(server.module_log())
        client = self.connect()
        stream = client.request(path, coding)
        self.assertTrue(sent.wait(PATIENCE))
        wait_for(
            lambda: any(
                line.startswith(("compressor created", "compressor reused"))
                for line in server.module_log(start)
            ),
            "the compressor to run",
            PATIENCE,
        )
        # nginx has sent what it has, and waits for the upstream.
        client.settle()
        self.assertFalse(settled(start))
        client.cancel(stream)

        def given_back():
            client.pump(time.monotonic() + 0.05)
            return settled(start)

        wait_for(given_back, "the compressor and its memory", SOON)
        # The upstream has not ended: nothing else can have given it back.
        self.assertFalse(end.is_set())
        self.whole_page(client, start)
        end.set()
        wait_for(
            lambda: path in access_log.read_text().split(),
            "the end of the request",
            SOON,
        )
        self.whole_page(client, start)
        if location == "kept":
            self.stored(client, path, coding, size)
            wait_for(lambda: settled(start), "all memory to come back", SOON)

    def test_each_record_arrives_before_the_next_is_sent(self):
        """All codings on one connection, with a cancelled stream and an ordinary request."""
        start = len(server.module_log())
        client = self.connect()
        readers, live = {}, {}
        for coding in CODINGS:
            key = records.open(name(coding))
            stream = client.request(f"/records/{key}", coding)
            readers[stream], live[stream] = Reader(records, key, coding), coding
        key = records.open("cancelled")
        cancelled = client.request(f"/records/{key}", "gzip")
        readers[cancelled] = Reader(records, key, "gzip")

        # Every stream up to its first record, and no release: all are in the middle.
        while any(not reader.times for reader in readers.values()):
            stream, data, arrived = client.next_data()
            readers[stream].feed(data, arrived)
        self.assertEqual(events(start), 0)

        client.cancel(cancelled)
        self.release_until_given_back(client, readers[cancelled], start)

        ordinary = client.request("/page.html", "br")
        client.finish(ordinary)
        self.assertEqual(decoder("br").decompress(client.streams[ordinary]["body"]), PAGE)
        # It was answered while the others were still open, which hold their compressors.
        self.assertFalse(any(client.streams[stream]["done"] for stream in live))

        for stream in live:
            readers[stream].release()
        while any(len(readers[stream].times) < RECORDS for stream in live):
            stream, data, arrived = client.next_data()
            for _ in range(readers[stream].feed(data, arrived)):
                readers[stream].release()
        client.finish(*live)

        for stream, coding in live.items():
            headers = client.streams[stream]["headers"]
            self.assertEqual(headers[b":status"], b"200", name(coding))
            self.assertEqual(
                headers.get(b"content-encoding"), coding.encode() if coding else None, name(coding)
            )
            readers[stream].whole(client.streams[stream]["body"], coding)
            self.assertFalse(readers[stream].response["timed_out"], name(coding))
        # The ordinary page, the four streams and the cancelled one.
        require_h3(client.alpn, [line[0] for line in log_lines(access_log, len(live) + 2)])

    def reset_beside_an_idle_stream(self, path, before_the_end):
        """That response fails while the upstream of a stream next to it is silent, and so is
        the client. Its reset comes all the same, and the other stream goes on to its end.

        nginx must not end the stream instead: the client would take the part for the whole.
        """
        client = self.connect()
        key = records.open("beside")
        beside = client.request(f"/records/{key}", "gzip")
        reader = Reader(records, key, "gzip")
        while not reader.times:
            _, data, arrived = client.next_data()
            reader.feed(data, arrived)
        failing = client.request(path, "gzip")
        before_the_end(client, failing)
        client.settle()
        late.end.release()
        with self.assertRaises(Reset) as caught:
            client.finish_in_silence(failing, SOON)
        self.assertEqual(
            (caught.exception.stream, caught.exception.code),
            (failing, ErrorCode.H3_INTERNAL_ERROR),
        )
        self.assertEqual((len(reader.times), client.streams[beside]["done"]), (1, False))
        for _ in range(RECORDS):
            reader.release()
        client.finish(beside)
        reader.whole(client.streams[beside]["body"], "gzip")
        self.assertFalse(reader.response["timed_out"])
        require_h3(client.alpn, [line[0] for line in log_lines(access_log, 2)])

    def test_the_reset_does_not_wait_for_another_stream(self):
        """All that nginx has of the response is out when the end shows that it is cut off."""

        def read_all(client, failing):
            stream, data, _ = client.next_data()
            self.assertEqual(stream, failing)
            self.assertTrue(data)

        self.reset_beside_an_idle_stream("/late/cut", read_all)

    def test_the_reset_does_not_wait_when_a_part_of_the_page_fails(self):
        """The page itself is compressed, and is whole. The response that nginx adds is not."""
        self.reset_beside_an_idle_stream(
            "/with_a_part.html", lambda client, _failing: client.next_data()
        )

    def test_the_reset_does_not_wait_when_nginx_reads_on_for_its_cache(self):
        """The response fails long before nginx ends the request."""
        start = len(server.module_log())

        def failed(_client, _failing):
            wait_for(
                lambda: any("cannot unpack" in line for line in server.module_log(start)),
                "the failure",
                PATIENCE,
            )

        self.reset_beside_an_idle_stream("/late/nonsense", failed)

    def test_control_withheld_flush_is_seen(self):
        """Without the flush the first record does not arrive, though the upstream sent it.

        Only for the codings: identity has no encoder that could hold a record back.
        """
        client = self.connect()
        for coding in filter(None, CODINGS):
            with self.subTest(coding=name(coding)):
                key = records.open(f"held-{name(coding)}")
                stream = client.request(f"/held/{key}", coding)
                reader = Reader(records, key, coding)
                wait_for(
                    lambda response=reader.response: response["written"] == 1,
                    "the first record",
                    PATIENCE,
                )
                with self.assertRaisesRegex(AssertionError, "waited too long for body data"):
                    while not reader.times:
                        part, data, arrived = client.next_data(WITHHELD)
                        self.assertEqual(part, stream)
                        reader.feed(data, arrived)
                self.assertEqual(reader.times, [])
                # The response is sound: it was only held back.
                for _ in range(RECORDS):
                    reader.release()
                client.finish(stream)
                reader.whole(client.streams[stream]["body"], coding)

    def test_control_a_server_without_quic_is_rejected(self):
        with self.assertRaises(NoQuic):
            H3(tcp_only.port, cert, WITHHELD)
        # The server is up: it answers over HTTP/2, and that does not pass for HTTP/3.
        tcp_log.write_text("")
        client = self.connect(TlsH2, tcp_only.port)
        stream = client.request("/page.html")
        client.finish(stream)
        protocols = [line[0] for line in log_lines(tcp_log, 1)]
        self.assertEqual((client.alpn, protocols), ("h2", ["HTTP/2.0"]))
        for alpn, served in (("h2", protocols), ("h3", protocols), ("h3", ["HTTP/1.1"])):
            with self.assertRaises(AssertionError):
                require_h3(alpn, served)

    def test_a_port_in_use_for_udp_is_not_given_out(self):
        port = free_port()
        with mock.patch.object(harness, "PORTS", [port]):
            with socket.socket(type=socket.SOCK_DGRAM) as taken:
                # Bound while the claim is still held, so no other test can take the port.
                taken.bind(("127.0.0.1", port))
                harness._claims.pop(port).close()
                with self.assertRaisesRegex(RuntimeError, "no free port"):
                    free_port()
            self.assertEqual(free_port(), port)
            harness._claims.pop(port).close()

    def test_record_latency(self):
        """First-record and record-to-record times, HTTP/3 next to HTTP/2, over TLS.

        Numbers for a reader, without a verdict: only the records are checked. A gap is
        from one decoded record to the next, so it includes the release of the upstream.
        """
        results = []
        clients = {"h2": self.connect(TlsH2), "h3": self.connect()}
        for protocol, client in clients.items():
            self.assertEqual(client.alpn, protocol)
            for coding in CODINGS:
                first, gaps = [], []
                for _ in range(ROUNDS):
                    key = records.open(f"{protocol}-{name(coding)}")
                    reader = Reader(records, key, coding)
                    started = time.monotonic()
                    stream = client.request(f"/records/{key}", coding)
                    while len(reader.times) < RECORDS:
                        part, data, arrived = client.next_data()
                        self.assertEqual(part, stream)
                        for _ in range(reader.feed(data, arrived)):
                            reader.release()
                    client.finish(stream)
                    reader.whole(client.streams[stream]["body"], coding)
                    first.append(1000 * (reader.times[0] - started))
                    gaps.extend(
                        1000 * (b - a) for a, b in zip(reader.times, reader.times[1:], strict=False)
                    )
                results.append(
                    {
                        "protocol": protocol,
                        "coding": name(coding),
                        "first_record_ms": [round(value, 3) for value in first],
                        "first_record_median_ms": round(statistics.median(first), 3),
                        "inter_record_ms": [round(value, 3) for value in gaps],
                        "inter_record_median_ms": round(statistics.median(gaps), 3),
                    }
                )
        lines = log_lines(access_log, len(results) * ROUNDS)
        require_h3("h3", [line[0] for line in lines if "/records/h3-" in line[1]])
        self.assertEqual({line[0] for line in lines if "/records/h2-" in line[1]}, {"HTTP/2.0"})
        report = {
            "server": os.environ.get("NGINX", "mainline"),
            "rounds": ROUNDS,
            "records": RECORDS,
            "results": results,
        }
        path = ROOT / "target/http3-latency.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=1) + "\n")
        for result in results:
            print(
                f"\n{result['protocol']} {result['coding']}: first record "
                f"{result['first_record_median_ms']} ms, between records "
                f"{result['inter_record_median_ms']} ms (medians)",
                end="",
            )
        print(f"\nlatency-json: {path}")


if __name__ == "__main__":
    unittest.main()
