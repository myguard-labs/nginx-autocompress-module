"""proxy_cache: the first client's kind must not decide what the next one gets."""

import random
import unittest

from harness import GZIP, Nginx, Upstream, fetch, gunzip, web_root

PAGE = random.Random(0).randbytes(30_000).hex().encode()

asked: list[str] = []


def page(request):
    asked.append(request.path)
    request.reply(PAGE, {"ETag": '"v1"', "Content-Length": None, "Cache-Control": "max-age=600"})


def ranged(request):
    """The part of the page that the slice filter asks for."""
    first, last = map(int, request.headers["Range"].removeprefix("bytes=").split("-"))
    part = PAGE[first : last + 1]
    place = f"bytes {first}-{first + len(part) - 1}/{len(PAGE)}"
    request.reply(part, {"ETag": '"v1"', "Content-Range": place}, 206)


class ProxyCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = web_root({}, cls.addClassCleanup)
        upstream = Upstream({"page": page, "ranged": ranged}, cls.addClassCleanup)
        cls.nginx = Nginx(
            f"""
            gzip on;
            location / {{
                proxy_pass http://127.0.0.1:{upstream.port};
                proxy_cache pages;
                add_header X-Cache $upstream_cache_status;
            }}
            location /ranged/ {{
                slice 16k;
                proxy_pass http://127.0.0.1:{upstream.port};
                proxy_cache pages;
                proxy_cache_key $uri$slice_range;
                proxy_cache_valid 206 1h;
                proxy_set_header Range $slice_range;
                add_header X-Cache $upstream_cache_status always;
            }}
            """,
            root,
            cls.addClassCleanup,
            outer=f"proxy_cache_path {root}/cache keys_zone=pages:1m;",
        )

    def check(self, path, gzipped, cache):
        response = fetch(self.nginx.port, path, GZIP if gzipped else {})
        headers = response.headers
        self.assertEqual(response.status, 200)
        self.assertEqual(headers["x-cache"], cache)
        self.assertEqual(headers["vary"], "Accept-Encoding")
        if gzipped:
            self.assertEqual(headers["content-encoding"], "gzip")
            self.assertEqual(headers["etag"], 'W/"v1"')
            self.assertNotIn("content-length", headers)
            self.assertTrue(gunzip(response.body) == PAGE)
        else:
            self.assertNotIn("content-encoding", headers)
            self.assertEqual(headers["etag"], '"v1"')
            self.assertEqual(headers["content-length"], str(len(PAGE)))
            self.assertTrue(response.body == PAGE)

    def run_order(self, path, first):
        """One miss, then hits for both kinds of client, in turn."""
        before = len(asked)
        self.check(path, first, "MISS")
        for gzipped in (not first, first, not first):
            with self.subTest(gzipped=gzipped):
                self.check(path, gzipped, "HIT")
        self.assertEqual(asked[before:], [path])

    def test_gzip_client_first(self):
        self.run_order("/page/gzip-first", True)

    def test_plain_client_first(self):
        self.run_order("/page/plain-first", False)

    def test_not_modified_from_slices(self):
        """nginx makes a 200 of the first part, and then a 304 of that. The module must look
        in between: before it there is a 206, and after it the length is gone."""
        for path, cache in (("/ranged/miss", "MISS"), ("/ranged/hit", "HIT")):
            with self.subTest(path):
                if cache == "HIT":
                    full = fetch(self.nginx.port, path, GZIP)
                    self.assertEqual((full.status, full.headers["x-cache"]), (200, "MISS"))
                    self.assertTrue(gunzip(full.body) == PAGE)
                    self.assertEqual(full.headers["etag"], 'W/"v1"')
                    self.assertEqual(full.headers["vary"], "Accept-Encoding")
                response = fetch(self.nginx.port, path, {**GZIP, "If-None-Match": 'W/"v1"'})
                self.assertEqual((response.status, response.wire), (304, b""))
                self.assertEqual(response.headers["x-cache"], cache)
                self.assertEqual(response.headers["etag"], 'W/"v1"')
                self.assertEqual(response.headers["vary"], "Accept-Encoding")


if __name__ == "__main__":
    unittest.main()
