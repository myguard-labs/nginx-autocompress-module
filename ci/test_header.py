"""Which responses are compressed, and what their headers say."""

import re
import tempfile
import unittest
from pathlib import Path

import harness
from harness import Nginx, Upstream, fetch, gunzip

GZIP = {"Accept-Encoding": "gzip"}
PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))


def encoded(request):
    request.start(headers={"Content-Encoding": "br", "Content-Length": str(len(PAGE))})
    request.wfile.write(PAGE)


def partial(request):
    request.start(206, {"Content-Length": str(len(PAGE)), "Content-Range": "bytes 0-1/2"})
    request.wfile.write(PAGE)


def chunked(request):
    request.start_chunked()
    request.chunk(PAGE)
    request.chunk(b"")


def setUpModule():
    global module, plain
    root = Path(tempfile.mkdtemp(prefix="zlibng-root-"))
    unittest.addModuleCleanup(harness.shutil.rmtree, root)
    for name, body in {
        "page.html": PAGE,
        "page.txt": PAGE,
        "page.bin": PAGE,
        "19.html": PAGE[:19],
        "20.html": PAGE[:20],
    }.items():
        (root / name).write_bytes(body)
    upstream = Upstream({"encoded": encoded, "partial": partial, "chunked": chunked})
    unittest.addModuleCleanup(upstream.stop)

    alias = f"alias {root}/;"
    http = f"""
        gzip on;
        location /off/ {{ {alias} gzip off; }}
        location /text/ {{ {alias} gzip_types text/plain; }}
        location /any/ {{ {alias} gzip_types *; }}
        location /vary_on/ {{ {alias} gzip_vary on; }}
        location /vary_off/ {{ {alias} gzip_vary off; }}
        location /proxied/ {{ {alias} gzip_proxied any; }}
        location /http10/ {{ {alias} gzip_http_version 1.0; }}
        location /msie6/ {{ {alias} gzip_disable msie6; }}
        location = /200 {{ return 200 "{"x" * 50}"; }}
        location = /201 {{ return 201 "{"x" * 50}"; }}
        location = /204 {{ return 204; }}
        location = /403 {{ return 403; }}
        location = /500 {{ return 500; }}
        location /up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}
    """
    module = Nginx(http, root)
    unittest.addModuleCleanup(module.stop)
    # The module sends Vary by itself.
    plain = Nginx(http, root, module=False, outer="gzip_vary on;")
    unittest.addModuleCleanup(plain.stop)


class Accepted(unittest.TestCase):
    def accepted(self, path, headers=(), status=200, **options):
        """The headers and the unpacked body are those of nginx's own gzip."""
        headers = {**GZIP, **dict(headers)}
        response = fetch(module.port, path, headers, **options)
        reference = fetch(plain.port, path, headers, **options)
        self.assertEqual(response.status, status)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        self.assertNotIn("content-length", response.headers)
        self.assertNotIn("accept-ranges", response.headers)
        without_date = [{**r.headers, "date": ""} for r in (response, reference)]
        self.assertEqual(*without_date)
        self.assertEqual(gunzip(response.body), gunzip(reference.body))
        return response

    def test_statuses(self):
        self.accepted("/200")
        self.accepted("/403", status=403)
        self.accepted("/missing", status=404)

    def test_types(self):
        self.accepted("/page.html")
        self.accepted("/text/page.txt")
        self.accepted("/text/page.html")
        self.accepted("/any/page.bin")

    def test_lengths(self):
        self.accepted("/20.html")
        self.accepted("/up/chunked")

    def test_client_conditions(self):
        self.accepted("/page.html", {"Accept-Encoding": "br, gzip;q=0.5"})
        self.accepted("/proxied/page.html", {"Via": "1.1 proxy"})
        self.accepted("/http10/page.html", version="1.0")

    def test_etag_is_weak_and_still_validates(self):
        etag = self.accepted("/page.html").headers["etag"]
        self.assertRegex(etag, r'^W/"')
        again = fetch(module.port, "/page.html", {**GZIP, "If-None-Match": etag})
        self.assertEqual((again.status, again.wire), (304, b""))
        self.assertNotIn("content-encoding", again.headers)

    def test_range_is_ignored(self):
        self.accepted("/page.html", {"Range": "bytes=0-9"})

    def test_head_has_the_headers_of_get(self):
        get = self.accepted("/page.html")
        start = len(module.module_log())
        head = fetch(module.port, "/page.html", GZIP, method="HEAD")
        self.assertEqual(head.wire, b"")
        self.assertNotIn("compressor", "\n".join(module.module_log(start)))
        # nginx sends no Transfer-Encoding with HEAD.
        for headers in (get.headers, head.headers):
            headers.pop("transfer-encoding", None)
            headers.pop("date")
        self.assertEqual(head.headers, get.headers)


class Declined(unittest.TestCase):
    def declined(self, path, headers=GZIP, **options):
        """The answer is byte for byte that of an nginx without the module."""
        response = fetch(module.port, path, headers, **options)
        reference = fetch(plain.port, path, headers, **options)

        without_date = [re.sub(rb"\r\nDate: [^\r]*", b"", r.raw) for r in (response, reference)]
        self.assertEqual(*without_date)
        self.assertNotEqual(response.headers.get("content-encoding"), "gzip")
        return response

    def test_off(self):
        self.declined("/off/page.html")

    def test_statuses(self):
        for path, status in {"/201": 201, "/204": 204, "/500": 500, "/up/partial": 206}.items():
            with self.subTest(path):
                self.assertEqual(self.declined(path).status, status)

    def test_not_modified(self):
        date = fetch(plain.port, "/page.html").headers["last-modified"]
        response = self.declined("/page.html", {**GZIP, "If-Modified-Since": date})
        self.assertEqual(response.status, 304)

    def test_existing_encoding(self):
        self.assertEqual(self.declined("/up/encoded").headers["content-encoding"], "br")

    def test_too_short(self):
        self.declined("/19.html")

    def test_type(self):
        self.declined("/page.txt")
        self.declined("/page.bin")

    def test_client_does_not_accept_gzip(self):
        self.declined("/page.html", {})
        self.declined("/page.html", {"Accept-Encoding": "br"})
        self.declined("/page.html", {"Accept-Encoding": "gzip;q=0"})

    def test_range_without_gzip(self):
        response = self.declined("/page.html", {"Range": "bytes=5-9"})
        self.assertEqual((response.status, response.body), (206, PAGE[5:10]))

    def test_gzip_ok_conditions(self):
        self.declined("/page.html", version="1.0")
        self.declined("/page.html", {**GZIP, "Via": "1.1 proxy"})
        self.declined("/msie6/page.html", {**GZIP, "User-Agent": "Mozilla/4.0 (MSIE 5.5;)"})

    def test_head_without_gzip(self):
        self.declined("/page.html", {}, method="HEAD")


class Vary(unittest.TestCase):
    def test_vary(self):
        """Caches must know that a response depends on the client, gzip_vary or not."""
        for path, headers, expected in (
            ("/page.html", GZIP, 1),
            # Compressible, even though this client gets it plain.
            ("/page.html", {}, 1),
            ("/vary_on/page.html", GZIP, 1),
            ("/vary_on/page.html", {}, 1),
            ("/vary_off/page.html", GZIP, 1),
            ("/page.txt", GZIP, 0),
            ("/19.html", GZIP, 0),
            ("/off/page.html", GZIP, 0),
        ):
            with self.subTest(path=path, headers=headers):
                head = fetch(module.port, path, headers).raw.partition(b"\r\n\r\n")[0].lower()
                self.assertEqual(head.count(b"\r\nvary: accept-encoding"), expected)
                self.assertEqual(head.count(b"\r\nvary:"), expected)


if __name__ == "__main__":
    unittest.main()
