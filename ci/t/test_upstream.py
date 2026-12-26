"""An upstream that compresses by itself. "autocompress on" lets it: the upstream gets the
Accept-Encoding of the client, letter for letter, and what it compresses goes on as it is. With
the line of the README for the upstream it sends the plain body, and the module chooses.

The upstreams are a second nginx with "gzip on", and an application for the other protocols.
Both send back the Accept-Encoding that they got, as X-Got.
"""

import contextlib
import gzip
import itertools
import re
import socket
import struct
import threading
import time
import unittest
from unittest.mock import Mock, patch

from codings import unpack
from harness import Nginx, fetch, wait_for, web_root
from test_autocompress import PAGE, README

BROWSER = "gzip, deflate, br, zstd"
CLIENT = (("Accept-Encoding", BROWSER),)
CGI_GZIP = gzip.compress(PAGE, mtime=1)
REQUIRED_ACCEPT = "gzip;q=1.0,  BR;q=0.3"
FIXTURE_AUTHORIZATION = "Fixture AC55-forwarding"


class Application:
    """PAGE over FastCGI, uwsgi or SCGI, with gzip if the client takes it, as PHP does with
    zlib.output_compression. As much of the protocols as nginx needs for that."""

    def __init__(self, protocol, add_cleanup):
        self.answer = getattr(self, protocol)
        # For close(): the connection that the worker answers now, if any.
        self.lock, self.active, self.closing = threading.Lock(), None, False
        self.worker = threading.Thread(target=self.serve, daemon=True)
        self.listener = socket.create_server(("127.0.0.1", 0))
        add_cleanup(self.close)
        self.port = self.listener.getsockname()[1]
        self.worker.start()

    def close(self):
        try:
            # Closing the descriptor alone does not wake a blocked accept on Linux.
            self.listener.shutdown(socket.SHUT_RDWR)
        finally:
            self.listener.close()
            # A request that never ends must not hold close(). A slow one may take its time.
            with self.lock:
                self.closing = True
                if self.active:
                    # The client may have reset the connection already.
                    with contextlib.suppress(OSError):
                        self.active.shutdown(socket.SHUT_RDWR)
            if self.worker.ident is not None:
                self.worker.join(timeout=5)
                if self.worker.is_alive():
                    raise TimeoutError("upstream fixture worker did not stop")

    def serve(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            with sock, sock.makefile("rb") as stream:
                with self.lock:
                    if self.closing:
                        return
                    self.active = sock
                try:
                    self.answer(sock, stream)
                except (OSError, ValueError, struct.error):
                    # What a request that close() cut short does. Any other time it is a fault.
                    if not self.closing:
                        raise
                finally:
                    with self.lock:
                        self.active = None

    @staticmethod
    def page(params):
        accept = params.get(b"HTTP_ACCEPT_ENCODING")
        head = b"Status: 200 OK\r\nContent-Type: text/html\r\nVary: Accept-Encoding\r\n"
        head += b"X-Got: %s\r\n" % (b"nothing" if accept is None else b"<%s>" % accept)
        head += b"X-Other: %s\r\n" % params.get(b"OTHER", b"")
        if b"gzip" in (accept or b""):
            return head + b"Content-Encoding: gzip\r\n\r\n" + CGI_GZIP
        return head + b"\r\n" + PAGE

    def fastcgi(self, sock, stream):
        data, params = b"", {}
        while True:
            _, kind, _, length, padding, _ = struct.unpack("!BBHHBB", stream.read(8))
            content = stream.read(length)
            stream.read(padding)
            if kind == 4:
                data += content
            elif kind == 5 and not length:
                break
        while data:
            sizes = []
            for _ in "kv":
                long = data[0] >> 7
                raw_size = int.from_bytes(data[: 4 if long else 1], "big")
                sizes.append(raw_size & (0x7FFFFFFF if long else 127))
                data = data[4 if long else 1 :]
            key, value = sizes
            params[data[:key]] = data[key : key + value]
            data = data[key + value :]
        page = self.page(params)
        for kind, content in ((6, page), (6, b""), (3, bytes(8))):
            sock.sendall(struct.pack("!BBHHBB", 1, kind, 1, len(content), 0, 0) + content)

    def uwsgi(self, sock, stream):
        (length,) = struct.unpack("<xHx", stream.read(4))
        data, params = stream.read(length), {}
        while data:
            pair = []
            for _ in "kv":
                (size,) = struct.unpack("<H", data[:2])
                pair.append(data[2 : 2 + size])
                data = data[2 + size :]
            params[pair[0]] = pair[1]
        sock.sendall(self.page(params))

    def scgi(self, sock, stream):
        size = b""
        while (c := stream.read(1)) != b":":
            if not c:
                return
            size += c
        words = stream.read(int(size)).split(b"\0")[:-1]
        sock.sendall(self.page(dict(zip(words[::2], words[1::2], strict=True))))


class ApplicationCleanup(unittest.TestCase):
    def test_cleanup_releases_the_listener_and_joins_the_worker(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            tracked_listener = Mock(wraps=listener)
            with patch.object(socket, "create_server", return_value=tracked_listener):
                app = Application("scgi", self.addCleanup)
            with patch.object(app.worker, "join", wraps=app.worker.join) as join:
                self.doCleanups()
            tracked_listener.shutdown.assert_called_once_with(socket.SHUT_RDWR)
            join.assert_called_once_with(timeout=5)
            self.assertEqual(listener.fileno(), -1)
            self.assertFalse(app.worker.is_alive())

    def test_cleanup_stops_a_worker_that_waits_for_the_rest_of_a_request(self):
        for protocol in ("scgi", "uwsgi", "fastcgi"):
            with self.subTest(protocol=protocol), patch.object(threading, "excepthook") as hook:
                app = Application(protocol, self.addCleanup)
                answering = threading.Event()

                def signalled(sock, stream, answer=app.answer, answering=answering):
                    answering.set()
                    answer(sock, stream)

                app.answer = signalled
                with socket.create_connection(("127.0.0.1", app.port), 5) as client:
                    client.sendall(b"1")
                    self.assertTrue(answering.wait(5))
                    self.doCleanups()
                    self.assertFalse(app.worker.is_alive())
                hook.assert_not_called()

    def test_a_slow_request_gets_its_answer(self):
        app = Application("scgi", self.addCleanup)
        with socket.create_connection(("127.0.0.1", app.port), 5) as client:
            client.sendall(b"4:")
            time.sleep(2.5)
            client.sendall(b"a\0b\0")
            with client.makefile("rb") as stream:
                self.assertEqual(stream.read(), app.page({b"a": b"b"}))

    def test_a_short_request_outside_cleanup_is_not_hidden(self):
        with patch.object(threading, "excepthook") as hook:
            app = Application("uwsgi", self.addCleanup)
            with socket.create_connection(("127.0.0.1", app.port), 5) as client:
                client.sendall(b"1")
                client.shutdown(socket.SHUT_WR)
                app.worker.join(timeout=5)
            self.assertFalse(app.worker.is_alive())
            hook.assert_called_once()
            self.assertIs(hook.call_args.args[0].exc_type, struct.error)


class Upstreams(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = web_root({"page.html": PAGE, "old.html": PAGE}, cls.addClassCleanup)
        (root / "ssi.html").write_bytes(
            PAGE + b'<!--#include virtual="/plain/page.html" -->' + PAGE
        )
        cls.backend = Nginx(
            f"""
            gzip on;
            gzip_vary on;
            set $got "<$http_accept_encoding>";
            if ($http_accept_encoding = "") {{ set $got nothing; }}
            add_header X-Got $got always;
            add_header X-Other $http_x_other;
            location /redirect {{ add_header X-Accel-Redirect /plain/page.html; return 200; }}
            location = /checked/page.html {{
                add_header X-Got $got always;
                add_header X-Got-Authorization "<$http_authorization>" always;
                if ($http_authorization != "{FIXTURE_AUTHORIZATION}") {{
                    return 412 "fixture requires exact Authorization";
                }}
                if ($http_accept_encoding != "{REQUIRED_ACCEPT}") {{
                    return 412 "fixture requires exact Accept-Encoding";
                }}
                alias {root}/page.html;
            }}
            """,
            root,
            cls.addClassCleanup,
            module=False,
        )
        up = f"proxy_pass http://127.0.0.1:{cls.backend.port}"
        plain = 'proxy_set_header Accept-Encoding "";'
        applications = ""
        for name in ("fastcgi", "uwsgi", "scgi"):
            to = f"{name}_pass 127.0.0.1:{Application(name, cls.addClassCleanup).port};"
            # As the packaged fastcgi_params: without a line, all headers go along.
            applications += f"""
                location /{name} {{ {name}_param OTHER yes; {to} }}
                location /{name}/plain {{
                    {name}_param OTHER yes;
                    {name}_param HTTP_ACCEPT_ENCODING "";
                    {to}
                }}
            """
        cache = """
            proxy_cache pages;
            proxy_cache_valid 200 1h;
            add_header X-Cache $upstream_cache_status;
        """
        cls.log = root / "access.log"
        cls.ids = itertools.count()
        cls.nginx = Nginx(
            f"""
            access_log {cls.log} facts;
            {applications}
            location /told/ {{ {up}/; }}
            location /plain/ {{ {plain} {up}/; }}
            location /signed/ {{
                proxy_set_header Authorization $http_authorization;
                {up}/checked/;
            }}
            location /stripped/ {{
                proxy_set_header Authorization $http_authorization;
                {plain}
                {up}/checked/;
            }}
            location /outer/ {{
                {plain}
                location /outer/same/ {{ {up}/; }}
                location /outer/own/ {{ proxy_set_header X-Other yes; {up}/; }}
            }}
            location /cached/ {{ {cache} proxy_cache_key $uri; {up}/; }}
            location /cached_plain/ {{
                {cache}
                proxy_cache_key plain$uri;
                {plain}
                {up}/;
            }}
            # The key of /cached/: the site gets the line when its cache is already filled.
            location /changed/ {{
                {cache}
                proxy_cache_key /cached/old.html;
                {plain}
                {up}/;
            }}
            location /missing/ {{
                proxy_intercept_errors on;
                error_page 404 =200 /plain/page.html;
                {up}/;
            }}
            location /redirect {{ {up}; }}
            location /ssi.html {{ ssi on; }}
            """,
            root,
            cls.addClassCleanup,
            outer=f"""
                autocompress on;
                log_format facts 'id=$http_x_id accept="$http_accept_encoding" '
                    'came="$upstream_http_content_encoding" coding=$autocompress_coding '
                    'reason=$autocompress_reason';
                proxy_cache_path {root}/cache keys_zone=pages:1m;
                # nginx's own default since 1.29.7. An nginx behind it compresses nothing for 1.0.
                proxy_http_version 1.1;
            """,
        )

    def get(self, path, headers=CLIENT, body=PAGE, *, status=200):
        """The answer with the right body, and what the log says about it."""
        number = next(self.ids)
        pairs = list(headers.items() if isinstance(headers, dict) else headers)
        response = fetch(self.nginx.port, path, [*pairs, ("X-Id", number)])
        self.assertEqual(response.status, status, path)
        coding = response.headers.get("content-encoding")
        self.assertTrue(unpack(response.body, coding) == body, f"another body for {path}")
        line = re.compile(rf"^id={number} (.*)\n", re.MULTILINE)
        wait_for(lambda: line.search(self.log.read_text()), "the log line")
        logged = line.search(self.log.read_text())[1]
        self.facts = {
            name: quoted or bare
            for name, quoted, bare in re.findall(r'(\w+)=(?:"(.*?)"|(\S+))', logged)
        }
        return response

    def assert_told(self, path, headers=CLIENT, accept=BROWSER):
        """The upstream got what the client sent, and its gzip went on to the client."""
        response = self.get(path, headers)
        self.assertEqual(response.headers["x-got"], f"<{accept}>", path)
        self.assertEqual(response.headers["content-encoding"], "gzip", path)
        self.assertEqual(response.headers["vary"], "Accept-Encoding", path)
        self.assertEqual(self.facts["came"], "gzip", path)
        self.assertEqual(self.facts["coding"], "-", path)
        self.assertEqual(self.facts["reason"], "header", path)
        return response

    def assert_chosen(self, path, headers=CLIENT, codings=("zstd", "br")):
        """The upstream was told nothing, and the module chose."""
        response = self.get(path, headers)
        self.assertEqual(response.headers["x-got"], "nothing", path)
        self.assertIn(response.headers.get("content-encoding"), codings, path)
        self.assertIn("Accept-Encoding", response.headers["vary"], path)
        self.assertEqual(self.facts["came"], "-", path)
        self.assertEqual(self.facts["coding"], response.headers["content-encoding"], path)
        # A log, a map and a cache key still have what the client sent.
        self.assertEqual(self.facts["accept"], dict(headers)["Accept-Encoding"], path)
        return response

    def test_the_upstream_compresses(self):
        origin = fetch(self.backend.port, "/page.html", CLIENT)
        self.assertEqual(origin.status, 200)
        self.assertEqual(origin.headers["content-encoding"], "gzip")
        self.assertEqual(self.assert_told("/told/page.html").body, origin.body)
        for name in ("fastcgi", "uwsgi", "scgi"):
            with self.subTest(name=name):
                self.assertEqual(self.assert_told(f"/{name}").body, CGI_GZIP)

    def test_the_headers_arrive_letter_for_letter(self):
        headers = {"Accept-Encoding": REQUIRED_ACCEPT, "Authorization": FIXTURE_AUTHORIZATION}
        for path in ("/told/checked/page.html", "/signed/page.html"):
            with self.subTest(path=path):
                response = self.assert_told(path, headers, REQUIRED_ACCEPT)
                self.assertEqual(
                    response.headers["x-got-authorization"], f"<{FIXTURE_AUTHORIZATION}>"
                )
                self.assertEqual(self.facts["accept"], REQUIRED_ACCEPT)

        response = self.get(
            "/stripped/page.html",
            headers,
            body=b"fixture requires exact Accept-Encoding",
            status=412,
        )
        self.assertEqual(response.headers["x-got"], "nothing")
        self.assertEqual(response.headers["x-got-authorization"], f"<{FIXTURE_AUTHORIZATION}>")
        self.assertEqual(self.facts["accept"], REQUIRED_ACCEPT)

    def test_the_upstream_gets_identity(self):
        response = self.get("/told/page.html", {"Accept-Encoding": "identity"})
        self.assertEqual(response.headers["x-got"], "<identity>")

    def test_the_line_of_the_readme(self):
        self.assert_chosen("/plain/page.html")
        self.assert_chosen("/plain/page.html", {"Accept-Encoding": "gzip, br;q=0.5"}, ("gzip",))
        for name in ("fastcgi", "uwsgi", "scgi"):
            with self.subTest(name=name):
                response = self.assert_chosen(f"/{name}/plain")
                self.assertEqual(response.headers["x-other"], "yes")

    def test_the_line_and_a_client_that_takes_the_plain_body_only(self):
        for headers in ({}, {"Accept-Encoding": "identity"}):
            response = self.get("/plain/page.html", headers)
            self.assertNotIn("content-encoding", response.headers)

    def test_a_list_of_its_own_does_not_have_the_line(self):
        self.assert_chosen("/outer/same/page.html")
        response = self.assert_told("/outer/own/page.html")
        self.assertEqual(response.headers["x-other"], "yes")

    def test_a_cache_keeps_what_the_upstream_sent(self):
        states = [self.assert_told("/cached/page.html").headers["x-cache"] for _ in "ab"]
        self.assertEqual(states, ["MISS", "HIT"])

    def test_the_line_and_a_cache(self):
        """The cache has the plain body, and each hit is compressed for its client."""
        states = []
        for accept, codings in ((BROWSER, ("zstd", "br")), ("gzip", ("gzip",))) * 2:
            response = self.assert_chosen(
                "/cached_plain/page.html", {"Accept-Encoding": accept}, codings
            )
            states.append(response.headers["x-cache"])
        # The upstream sends Vary, and nginx then keeps one for each header of a client.
        self.assertEqual(states, ["MISS", "MISS", "HIT", "HIT"])

    def test_the_line_and_a_cache_with_compressed_answers(self):
        """What is there already is still right for the client that it was kept for."""
        self.assert_told("/cached/old.html")
        self.assertEqual(self.assert_told("/changed/old.html").headers["x-cache"], "HIT")
        response = self.assert_chosen("/changed/old.html", {"Accept-Encoding": "br"}, ("br",))
        self.assertEqual(response.headers["x-cache"], "MISS")

    def test_other_ways_to_the_location_with_the_line(self):
        for path in ("/missing/nothing.html", "/redirect"):
            with self.subTest(path=path):
                self.assert_chosen(path)

    def test_an_included_page(self):
        """The upstream's gzip would be in the middle of the text."""
        response = self.get("/ssi.html", body=PAGE * 3)
        self.assertIn(response.headers["content-encoding"], ("zstd", "br"))

    def test_the_breach_guard_needs_the_line(self):
        cookie = (*CLIENT, ("Cookie", "a=b"))
        self.assert_told("/told/page.html", cookie)
        response = self.get("/plain/page.html", cookie)
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(self.facts["reason"], "guard")


class Readme(unittest.TestCase):
    """The example of the README, word for word but for the port."""

    def test_example(self):
        text = README.read_text(encoding="utf-8")
        part = text.partition("#### An upstream that compresses by itself\n")[2]
        example = part.partition("```nginx\n")[2].partition("```")[0]
        root = web_root({"page.html": PAGE}, self.addCleanup)
        backend = Nginx("gzip on; gzip_http_version 1.0;", root, self.addCleanup, module=False)
        address = "http://127.0.0.1:8080"
        self.assertIn(address, example)
        example = example.replace(address, f"http://127.0.0.1:{backend.port}")
        for outer in ("", "autocompress on;"):
            with self.subTest(outer=outer):
                nginx = Nginx(example, root, self.addCleanup, outer=outer)
                response = fetch(nginx.port, "/page.html", CLIENT)
                self.assertEqual(response.status, 200)
                coding = response.headers.get("content-encoding")
                if outer:
                    self.assertIn(coding, ("zstd", "br"))
                else:
                    self.assertIsNone(coding)
                self.assertTrue(unpack(response.body, coding) == PAGE)


if __name__ == "__main__":
    unittest.main()
