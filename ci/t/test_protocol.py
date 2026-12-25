"""What HTTP asks of a coding filter: the responses that must not be coded."""

import re
import unittest

from harness import GZIP, Nginx, Upstream, fetch, gunzip, web_root

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))


def status(request):
    """The status that the path names, with a type that gzip takes and no body."""
    request.start(int(request.argument), {"ETag": '"v1"'})


def head_lines(response):
    """The status line and the headers, without Date."""
    return re.sub(rb"\r\nDate: [^\r]*", b"", response.raw.partition(b"\r\n\r\n")[0])


def setUpModule():
    global module
    root = web_root({"page.html": PAGE}, unittest.addModuleCleanup)
    upstream = Upstream({"status": status}, unittest.addModuleCleanup)
    up = f"proxy_pass http://127.0.0.1:{upstream.port}/;"
    module = Nginx(
        f"""
        gzip on;
        location /up/ {{ {up} }}
        location /up_off/ {{ {up} gzip off; }}
        """,
        root,
        unittest.addModuleCleanup,
    )


class Status(unittest.TestCase):
    def test_no_content_and_not_modified_from_an_origin(self):
        """nginx's own 204 and 304 have no type, so they would be left alone for that
        too. These have one, and no length: only the status says that there is no body."""
        for code, headers in ((204, GZIP), (304, {**GZIP, "If-None-Match": '"v1"'})):
            with self.subTest(code):
                response = fetch(module.port, f"/up/status/{code}", headers)
                reference = fetch(module.port, f"/up_off/status/{code}", headers)
                self.assertEqual((response.status, response.wire), (code, b""))
                self.assertEqual(response.headers["content-type"], "text/html")
                self.assertEqual(head_lines(response), head_lines(reference))
        # The location does compress.
        response = fetch(module.port, "/page.html", GZIP)
        self.assertEqual(gunzip(response.body), PAGE)


if __name__ == "__main__":
    unittest.main()
