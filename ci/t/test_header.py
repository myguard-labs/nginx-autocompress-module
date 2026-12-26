"""Which responses are compressed, and what their headers say. For gzip, and for the coding
that CODING names."""

import base64
import hashlib
import os
import re
import subprocess
import unittest

from codings import ACCEPT, CODING, OFF, ON, SHORTEST, STOCK, unpack
from harness import GZIP, NGINX_BIN, Nginx, Upstream, fetch, gunzip, web_root

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))

# Codings that are not the one of this run.
OTHER, ALSO = [name for name in ("br", "zstd", "deflate") if name != CODING][:2]

# What the server says about itself. Its file name does not tell: Valgrind starts every
# server through a script called nginx.
VERSION = subprocess.run([NGINX_BIN, "-V"], capture_output=True, check=True).stderr

# Its own gzip compresses 207 too.
ANGIE = VERSION.startswith(b"Angie version")

# Mainline is built with it, see ci/tools/build-nginx.sh.
DEGRADATION = b"--with-http_degradation_module" in VERSION


def encoded(request):
    request.reply(PAGE, {"Content-Encoding": OTHER})


def partial(request):
    request.reply(PAGE, {"Content-Length": None, "Content-Range": "bytes 0-1/2"}, 206)


def chunked(request):
    request.chunks([PAGE])


LOCAL = {
    "no_transform": ["Cache-Control 'public, no-transform'"],
    "no_transform_second": ["Cache-Control public", "Cache-Control no-transform"],
    "content_digest": ["Content-Digest 'sha-256=:AA==:'"],
    "repr_digest": ["Repr-Digest 'sha-256=:AA==:'"],
    "content_md5": ["Content-MD5 'AAAAAAAAAAAAAAAAAAAAAA=='"],
    "digest": ["Digest 'sha-256=AA=='"],
}


def named(request):
    """The page with the header lines of the case that the path names."""
    request.send_response(200)
    for name, value in CASES[request.argument]:
        request.send_header(name, value)
    request.send_header("Content-Type", "text/html")
    request.send_header("Content-Length", str(len(PAGE)))
    request.send_header("ETag", '"v1"')
    request.end_headers()
    request.wfile.write(PAGE)


def multi_status(request):
    """A 207 in XML, with the header lines of the case that the path names."""
    request.send_response(207)
    for name, value in CASES.get(request.argument, []):
        request.send_header(name, value)
    request.send_header("Content-Type", "text/xml")
    request.send_header("Content-Length", str(len(PAGE)))
    request.send_header("ETag", '"v1"')
    request.end_headers()
    request.wfile.write(PAGE)


SHA256 = base64.b64encode(hashlib.sha256(PAGE).digest()).decode()

# Header lines that forbid compression, or that gzip would make untrue.
FIXED = {
    "alone": [("Cache-Control", "no-transform")],
    "any-case": [("cache-control", "No-TRANSFORM")],
    "first": [("Cache-Control", "no-transform,max-age=60")],
    "between": [("Cache-Control", "public , \t no-transform \t, max-age=60")],
    "last": [("Cache-Control", "public,,no-transform")],
    # No argument is defined for it, but the name decides what a directive is.
    "argument": [("Cache-Control", "no-transform=1")],
    "after-quotes": [("Cache-Control", 'private="a, b", no-transform')],
    "after-escapes": [("Cache-Control", r'ext="a\"b\\", no-transform')],
    # Other words with a "-" come first, one of them with the whole name in it.
    "after-dashes": [("Cache-Control", "max-age=60, x-no-transform, No-Transform")],
    "second-line": [("Cache-Control", "max-age=60"), ("Cache-Control", "no-transform")],
    "first-line": [("Cache-Control", "no-transform"), ("Cache-Control", "max-age=60")],
    # nginx keeps 20 headers in one piece of memory, and then takes another.
    "far": [(f"X-{n}", "x") for n in range(45)] + [("Cache-Control", "no-transform")],
    "content-digest": [("Content-Digest", f"sha-256=:{SHA256}:")],
    "content-digest-any-case": [("CONTENT-digest", f"sha-256=:{SHA256}:")],
    "repr-digest": [("Repr-Digest", f"sha-256=:{SHA256}:")],
    "content-md5": [
        (
            "Content-MD5",
            base64.b64encode(hashlib.md5(PAGE, usedforsecurity=False).digest()).decode(),
        )
    ],
    "digest": [("Digest", f"sha-256={SHA256}")],
}

# Header lines that look like it.
FREE = {
    "other": [("Cache-Control", "public, max-age=60")],
    "longer": [("Cache-Control", "no-transformation")],
    "suffix": [("Cache-Control", "x-no-transform")],
    "shorter": [("Cache-Control", "no-transfor")],
    "two-words": [("Cache-Control", "no-transform x")],
    "value": [("Cache-Control", "ext=no-transform")],
    "quoted": [("Cache-Control", 'ext="no-transform"')],
    "quoted-list": [("Cache-Control", 'ext="a, no-transform, b"')],
    "quoted-escape": [("Cache-Control", r'ext="a\", no-transform, b"')],
    "quoted-any-case": [("Cache-Control", 'private="No-Transform"')],
    "across-lines": [("Cache-Control", "no-"), ("Cache-Control", "transform")],
    "other-name": [("X-Cache-Control", "no-transform"), ("Pragma", "no-transform")],
    "wanted": [("Want-Content-Digest", "sha-256=1"), ("X-Content-Digest", "sha-256=:AA==:")],
}

# An upstream that offers ranges; a compressed body has none.
CASES = FIXED | FREE | {"accept-ranges": [("Accept-Ranges", "bytes")]}


def setUpModule():
    global module, plain
    pages = {f"page.{suffix}": PAGE for suffix in ("html", "txt", "bin")}
    pages |= {f"{size}.html": PAGE[:size] for size in (SHORTEST - 1, SHORTEST)}
    root = web_root(pages, unittest.addModuleCleanup)
    upstream = Upstream(
        {
            "encoded": encoded,
            "partial": partial,
            "chunked": chunked,
            "named": named,
            "multi": multi_status,
        },
        unittest.addModuleCleanup,
    )

    alias = f"alias {root}/;"
    # ON and OFF are other directives for each of the two servers.
    http = f"""
        ON
        location /off/ {{ {alias} OFF }}
        location /text/ {{ {alias} gzip_types text/plain; }}
        location /any/ {{ {alias} gzip_types *; }}
        location /vary_on/ {{ {alias} gzip_vary on; }}
        location /vary_off/ {{ {alias} gzip_vary off; }}
        location /proxied/ {{ {alias} gzip_proxied any; }}
        location /http10/ {{ {alias} gzip_http_version 1.0; }}
        location /msie6/ {{ {alias} gzip_disable msie6; }}
        location = /200 {{ return 200 "{"x" * 300}"; }}
        location = /201 {{ return 201 "{"x" * 300}"; }}
        location = /204 {{ return 204; }}
        location = /403 {{ return 403; }}
        location = /500 {{ return 500; }}
        location /up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}
        location /up_off/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; OFF }}
        location /dav/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; gzip_types text/xml; }}
        location /hidden/ {{
            proxy_pass http://127.0.0.1:{upstream.port}/;
            proxy_hide_header Cache-Control;
            proxy_hide_header Content-Digest;
        }}
        location /expires/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; expires max; }}
    """
    # Headers that nginx itself adds, each in a location with gzip on and one with gzip off.
    for name, lines in LOCAL.items():
        added = " ".join(f"add_header {line};" for line in lines)
        http += f"""
            location /{name}/ {{ {alias} {added} }}
            location /{name}_off/ {{ {alias} {added} OFF }}
        """
    # Any heap at all counts as degraded. Only /degraded/ looks at it.
    degradation = "degradation sbrk=1;" if DEGRADATION else ""
    if DEGRADATION:
        http += f"location /degraded/ {{ {alias} gzip_disable degradation; }}"
    module = Nginx(
        http.replace("ON\n", f"{ON}\n", 1).replace("OFF }", f"{OFF} }}"),
        root,
        unittest.addModuleCleanup,
        outer=degradation,
    )
    # The module sends Vary by itself.
    plain = Nginx(
        http.replace("ON\n", f"{STOCK}\n", 1).replace("OFF }", "gzip off; }"),
        root,
        unittest.addModuleCleanup,
        module=False,
        outer=f"gzip_vary on; {degradation}",
    )


class Accepted(unittest.TestCase):
    def accepted(self, path, headers=(), status=200, **options):
        """The headers and the unpacked body are those of nginx's own gzip."""
        response = fetch(module.port, path, {**ACCEPT, **dict(headers)}, **options)
        reference = fetch(plain.port, path, {**dict(headers), **GZIP}, **options)
        self.assertEqual(reference.headers.get("content-encoding"), "gzip")
        reference.headers["content-encoding"] = CODING
        self.assertEqual(response.status, status)
        self.assertEqual(response.headers.get("content-encoding"), CODING)
        self.assertNotIn("content-length", response.headers)
        self.assertNotIn("accept-ranges", response.headers)
        without_date = [{**r.headers, "date": ""} for r in (response, reference)]
        self.assertEqual(*without_date)
        self.assertEqual(unpack(response.body), gunzip(reference.body))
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
        if CODING != "gzip":
            self.accepted("/page.txt")

    def test_lengths(self):
        self.accepted(f"/{SHORTEST}.html")
        self.accepted("/up/chunked")

    def test_client_conditions(self):
        self.accepted("/page.html", {"Accept-Encoding": f"{OTHER}, {CODING};q=0.5"})
        self.accepted("/proxied/page.html", {"Via": "1.1 proxy"})
        if CODING != "gzip":
            self.accepted("/page.html", {"Via": "1.1 proxy"})
        self.accepted("/http10/page.html", version="1.0")

    def test_etag_is_weak_and_still_validates(self):
        etag = self.accepted("/page.html").headers["etag"]
        self.assertRegex(etag, r'^W/"')
        again = fetch(module.port, "/page.html", {**ACCEPT, "If-None-Match": etag})
        self.assertEqual((again.status, again.wire), (304, b""))
        self.assertNotIn("content-encoding", again.headers)

    def test_range_is_ignored(self):
        self.accepted("/page.html", {"Range": "bytes=0-9"})

    def test_head_has_the_headers_of_get(self):
        get = self.accepted("/page.html")
        start = len(module.module_log())
        head = fetch(module.port, "/page.html", ACCEPT, method="HEAD")
        self.assertEqual(head.wire, b"")
        self.assertNotIn("compressor", "\n".join(module.module_log(start)))
        # nginx sends no Transfer-Encoding with HEAD.
        for headers in (get.headers, head.headers):
            headers.pop("transfer-encoding", None)
            headers.pop("date")
        self.assertEqual(head.headers, get.headers)

    def test_like_no_transform(self):
        """Not quite the headers of test_upstream in Unchanged."""
        for name in FREE:
            with self.subTest(name):
                self.accepted(f"/up/named/{name}")

    def test_upstream_accept_ranges(self):
        self.accepted("/up/named/accept-ranges")

    def test_removed_header(self):
        for name in ("alone", "second-line", "content-digest"):
            with self.subTest(name):
                headers = self.accepted(f"/hidden/named/{name}").headers
                self.assertFalse({"cache-control", "content-digest"} & headers.keys())
        # "expires" writes the first Cache-Control and marks the second as removed.
        for name in ("alone", "second-line"):
            with self.subTest(name):
                headers = self.accepted(f"/expires/named/{name}").headers
                self.assertEqual(headers["cache-control"], "max-age=315360000")


class Declined(unittest.TestCase):
    def declined(self, path, headers=ACCEPT, **options):
        """The answer is byte for byte that of an nginx without the module."""
        response = fetch(module.port, path, headers, **options)
        reference = fetch(plain.port, path, headers, **options)

        without_date = [re.sub(rb"\r\nDate: [^\r]*", b"", r.raw) for r in (response, reference)]
        self.assertEqual(*without_date)
        self.assertNotEqual(response.headers.get("content-encoding"), CODING)
        return response

    def test_off(self):
        self.declined("/off/page.html")

    def test_statuses(self):
        for path, status in {"/201": 201, "/204": 204, "/500": 500, "/up/partial": 206}.items():
            with self.subTest(path):
                self.assertEqual(self.declined(path).status, status)

    def test_not_modified(self):
        """Of a page that stays plain. NotModified in test_protocol.py has the others."""
        for path in ("/page.bin", f"/{SHORTEST - 1}.html", "/off/page.html"):
            with self.subTest(path):
                date = fetch(plain.port, path).headers["last-modified"]
                response = self.declined(path, {**ACCEPT, "If-Modified-Since": date})
                self.assertEqual(response.status, 304)

    def test_existing_encoding(self):
        self.assertEqual(self.declined("/up/encoded").headers["content-encoding"], OTHER)

    def test_too_short(self):
        self.declined(f"/{SHORTEST - 1}.html")

    def test_type(self):
        if CODING == "gzip":
            self.declined("/page.txt")
        self.declined("/page.bin")

    def test_client_does_not_accept_it(self):
        self.declined("/page.html", {})
        self.declined("/page.html", {"Accept-Encoding": f"{OTHER}, {ALSO}"})
        self.declined("/page.html", {"Accept-Encoding": f"{CODING};q=0"})

    def test_range_without_gzip(self):
        response = self.declined("/page.html", {"Range": "bytes=5-9"})
        self.assertEqual((response.status, response.body), (206, PAGE[5:10]))

    def test_gzip_ok_conditions(self):
        self.declined("/page.html", version="1.0")
        if CODING == "gzip":
            self.declined("/page.html", {**ACCEPT, "Via": "1.1 proxy"})
        self.declined("/msie6/page.html", {**ACCEPT, "User-Agent": "Mozilla/4.0 (MSIE 5.5;)"})

    def test_degradation_is_there_on_mainline(self):
        """Without this, test_degraded could be skipped everywhere."""
        if os.environ.get("NGINX", "mainline") == "mainline":
            self.assertTrue(DEGRADATION)

    @unittest.skipUnless(DEGRADATION, "nginx is built without the degradation module")
    def test_degraded(self):
        response = self.declined("/degraded/page.html")
        self.assertEqual(response.body, PAGE)
        self.assertEqual(response.headers["vary"], "Accept-Encoding")
        # The other locations do not look at it.
        response = fetch(module.port, "/page.html", ACCEPT)
        self.assertEqual(response.headers["content-encoding"], CODING)

    def test_head_without_gzip(self):
        self.declined("/page.html", {}, method="HEAD")


class Unchanged(unittest.TestCase):
    """Responses that must reach the client as they are."""

    def unchanged(self, path, off, headers=ACCEPT, **options):
        """The answer is byte for byte that of a location with gzip off."""
        response = fetch(module.port, path, headers, **options)
        reference = fetch(module.port, off, headers, **options)
        without_date = [re.sub(rb"\r\nDate: [^\r]*", b"", r.raw) for r in (response, reference)]
        self.assertEqual(*without_date)
        # No client gets another body, so a cache needs no Vary.
        for name in ("content-encoding", "vary"):
            self.assertNotIn(name, response.headers)
        self.assertRegex(response.headers["etag"], r'^"')
        return response

    def test_upstream(self):
        for name in FIXED:
            for headers in (ACCEPT, {}):
                with self.subTest(name=name, headers=headers):
                    path = f"named/{name}"
                    response = self.unchanged(f"/up/{path}", f"/up_off/{path}", headers)
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers["content-length"], str(len(PAGE)))
                    self.assertEqual(response.headers["etag"], '"v1"')
                    self.assertEqual(response.body, PAGE)

    def test_local(self):
        for name in LOCAL:
            paths = f"/{name}/page.html", f"/{name}_off/page.html"
            with self.subTest(name):
                response = self.unchanged(*paths)
                self.assertEqual(response.headers["accept-ranges"], "bytes")
                self.assertEqual(response.headers["content-length"], str(len(PAGE)))
                self.assertEqual(response.body, PAGE)
                self.assertEqual(self.unchanged(*paths, method="HEAD").wire, b"")
                part = self.unchanged(*paths, {**ACCEPT, "Range": "bytes=5-9"})
                self.assertEqual((part.status, part.body), (206, PAGE[5:10]))

    def test_multi_status(self):
        """On Angie, this fails if the module leaves 207 to Angie's own gzip."""
        for name in ("alone", "content-digest"):
            with self.subTest(name):
                path = f"multi/{name}"
                response = self.unchanged(f"/dav/{path}", f"/up_off/{path}")
                self.assertEqual((response.status, response.body), (207, PAGE))

    def test_nginx_compresses_these(self):
        """The difference with nginx's own gzip that the README describes."""
        for path in ("/up/named/alone", "/up/named/content-digest", "/no_transform/page.html"):
            with self.subTest(path):
                response = fetch(plain.port, path, GZIP)
                self.assertEqual(response.headers["content-encoding"], "gzip")


class MultiStatus(unittest.TestCase):
    def test_as_the_server_without_the_module(self):
        """Angie compresses a 207, and nginx does not.

        The answer of Angie's own gzip is the same, so only the log shows who
        compressed it. The test fails on Angie without our compressor, and on nginx
        if the module takes 207 there too.
        """
        start = len(module.module_log())
        response = fetch(module.port, "/dav/multi/", ACCEPT)
        reference = fetch(plain.port, "/dav/multi/", GZIP)
        self.assertEqual(response.status, 207)
        self.assertEqual(response.headers.get("content-encoding"), CODING if ANGIE else None)
        if ANGIE:
            reference.headers["content-encoding"] = CODING
        without_date = [{**r.headers, "date": ""} for r in (response, reference)]
        self.assertEqual(*without_date)
        self.assertEqual(unpack(response.body, CODING if ANGIE else None), PAGE)
        self.assertEqual(unpack(reference.body, "gzip" if ANGIE else None), PAGE)
        self.assertEqual("compressor" in "\n".join(module.module_log(start)), ANGIE)


class Vary(unittest.TestCase):
    def test_vary(self):
        """Caches must know that a response depends on the client, gzip_vary or not."""
        for path, headers, expected in (
            ("/page.html", ACCEPT, 1),
            # Compressible, even though this client gets it plain.
            ("/page.html", {}, 1),
            ("/vary_on/page.html", ACCEPT, 1),
            ("/vary_on/page.html", {}, 1),
            ("/vary_off/page.html", ACCEPT, 1),
            ("/page.txt", ACCEPT, int(CODING != "gzip")),
            ("/page.bin", ACCEPT, 0),
            (f"/{SHORTEST - 1}.html", ACCEPT, 0),
            ("/off/page.html", ACCEPT, 0),
        ):
            with self.subTest(path=path, headers=headers):
                head = fetch(module.port, path, headers).raw.partition(b"\r\n\r\n")[0].lower()
                self.assertEqual(head.count(b"\r\nvary: accept-encoding"), expected)
                self.assertEqual(head.count(b"\r\nvary:"), expected)


if __name__ == "__main__":
    unittest.main()
