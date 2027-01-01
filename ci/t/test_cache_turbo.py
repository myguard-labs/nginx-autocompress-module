"""Cache Turbo captures identity before AutoCompress negotiates the wire coding."""

import gzip
import json
import os
import re
import signal
import time
import unittest
import zlib
from collections import Counter
from itertools import permutations
from pathlib import Path
from unittest import mock

from harness import GZIP, MODULE_SO, Nginx, Upstream, fetch, gunzip, wait_for, web_root
from test_coexist import BROTLI_SO, ZSTD_SO, config_test, load_order, unbrotli, unzstd
from test_dictionaries import MAGIC, VARY, named, vary_of
from test_dictionaries import unzstd as unzstd_with

PAGE = b"<p>public catalogue and availability</p>\n" * 150
PRIVATE = b"<p>account details</p>\n" * 250
ENCODED = gzip.compress(PAGE)
# A part of the page, as an earlier version of it would be.
DICTIONARY = b"<p>public catalogue and availability</p>\n" * 40 + b"<footer>shop</footer>\n"
CODINGS = ("identity", "gzip", "deflate", "br", "zstd", "dcz")
GUARD_NOTICE = (
    "autocompress: Cache Turbo compression policy detected with autocompress_breach_guard on"
)


def load_orders(*competing):
    cache_turbo = os.environ["CACHE_TURBO_SO"]
    return (MODULE_SO, *competing, cache_turbo), (cache_turbo, *competing, MODULE_SO)


class CacheTurbo(unittest.TestCase):
    def setUp(self):
        self.root = web_root({}, self.addCleanup)
        self.requests = Counter()
        self.offered = {}
        self.version = 0
        routes = ("page", "shop", "wp-admin", "cart", "checkout", "api")
        self.upstream = Upstream(dict.fromkeys(routes, self.page), self.addCleanup)

    def page(self, request):
        self.requests[request.path] += 1
        self.offered[request.path] = request.headers.get("Accept-Encoding")
        mode = request.headers.get("X-Test-Response")
        headers = {"Cache-Control": "public, max-age=60", "ETag": '"catalogue"'}
        body = PAGE
        if mode in {"private", "no-store", "no-cache"}:
            headers["Cache-Control"] = mode
            body = PRIVATE
        elif mode == "set-cookie":
            headers["Set-Cookie"] = "test_session=one; HttpOnly"
            body = PRIVATE
        elif mode == "encoded":
            headers["Content-Encoding"] = "gzip"
            body = ENCODED
        elif mode == "no-transform":
            headers["Cache-Control"] += ", no-transform"
        elif mode in {"hint", "hint-briefly"}:
            headers["X-Autocompress-Hint"] = "bypass"
            if mode == "hint-briefly":
                headers["Cache-Control"] = "public, max-age=1"
        elif mode == "versioned":
            self.version += 1
            body = PAGE + b"version %d\n" % self.version
        request.reply(body, headers)

    def combined(self, order, cache_config="", compression_config="", *, valid="60s", outer=""):
        proxy = f"proxy_pass http://127.0.0.1:{self.upstream.port}/page/;"
        http = f"""
            autocompress on;
            gzip on;
            {compression_config}
            location /pages/ {{
                cache_turbo pages;
                cache_turbo_valid {valid};
                cache_turbo_bypass $http_authorization;
                cache_turbo_no_store $http_authorization;
                {cache_config}
                {proxy}
            }}
            location /account/ {{ cache_turbo off; {proxy} }}
            location /standalone/ {{ {proxy} }}
        """
        with load_order(*order):
            return Nginx(
                http, self.root, self.addCleanup, outer=f"cache_turbo_zone pages 2m; {outer}"
            )

    def gzip_page(self, response):
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        self.assertEqual(gunzip(response.body), PAGE)
        self.assertIn("accept-encoding", response.headers.get("vary", "").lower())

    def identity(self, response, body):
        self.assertEqual(response.status, 200)
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.body, body)

    @unittest.skipUnless(os.environ.get("WAF_SO"), "requires the Rust WAF module")
    def test_waf_alert_is_available_before_cache_and_compression(self):
        rules = self.root / "pack-waf.conf"
        rules.write_text(
            'SecRule REQUEST_HEADERS:X-Pack-Check "@streq flag" "id:1,phase:1,pass,log"\n'
        )
        alert = {**GZIP, "X-Pack-Check": "flag"}
        modules = (os.environ["WAF_SO"], MODULE_SO, os.environ["CACHE_TURBO_SO"])
        for order in permutations(modules):
            with self.subTest(order=order):
                nginx = self.combined(
                    order,
                    """
                    set $before_inspection $waf_request_alert;
                    cache_turbo_bypass $pack_bypass;
                    cache_turbo_no_store $pack_bypass;
                    add_header X-Before-Inspection "[$before_inspection]";
                    add_header X-Pack-Alert $waf_request_alert;
                    add_header X-Turbo $cache_turbo_status;
                    """,
                    f"waf on; waf_rules_file {rules}; autocompress_bypass $pack_bypass;",
                    outer="""
                    map $uri $pack_bypass {
                        /pages/observe "";
                        default $waf_request_alert;
                    }
                    """,
                )
                for path in ("/pages/observe", "/pages/guard"):
                    self.gzip_page(fetch(nginx.port, path, GZIP))
                    hit = fetch(nginx.port, path, GZIP)
                    self.gzip_page(hit)
                    self.assertEqual(hit.headers["x-turbo"], "HIT")
                    self.assertNotIn("x-pack-alert", hit.headers)

                observed = fetch(nginx.port, "/pages/observe", alert)
                self.gzip_page(observed)
                self.assertEqual(observed.headers["x-turbo"], "HIT")
                self.assertEqual(observed.headers["x-pack-alert"], "1")
                self.assertEqual(observed.headers["x-before-inspection"], "[]")

                bypassed = fetch(
                    nginx.port, "/pages/guard", {**alert, "X-Test-Response": "versioned"}
                )
                self.identity(bypassed, PAGE + b"version %d\n" % self.version)
                self.assertGreater(self.version, 0)
                self.assertEqual(bypassed.headers["x-turbo"], "BYPASS")
                self.assertEqual(bypassed.headers["x-pack-alert"], "1")
                hit = fetch(nginx.port, "/pages/guard", GZIP)
                self.gzip_page(hit)
                self.assertEqual(hit.headers["x-turbo"], "HIT")
                self.assertNotIn("x-pack-alert", hit.headers)

                cold = fetch(nginx.port, "/pages/cold", alert)
                self.identity(cold, PAGE)
                self.assertEqual(cold.headers["x-turbo"], "BYPASS")
                filled = fetch(nginx.port, "/pages/cold", GZIP)
                self.gzip_page(filled)
                self.assertEqual(filled.headers["x-turbo"], "MISS")
                self.assertEqual(fetch(nginx.port, "/pages/cold", GZIP).headers["x-turbo"], "HIT")
                nginx.stop()

    def coded_request(self, coding):
        headers = {"Accept-Encoding": coding}
        if coding == "dcz":
            headers = {"Accept-Encoding": "zstd, dcz", "Available-Dictionary": named(DICTIONARY)}
        return headers

    def coded(self, response, coding, body=PAGE):
        """The response has this one coding, on one line, and decodes to the body."""
        self.assertEqual(response.status, 200)
        head = response.raw.partition(b"\r\n\r\n")[0].lower()
        expected = 0 if coding == "identity" else 1
        self.assertEqual(head.count(b"\r\ncontent-encoding:"), expected)
        self.assertEqual(response.headers.get("content-encoding", "identity"), coding)
        self.assertEqual(vary_of(response), ["Accept-Encoding", VARY])
        self.assertEqual(response.headers["etag"].startswith("W/"), coding != "identity")
        wire = response.body
        if coding == "dcz":
            self.assertEqual(wire[:8], MAGIC)
            plain = unzstd_with(wire, DICTIONARY)
        else:
            decode = {"identity": bytes, "gzip": gunzip, "deflate": zlib.decompress}
            plain = {**decode, "br": unbrotli, "zstd": unzstd}[coding](wire)
        self.assertEqual(plain, body)

    def variants(self, port, path, body=PAGE):
        """Every coding from the stored object: GET, HEAD and the conditional 304."""
        for coding in CODINGS:
            with self.subTest(coding=coding):
                headers = self.coded_request(coding)
                response = fetch(port, path, headers)
                self.coded(response, coding, body)
                self.assertEqual(response.headers.get("x-cache"), "HIT")

                head = fetch(port, path, headers, method="HEAD")
                self.assertEqual(head.status, 200)
                self.assertEqual(head.headers.get("x-cache"), "HIT")
                self.assertEqual(head.body, b"")
                for name in ("content-encoding", "etag"):
                    self.assertEqual(head.headers.get(name), response.headers.get(name), name)
                self.assertEqual(vary_of(head), vary_of(response))

                conditional = {**headers, "If-None-Match": response.headers["etag"]}
                same = fetch(port, path, conditional)
                self.assertEqual(same.status, 304)
                self.assertEqual(same.headers.get("x-cache"), "HIT")
                self.assertEqual(same.headers.get("etag"), response.headers["etag"])
                self.assertEqual(vary_of(same), vary_of(response))
                self.assertNotIn("content-encoding", same.headers)
                self.assertEqual(same.body, b"")

    def with_dictionary(self, order, cache_config=""):
        dictionary = self.root / "catalogue.dict"
        dictionary.write_bytes(DICTIONARY)
        files = f"zstd_dcz_dict_file {dictionary}; zstd_dcz_assume_secure_transport on;"
        return self.combined(order, cache_config, files)

    def test_one_origin_fill_serves_every_coding_on_miss_and_hit(self):
        for order in load_orders():
            with self.subTest(order=order):
                self.requests.clear()
                nginx = self.with_dictionary(order)
                # The first request of a URI, whatever its coding, is answered like the HIT.
                for coding in CODINGS:
                    with self.subTest(first=coding):
                        path = f"/pages/first-{coding}"
                        headers = self.coded_request(coding)
                        miss = fetch(nginx.port, path, headers)
                        self.coded(miss, coding)
                        # Cache Turbo marks only what it serves from the cache.
                        self.assertNotIn("x-cache", miss.headers)
                        self.assertEqual(self.requests[f"/page/first-{coding}"], 1)
                        hit = fetch(nginx.port, path, headers)
                        self.coded(hit, coding)
                        self.assertEqual(hit.headers.get("x-cache"), "HIT")
                        self.assertEqual(hit.headers.get("etag"), miss.headers.get("etag"))
                        # Whatever coding filled the entry, it holds the identity body.
                        plain = fetch(nginx.port, path, self.coded_request("identity"))
                        self.coded(plain, "identity")
                        self.assertEqual(plain.headers.get("x-cache"), "HIT")
                        self.assertEqual(self.requests[f"/page/first-{coding}"], 1)

                self.variants(nginx.port, "/pages/first-gzip")
                self.reload(nginx)
                self.variants(nginx.port, "/pages/first-gzip")
                self.assertEqual(self.requests["/page/first-gzip"], 1)

    def test_expired_object_is_refilled_from_the_origin_once(self):
        for order in load_orders():
            with self.subTest(order=order):
                self.requests.clear()
                self.version = 0
                nginx = self.combined(order, "cache_turbo_stale_mult 1;", valid="5s")
                headers = {"X-Test-Response": "versioned"}
                first = PAGE + b"version 1\n"
                for _ in range(2):
                    response = fetch(nginx.port, "/pages/expiring", {**GZIP, **headers})
                    self.assertEqual(gunzip(response.body), first)
                self.assertEqual(self.requests["/page/expiring"], 1)

                def refilled(port=nginx.port, headers=headers, first=first):
                    return fetch(port, "/pages/expiring", headers).body != first

                wait_for(refilled, "expiry")
                second = PAGE + b"version 2\n"
                hit = fetch(nginx.port, "/pages/expiring", {**GZIP, **headers})
                self.assertEqual(hit.headers.get("x-cache"), "HIT")
                self.assertEqual(hit.headers.get("content-encoding"), "gzip")
                self.assertEqual(gunzip(hit.body), second)
                plain = fetch(nginx.port, "/pages/expiring", headers)
                self.identity(plain, second)
                self.assertEqual(self.requests["/page/expiring"], 2)

    def test_origin_encoded_response_is_never_encoded_twice(self):
        for order in load_orders():
            with self.subTest(order=order):
                self.requests.clear()
                nginx = self.combined(order)
                asked = Counter()
                # None: no Accept-Encoding at all. "unasked" is first requested without gzip.
                for path, accept in (
                    ("upstream", "gzip"),
                    ("upstream", "br, gzip"),
                    ("upstream", "zstd, gzip"),
                    ("upstream", "gzip"),
                    ("upstream", "br"),
                    ("upstream", "identity"),
                    ("upstream", None),
                    ("unasked", "identity"),
                    ("unasked", "identity"),
                    ("unasked-none", None),
                    ("unasked-none", "gzip"),
                ):
                    with self.subTest(path=path, accept=accept):
                        headers = {"X-Test-Response": "encoded"}
                        if accept is not None:
                            headers["Accept-Encoding"] = accept
                        response = fetch(nginx.port, f"/pages/{path}", headers)
                        # An encoded response is not stored: the origin answers every time.
                        asked[path] += 1
                        self.assertEqual(self.requests[f"/page/{path}"], asked[path])
                        self.assertEqual(response.status, 200)
                        head = response.raw.partition(b"\r\n\r\n")[0].lower()
                        self.assertEqual(head.count(b"\r\ncontent-encoding:"), 1)
                        self.assertEqual(response.headers["content-encoding"], "gzip")
                        self.assertEqual(response.body, ENCODED)

    def test_cache_turbo_below_autocompress_fails_the_contract(self):
        # Negative control: a Cache Turbo built to sit below AutoCompress has decided nothing
        # when AutoCompress reads its policy on a MISS, so MISS and HIT no longer agree.
        order = (MODULE_SO, os.environ["CACHE_TURBO_MISORDERED_SO"])
        nginx = self.combined(order)
        miss = fetch(nginx.port, "/pages/misordered", GZIP)
        self.assertNotIn("x-cache", miss.headers)
        self.assertEqual(self.requests["/page/misordered"], 1)
        self.identity(miss, PAGE)
        hit = fetch(nginx.port, "/pages/misordered", GZIP)
        self.assertEqual(hit.headers.get("x-cache"), "HIT")
        self.gzip_page(hit)
        self.assertEqual(self.requests["/page/misordered"], 1)

    def test_public_private_and_reload_in_both_load_orders(self):
        for order in load_orders():
            with self.subTest(order=order):
                self.requests.clear()
                nginx = self.combined(order)
                for mode in ("private", "no-store", "no-cache", "set-cookie"):
                    path = f"/pages/{mode}"
                    private = {**GZIP, "X-Test-Response": mode}
                    self.identity(fetch(nginx.port, path, private), PRIVATE)
                    self.identity(fetch(nginx.port, path, private), PRIVATE)
                    self.assertEqual(self.requests[f"/page/{mode}"], 2)

                    # The exact same URI may return public content from the application.
                    self.gzip_page(fetch(nginx.port, path, GZIP))
                    hit = fetch(nginx.port, path, GZIP)
                    self.gzip_page(hit)
                    self.assertEqual(hit.headers.get("x-cache"), "HIT")
                    self.assertEqual(self.requests[f"/page/{mode}"], 3)

                plain_hit = fetch(nginx.port, "/pages/private")
                self.identity(plain_hit, PAGE)
                self.assertEqual(plain_hit.headers.get("x-cache"), "HIT")
                deflate = fetch(nginx.port, "/pages/private", {"Accept-Encoding": "deflate"})
                self.assertEqual(deflate.headers.get("content-encoding"), "deflate")
                self.assertEqual(zlib.decompress(deflate.body), PAGE)
                self.assertEqual(deflate.headers.get("x-cache"), "HIT")

                authenticated = {
                    **GZIP,
                    "Authorization": "Basic dGVzdDp0ZXN0",
                    "Sec-Fetch-Site": "same-origin",
                    "X-Test-Response": "private",
                }
                self.identity(fetch(nginx.port, "/pages/private", authenticated), PRIVATE)
                self.gzip_page(fetch(nginx.port, "/pages/private", GZIP))
                self.assertEqual(self.requests["/page/private"], 4)

                path = "/pages/validators"
                filled = fetch(nginx.port, path, GZIP)
                self.gzip_page(filled)
                tag = filled.headers["etag"]
                self.assertTrue(tag.startswith("W/"))
                cached = fetch(nginx.port, path, {**GZIP, "If-None-Match": tag})
                self.assertEqual(cached.status, 304)
                self.assertEqual(cached.headers.get("etag"), tag)
                self.assertIn("accept-encoding", cached.headers.get("vary", "").lower())
                self.assertEqual(cached.body, b"")
                self.assertEqual(self.requests["/page/validators"], 1)

                self.reload(nginx)
                after = fetch(nginx.port, path, GZIP)
                self.gzip_page(after)
                self.assertEqual(after.headers.get("x-cache"), "HIT")
                self.assertEqual(self.requests["/page/validators"], 1)
                self.identity(fetch(nginx.port, "/account/login", GZIP), PAGE)
                self.gzip_page(fetch(nginx.port, "/standalone/page", GZIP))

    def test_uncaptured_entries_and_preexisting_encodings(self):
        for order in load_orders():
            with self.subTest(order=order):
                self.requests.clear()
                nginx = self.combined(order, "cache_turbo_min_uses 2;")
                self.identity(fetch(nginx.port, "/pages/admission", GZIP), PAGE)
                self.gzip_page(fetch(nginx.port, "/pages/admission", GZIP))
                self.gzip_page(fetch(nginx.port, "/pages/admission", GZIP))
                self.assertEqual(self.requests["/page/admission"], 2)

                encoded = fetch(
                    nginx.port, "/pages/upstream", {**GZIP, "X-Test-Response": "encoded"}
                )
                self.assertEqual(encoded.status, 200)
                self.assertEqual(encoded.headers.get("content-encoding"), "gzip")
                self.assertEqual(encoded.body, ENCODED)
                self.identity(
                    fetch(nginx.port, "/pages/fixed", {**GZIP, "X-Test-Response": "no-transform"}),
                    PAGE,
                )

    def test_conditional_hit_uses_the_full_response_cache_policy(self):
        for order in load_orders():
            for private_status in (200, 304):
                with self.subTest(order=order, private_status=private_status):
                    self.requests.clear()
                    edge_policy = (
                        f'map $status $edge_policy {{ {private_status} private; default ""; }}'
                    )
                    nginx = self.combined(
                        order,
                        """
                        set $early_cache_policy $cache_turbo_compression;
                        add_header X-Early-Cache-Policy $early_cache_policy;
                        add_header Cache-Control $edge_policy;
                        """,
                        outer=edge_policy,
                    )
                    full = fetch(nginx.port, "/pages/validator", GZIP)
                    self.assertEqual(full.headers.get("x-early-cache-policy"), "0")
                    if private_status == 200:
                        self.identity(full, PAGE)
                        self.assertEqual(full.headers.get("etag"), '"catalogue"')
                    else:
                        self.gzip_page(full)
                        self.assertEqual(full.headers.get("etag"), 'W/"catalogue"')

                    conditional = fetch(
                        nginx.port,
                        "/pages/validator",
                        {**GZIP, "If-None-Match": full.headers["etag"]},
                    )
                    self.assertEqual(conditional.status, 304)
                    self.assertEqual(conditional.headers.get("x-cache"), "HIT")
                    self.assertEqual(conditional.headers.get("etag"), full.headers["etag"])
                    self.assertEqual(conditional.body, b"")
                    self.assertEqual(self.requests["/page/validator"], 1)

    def reload(self, nginx):
        previous = nginx.worker()
        nginx.process.send_signal(signal.SIGHUP)
        wait_for(lambda: len(nginx.workers()) == 1 and nginx.worker() != previous, "reload")

    def test_reload_does_not_grant_old_entries_eligibility(self):
        for order in load_orders():
            with self.subTest(order=order):
                self.requests.clear()
                nginx = self.combined(order, "cache_turbo_cache_control ignore;")
                self.identity(fetch(nginx.port, "/pages/old", GZIP), PAGE)
                config = nginx.work / "nginx.conf"
                config.write_text(
                    config.read_text().replace("cache_turbo_cache_control ignore;", "")
                )
                self.reload(nginx)
                old = fetch(nginx.port, "/pages/old", GZIP)
                self.identity(old, PAGE)
                self.assertEqual(old.headers.get("x-cache"), "HIT")
                self.assertEqual(self.requests["/page/old"], 1)
                self.gzip_page(fetch(nginx.port, "/pages/new", GZIP))

    def test_upstream_hint_and_the_cache(self):
        """A hit has no upstream, so the hint does not count there. The documented
        cache_turbo_no_store keeps a response with a hint out of the cache."""
        for order in load_orders():
            for recipe in ("", "cache_turbo_no_store $upstream_http_x_autocompress_hint;"):
                with self.subTest(order=order, recipe=recipe):
                    self.requests.clear()
                    nginx = self.combined(order, recipe, "autocompress_upstream_hint on;")
                    path = f"/pages/hint{len(recipe)}"
                    hinted = {**GZIP, "X-Test-Response": "hint"}
                    answers = [fetch(nginx.port, path, hinted) for _ in range(3)]
                    for response in answers:
                        self.assertNotIn("x-autocompress-hint", response.headers)
                    self.identity(answers[0], PAGE)
                    for response in answers[1:]:
                        if recipe:
                            self.identity(response, PAGE)
                        else:
                            self.gzip_page(response)
                    self.assertEqual(self.requests[f"/page/hint{len(recipe)}"], 3 if recipe else 1)

    def test_upstream_hint_and_a_stale_entry(self):
        for order in load_orders():
            with self.subTest(order=order):
                status = "add_header X-Turbo $cache_turbo_status;"
                nginx = self.combined(order, status, "autocompress_upstream_hint on;", valid="1s")
                path = f"/pages/stale{order.index(MODULE_SO)}"
                hinted = {**GZIP, "X-Test-Response": "hint-briefly"}
                self.identity(fetch(nginx.port, path, hinted), PAGE)
                time.sleep(2)  # past max-age
                response = fetch(nginx.port, path, hinted)
                self.assertEqual(response.headers.get("x-turbo"), "STALE")
                self.assertNotIn("x-autocompress-hint", response.headers)
                self.gzip_page(response)

    def test_documented_woocommerce_and_api_recipe(self):
        guide = Path(os.environ["CACHE_TURBO_GUIDE"]).read_text()
        config = guide.split("```nginx\n", 1)[1].split("```", 1)[0].strip()
        outer, _, server = config.partition("server {")
        server = server.removesuffix("}").replace("listen 80;", "")
        server = server.replace("127.0.0.1:8080", f"127.0.0.1:{self.upstream.port}")
        for order in load_orders():
            with self.subTest(order=order):
                self.requests.clear()
                with load_order(*order):
                    nginx = Nginx(server, self.root, self.addCleanup, outer=outer)

                for path in ("/shop/public", "/api/public/items"):
                    self.gzip_page(fetch(nginx.port, path, GZIP))
                    hit = fetch(nginx.port, path, GZIP)
                    self.gzip_page(hit)
                    self.assertEqual(hit.headers.get("x-cache"), "HIT")
                    self.assertEqual(self.requests[path], 1)
                    self.assertIsNone(self.offered[path])

                same_origin = {**GZIP, "Sec-Fetch-Site": "same-origin"}
                checks = (
                    ("/shop/public", {"Cookie": "wordpress_logged_in_test=one"}),
                    ("/shop/public", {"Cookie": "woocommerce_items_in_cart=1"}),
                    ("/wp-admin/edit.php", {}),
                    ("/cart/", {}),
                    ("/checkout/", {}),
                    ("/api/account/orders", {}),
                    ("/api/public/items", {"Authorization": "Basic dGVzdDp0ZXN0"}),
                )
                for path, headers in checks:
                    with self.subTest(path=path, headers=headers):
                        before = self.requests[path]
                        self.identity(fetch(nginx.port, path, {**same_origin, **headers}), PAGE)
                        self.assertEqual(self.requests[path], before + 1)
                        self.assertIsNone(self.offered[path])

    def test_report_names_the_cache_policy(self):
        """ "cache-turbo": with "autocompress on", what the cache makes of a response can
        keep it as it is."""
        nginx = self.combined(load_orders()[0])
        with mock.patch.dict(os.environ, {"AUTOCOMPRESS_REPORT": "1"}):
            result = config_test(nginx.work, nginx.work / "nginx.conf", "stderr", check=True)
        records = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertIn("/pages/", [record["location"] for record in records])
        for record in records:
            with self.subTest(record["location"]):
                self.assertEqual(record["mode"], "automatic")
                self.assertIn("cache-turbo", record["depends_on_request"])
        self.gzip_page(fetch(nginx.port, "/pages/public", GZIP))
        private = {**GZIP, "X-Test-Response": "private"}
        self.identity(fetch(nginx.port, "/pages/private", private), PRIVATE)

    def test_missing_cache_turbo_keeps_automatic_compression(self):
        nginx = Nginx(
            f"autocompress on; location / {{ proxy_pass http://127.0.0.1:{self.upstream.port}; }}",
            self.root,
            self.addCleanup,
        )
        self.gzip_page(fetch(nginx.port, "/page/standalone", GZIP))
        self.assert_guard_notices(nginx, 0)

    def assert_guard_notices(self, nginx, count):
        notices = [line for line in nginx.log_text().splitlines() if GUARD_NOTICE in line]
        self.assertEqual(len(notices), count, "Cache Turbo guard notice count")
        pattern = rf"\[notice\] {nginx.process.pid}#\d+: {re.escape(GUARD_NOTICE)}$"
        for notice in notices:
            self.assertRegex(notice, pattern)

    def test_guard_notice_once_on_startup_and_accepted_reload(self):
        for order in load_orders():
            with self.subTest(order=order):
                # All three locations inherit automatic mode and the default-on guard.
                nginx = self.combined(order)
                self.assert_guard_notices(nginx, 1)

                config = nginx.work / "nginx.conf"
                guarded = config.read_text()
                previous = nginx.worker()
                # Opening log files fails after HTTP configuration has finished.
                bad_log = nginx.work / "missing" / "error.log"
                failed = f'open() "{bad_log}" failed'
                nginx.expect_log(failed)
                config.write_text(f"{guarded}\nerror_log {bad_log} notice;\n")
                nginx.process.send_signal(signal.SIGHUP)
                wait_for(
                    lambda nginx=nginx, failed=failed: failed in nginx.log_text(), "rejected reload"
                )
                self.assertEqual(nginx.worker(), previous)
                self.assert_guard_notices(nginx, 1)

                config.write_text(guarded)
                self.reload(nginx)
                self.assert_guard_notices(nginx, 2)

    def test_guard_notice_uses_effective_automatic_mode_and_guard(self):
        cases = (
            ("autocompress on; autocompress_breach_guard off; location / {}", "", 0),
            ("autocompress on; gzip off; autocompress_breach_guard on; location / {}", "", 1),
            ("gzip off; location / {}", "autocompress on; autocompress_breach_guard on;", 0),
            (
                "autocompress on; autocompress_breach_guard off;"
                " location / { gzip off; autocompress_breach_guard on; }",
                "",
                0,
            ),
            ("gzip on; autocompress_breach_guard on; location / {}", "", 0),
            ("autocompress on; location / {}", "autocompress_breach_guard on;", 1),
            (
                "autocompress on; autocompress_breach_guard off;"
                " location / { autocompress_breach_guard on; }",
                "",
                1,
            ),
        )
        for order in load_orders():
            for directives, inherited, count in cases:
                with (
                    self.subTest(order=order, directives=directives, inherited=inherited),
                    load_order(*order),
                ):
                    nginx = Nginx(directives, self.root, self.addCleanup, outer=inherited)
                    self.assert_guard_notices(nginx, count)

    def test_existing_codec_directives_respect_the_cache_veto(self):
        for order in load_orders(ZSTD_SO, BROTLI_SO):
            with self.subTest(order=order):
                self.requests.clear()
                nginx = self.combined(order, compression_config="brotli on; zstd on;")
                for coding, decode in (("gzip", gunzip), ("br", unbrotli), ("zstd", unzstd)):
                    with self.subTest(coding=coding):
                        headers = {"Accept-Encoding": coding}
                        self.identity(
                            fetch(
                                nginx.port,
                                "/pages/protected",
                                {**headers, "X-Test-Response": "private"},
                            ),
                            PRIVATE,
                        )
                        public = fetch(nginx.port, f"/pages/public-{coding}", headers)
                        self.assertEqual(public.status, 200)
                        self.assertEqual(public.headers.get("content-encoding"), coding)
                        self.assertEqual(decode(public.body), PAGE)
                self.assertEqual(self.requests["/page/protected"], 3)
                self.gzip_page(fetch(nginx.port, "/pages/protected", GZIP))
                self.gzip_page(fetch(nginx.port, "/pages/protected", GZIP))
                self.assertEqual(self.requests["/page/protected"], 4)


if __name__ == "__main__":
    unittest.main()
