"""proxy_cache: the first client's kind must not decide what the next one gets."""

import random
import unittest

from harness import GZIP, Nginx, Upstream, fetch, gunzip, web_root

PAGE = random.Random(0).randbytes(30_000).hex().encode()

asked: list[str] = []


def page(request):
    asked.append(request.path)
    request.start(
        headers={"ETag": '"v1"', "Content-Length": str(len(PAGE)), "Cache-Control": "max-age=600"}
    )
    request.wfile.write(PAGE)


class ProxyCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = web_root({}, cls.addClassCleanup)
        upstream = Upstream({"page": page})
        cls.addClassCleanup(upstream.stop)
        cls.nginx = Nginx(
            f"""
            gzip on;
            location / {{
                proxy_pass http://127.0.0.1:{upstream.port};
                proxy_cache pages;
                add_header X-Cache $upstream_cache_status;
            }}
            """,
            root,
            outer=f"proxy_cache_path {root}/cache keys_zone=pages:1m;",
        )
        cls.addClassCleanup(cls.nginx.stop)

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


if __name__ == "__main__":
    unittest.main()
