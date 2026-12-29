"""The prototype that keeps compressed pages: each ends with the page it was made from."""

import os
import re
import unittest
from collections import Counter

from harness import MODULE_SO, Nginx, Upstream, fetch, gunzip, wait_for, web_root
from reuse_verdict import REUSE
from test_coexist import load_order, unbrotli, unzstd
from variant_reuse import SETS, Limits, accept_set, config, encodings

PAGE = b"<p>public catalogue and availability</p>\n" * 200
DECODE = {"gzip": gunzip, "br": unbrotli, "zstd": unzstd}


class VariantReuse(unittest.TestCase):
    def setUp(self):
        self.root = web_root({}, self.addCleanup)
        self.requests = Counter()
        self.headers = {}
        self.body = PAGE
        self.upstream = Upstream({"page": self.page}, self.addCleanup)

    def page(self, request):
        """The page as it is now, always with the same ETag: only the source tells versions
        apart."""
        self.requests[request.path] += 1
        headers = {"Cache-Control": "public, max-age=60", "ETag": '"same"', **self.headers}
        body, status = self.body, 200
        if origin := request.headers.get("Origin"):
            body = origin.encode() + body
        if request.headers.get("Range"):
            body, status = body[:1000], 206
            headers["Content-Range"] = f"bytes 0-999/{len(self.body)}"
        request.reply(body, headers, status)

    def start(self, **limits):
        outer, http = config(REUSE, self.upstream.port, self.root, Limits(**limits))
        with load_order(MODULE_SO, os.environ["CACHE_TURBO_SO"]):
            return Nginx(http, self.root, self.addCleanup, outer=outer)

    def get(self, nginx, path, accept="gzip", body=None, **headers):
        """The variant's cache status. The body must decode to this one."""
        pairs = {name.replace("_", "-"): value for name, value in headers.items()}
        response = fetch(nginx.port, path, {"Accept-Encoding": accept, **pairs})
        self.assertEqual(response.status, 200)
        coding = response.headers.get("content-encoding")
        if coding is not None:
            self.assertIn(coding, accept)
        plain = DECODE[coding](response.body) if coding else response.body
        self.assertEqual(plain, self.body if body is None else body)
        return response.headers.get("x-variant")

    def encoded(self, count):
        wait_for(lambda: len(encodings(self.root)) >= count, f"{count} encodings")
        self.assertEqual(len(encodings(self.root)), count)

    def kept(self):
        return [path for path in (self.root / "variants").rglob("*") if path.is_file()]

    def fill(self, nginx, path, accept="gzip"):
        """The first request fills the source, the second makes the variant, and from the
        third on it is used."""
        before = self.kept()
        self.assertEqual(self.get(nginx, path, accept), "MISS")
        self.assertEqual(self.kept(), before)
        self.assertEqual(self.get(nginx, path, accept), "MISS")
        self.assertEqual(self.get(nginx, path, accept), "REVALIDATED")

    def test_hit_skips_the_encoder(self):
        nginx = self.start()
        for number, accept in enumerate(SETS, 1):
            with self.subTest(accept):
                path = f"/page/{number}"
                self.fill(nginx, path, accept)
                for _ in range(5):
                    self.assertEqual(self.get(nginx, path, accept), "REVALIDATED")
                self.encoded(2 * number)
                self.assertEqual(self.requests[path], 1)
        # The same set in the order of a browser, with a coding that is never preferred.
        self.assertEqual(self.get(nginx, "/page/1", "gzip, deflate, br, zstd"), "REVALIDATED")
        self.encoded(2 * len(SETS))
        response = fetch(nginx.port, "/page/4", {"Accept-Encoding": "gzip"})
        tag = response.headers["etag"]
        self.assertTrue(tag.startswith("W/"))
        same = fetch(nginx.port, "/page/4", {"Accept-Encoding": "gzip", "If-None-Match": tag})
        self.assertEqual((same.status, same.wire), (304, b""))
        self.encoded(2 * len(SETS))

    def test_each_set_of_codings_has_its_own_variant(self):
        nginx = self.start()
        for accept in SETS:
            self.get(nginx, "/page/shared", accept)
            self.get(nginx, "/page/shared", accept)
        for accept in SETS:
            with self.subTest(accept):
                # get() fails on a coding that this client did not offer.
                self.assertEqual(self.get(nginx, "/page/shared", accept), "REVALIDATED")
                self.assertEqual(accept_set(accept), SETS[accept])
        self.assertEqual(len(self.kept()), len(SETS))
        self.assertEqual(self.requests["/page/shared"], 1)

    def test_purge_of_the_source_ends_the_variant(self):
        nginx = self.start()
        self.fill(nginx, "/page/purged")
        old, self.body = self.body, PAGE + b"second version\n"
        self.assertEqual(self.get(nginx, "/page/purged", body=old), "REVALIDATED")
        self.encoded(2)
        self.assertEqual(fetch(nginx.port, "/page/purged", method="PURGE").status, 200)
        # The origin's ETag is still the same. The page is new, and so is its encoding.
        self.assertEqual(self.get(nginx, "/page/purged"), "EXPIRED")
        self.encoded(3)
        self.assertEqual(self.get(nginx, "/page/purged"), "EXPIRED")
        self.assertEqual(self.get(nginx, "/page/purged"), "REVALIDATED")
        self.encoded(4)
        self.assertEqual(self.requests["/page/purged"], 2)

    def test_expiry_of_the_source_ends_the_variant(self):
        nginx = self.start(valid="3s")
        path = "/page/expiring"
        self.fill(nginx, path)
        old, self.body = self.body, PAGE + b"second version\n"
        seen = []

        def renewed():
            response = fetch(nginx.port, path, {"Accept-Encoding": "gzip"})
            seen.append(gunzip(response.body))
            return seen[-1] != old

        wait_for(renewed, "expiry")
        self.assertEqual(seen[-1], self.body)
        # Once the page is new, no request gets the old one.
        for _ in range(3):
            self.get(nginx, path)
        self.assertGreaterEqual(self.requests[path], 2)

    def test_what_is_not_public_is_not_kept(self):
        nginx = self.start()
        encoded = {"Content-Encoding": "gzip"}
        for name, headers, request in (
            ("private", {"Cache-Control": "private"}, {}),
            ("no-store", {"Cache-Control": "no-store"}, {}),
            ("no-cache", {"Cache-Control": "no-cache"}, {}),
            ("cookie-set", {"Set-Cookie": "test_session=one"}, {}),
            ("no-transform", {"Cache-Control": "public, max-age=60, no-transform"}, {}),
            ("encoded", encoded, {}),
            ("vary", {"Vary": "Origin"}, {}),
            ("authorization", {}, {"Authorization": "Basic dGVzdDp0ZXN0"}),
            ("cookie", {}, {"Cookie": "test_session=one"}),
        ):
            with self.subTest(name):
                self.headers = headers
                for _ in range(3):
                    response = fetch(
                        nginx.port, f"/page/{name}", {"Accept-Encoding": "gzip", **request}
                    )
                    self.assertEqual(response.status, 200)
                    self.assertNotEqual(response.headers.get("x-variant"), "REVALIDATED")
                self.assertEqual(self.kept(), [])
        # The same pages for everyone else, and then for those with credentials again.
        self.headers = {}
        self.fill(nginx, "/page/public")
        public, self.body = self.body, b"<p>account details</p>\n" * 200
        for name, value in (("Authorization", "Basic dGVzdDp0ZXN0"), ("Cookie", "session=one")):
            with self.subTest(name):
                status = self.get(nginx, "/page/public", **{name: value})
                self.assertIsNone(status)
                self.assertEqual(
                    self.get(nginx, "/page/public", body=public),
                    "REVALIDATED",
                )

    def test_part_of_a_page_is_not_kept(self):
        nginx = self.start()
        for _ in range(3):
            part = fetch(
                nginx.port, "/page/part", {"Accept-Encoding": "gzip", "Range": "bytes=0-999"}
            )
            self.assertEqual(part.status, 206)
            self.assertNotIn("x-variant", part.headers)
            self.assertNotIn("content-encoding", part.headers)
            self.assertEqual(part.body, PAGE[:1000])
        self.assertEqual(self.kept(), [])

    def test_other_requests_go_past_the_variants(self):
        nginx = self.start()
        self.fill(nginx, "/page/past", "zstd, br, gzip")
        for accept, coding in (
            ("gzip;q=0.5, br", "br"),
            ("zstd;q=0", None),
            ("*", "zstd"),
            ("identity", None),
            ("xgzip", None),
            ("gzip, dcz", "gzip"),
            ("", None),
        ):
            with self.subTest(accept):
                response = fetch(nginx.port, "/page/past", {"Accept-Encoding": accept})
                self.assertNotIn("x-variant", response.headers)
                self.assertNotIn("x-accel-expires", response.headers)
                self.assertEqual(response.headers.get("content-encoding"), coding)
                self.assertEqual(accept_set(accept), "")
        head = fetch(nginx.port, "/page/past", {"Accept-Encoding": "gzip"}, method="HEAD")
        self.assertNotIn("x-variant", head.headers)
        # They have the same source as the variants, and the variant is still there.
        self.assertEqual(self.get(nginx, "/page/past", "zstd, br, gzip"), "REVALIDATED")
        self.assertEqual(self.requests["/page/past"], 1)

    def test_vary_on_another_header_keeps_the_responses_apart(self):
        nginx = self.start()
        self.headers = {"Vary": "Origin"}
        for _ in range(3):
            for name in ("https://one.example", "https://two.example"):
                body = name.encode() + PAGE
                self.assertNotEqual(
                    self.get(nginx, "/page/origins", body=body, Origin=name), "REVALIDATED"
                )
        # Not even a copy that the source would turn down each time.
        self.assertEqual(self.kept(), [])

    def test_number_of_variants_stays_within_the_bound(self):
        # The smallest zone, 8 pages of 4 KiB, with at least 128 bytes for each variant.
        bound = 8 * 4096 // 128
        nginx = self.start(keys="32k")
        for number in range(3 * bound):
            path = f"/page/{number}"
            self.get(nginx, path)
            self.get(nginx, path)
        self.assertGreater(len(self.kept()), 0)
        self.assertLessEqual(len(self.kept()), bound)
        # The last one was kept, and the first one is still right.
        self.assertEqual(self.get(nginx, path), "REVALIDATED")
        self.assertEqual(self.get(nginx, "/page/0"), "MISS")
        self.assertIsNone(re.search(r"\[(alert|crit)\]", nginx.log_text()))


if __name__ == "__main__":
    unittest.main()
