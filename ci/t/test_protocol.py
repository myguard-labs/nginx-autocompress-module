"""What HTTP asks of a coding filter: the responses that must not be coded, and the
headers of HEAD and 304. For gzip, and for the coding that CODING names."""

import re
import unittest

from codings import ACCEPT, CODING, OFF, ON, STOCK, unpack
from harness import GZIP, Nginx, Upstream, fetch, web_root

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))
MODIFIED = "Mon, 01 Jan 2024 00:00:00 GMT"


def status(request):
    """The status that the path names, with a type that gzip takes and no body."""
    request.start(int(request.argument), {"ETag": '"v1"'})


def cached(request):
    """A page that a cache keeps, with both validators."""
    headers = {"ETag": '"v1"', "Last-Modified": MODIFIED, "Cache-Control": "max-age=600"}
    request.reply(PAGE, headers)


def head_lines(response):
    """The status line and the headers, without Date."""
    return re.sub(rb"\r\nDate: [^\r]*", b"", response.raw.partition(b"\r\n\r\n")[0])


def setUpModule():
    global module, plain
    root = web_root({"page.html": PAGE}, unittest.addModuleCleanup)
    upstream = Upstream({"status": status, "cached": cached}, unittest.addModuleCleanup)
    up = f"proxy_pass http://127.0.0.1:{upstream.port}/;"

    def http(on, off):
        return f"""
        {on}
        location /any/ {{ alias {root}/; gzip_types *; }}
        location = /made {{ return 200 "{"x" * 300}"; }}
        location /up/ {{ {up} }}
        location /up_off/ {{ {up} {off} }}
        location /cache/ {{ {up} proxy_cache pages; }}
        """

    def cache(name):
        return f"proxy_cache_path {root}/{name} keys_zone=pages:1m;"

    module = Nginx(http(ON, OFF), root, unittest.addModuleCleanup, outer=cache("module"))
    # nginx's own gzip. The module sends Vary by itself.
    outer = f"gzip_vary on; {cache('plain')}"
    plain = Nginx(
        http(STOCK, "gzip off;"), root, unittest.addModuleCleanup, module=False, outer=outer
    )


def without(headers, *names):
    return {name: value for name, value in headers.items() if name not in names}


class Status(unittest.TestCase):
    def test_no_content_and_not_modified_from_an_origin(self):
        """nginx's own 204 and 304 have no type, so they would be left alone for that
        too. These have one, and no length: only the status says that there is no body."""
        for code, headers in ((204, ACCEPT), (304, {**ACCEPT, "If-None-Match": '"v1"'})):
            with self.subTest(code):
                response = fetch(module.port, f"/up/status/{code}", headers)
                reference = fetch(module.port, f"/up_off/status/{code}", headers)
                self.assertEqual((response.status, response.wire), (code, b""))
                self.assertEqual(response.headers["content-type"], "text/html")
                self.assertEqual(head_lines(response), head_lines(reference))
        # The location does compress.
        response = fetch(module.port, "/page.html", ACCEPT)
        self.assertEqual(unpack(response.body), PAGE)


class Head(unittest.TestCase):
    """RFC 9110, section 9.3.2: the headers of GET, and no body."""

    def test_as_get_and_as_nginx(self):
        for path, code in (
            ("/page.html", 200),
            ("/missing", 404),
            ("/made", 200),
            # HEAD comes first, so it is the one that fills the cache.
            ("/cache/cached/head", 200),
        ):
            for headers in (ACCEPT, {}):
                with self.subTest(path=path, headers=headers):
                    start = len(module.module_log())
                    head = fetch(module.port, path, headers, method="HEAD")
                    self.assertNotIn("compressor", "\n".join(module.module_log(start)))
                    get = fetch(module.port, path, headers)
                    reference = fetch(plain.port, path, headers and GZIP, method="HEAD")
                    self.assertEqual((head.status, head.wire), (code, b""))
                    self.assertEqual(
                        head.headers.get("content-encoding"), CODING if headers else None
                    )
                    self.assertEqual("content-length" in head.headers, not headers)
                    self.assertEqual(head.headers["vary"], "Accept-Encoding")
                    # nginx sends no Transfer-Encoding with HEAD.
                    self.assertEqual(
                        without(head.headers, "date"),
                        without(get.headers, "date", "transfer-encoding"),
                    )
                    if headers:
                        reference.headers["content-encoding"] = CODING
                    self.assertEqual(
                        without(head.headers, "date"), without(reference.headers, "date")
                    )


class NotModified(unittest.TestCase):
    """A 304 has no body and no coding, whatever the client accepts.

    Its ETag is the strong one and it has no Vary, unlike the 200 with gzip: nginx
    makes the 304 before this filter and takes the type away, and its own gzip does
    the same. So only the part of the ETag that both have is compared, and Vary not.
    """

    def test_no_body_and_no_coding(self):
        # gzip_types * takes a response without a type too, as this 304 is.
        for path in ("/page.html", "/any/page.html", "/cache/cached/validated"):
            full = fetch(module.port, path, ACCEPT)
            etag = full.headers["etag"]
            self.assertRegex(etag, r'^W/"')
            conditions = (
                {"If-None-Match": etag},
                {"If-None-Match": etag[2:]},
                {"If-Modified-Since": full.headers["last-modified"]},
            )
            for condition in conditions:
                for headers in (ACCEPT, {}):
                    for method in ("GET", "HEAD"):
                        with self.subTest(path=path, condition=condition, method=method):
                            start = len(module.module_log())
                            response = fetch(
                                module.port, path, {**headers, **condition}, method=method
                            )
                            self.assertEqual((response.status, response.wire), (304, b""))
                            self.assertNotIn("content-encoding", response.headers)
                            self.assertNotIn("content-length", response.headers)
                            self.assertEqual(response.headers["etag"].removeprefix("W/"), etag[2:])
                            log = "\n".join(module.module_log(start))
                            self.assertNotIn("compressor", log)


if __name__ == "__main__":
    unittest.main()
