"""What HTTP asks of a coding filter: the responses that must not be coded, and the
headers of HEAD and 304. For gzip, and for the coding that CODING names."""

import base64
import hashlib
import re
import unittest

from codings import ACCEPT, CODING, OFF, ON, SHORTEST, STOCK, unpack
from harness import GZIP, Nginx, Upstream, fetch, wait_for, web_root

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))
SSI_PREFIX = b"<p>before</p>" * 24
MODIFIED = "Mon, 01 Jan 2024 00:00:00 GMT"


def status(request):
    """The status that the path names, with a type that gzip takes and no body."""
    request.start(int(request.argument), {"ETag": '"v1"'})


def cached(request):
    """A page that a cache keeps, with both validators."""
    headers = {"ETag": '"v1"', "Last-Modified": MODIFIED, "Cache-Control": "max-age=600"}
    request.reply(PAGE, headers)


def revalidated(request):
    """A page that a cache keeps for a moment, and then asks for with its ETag."""
    if request.headers["If-None-Match"] == '"v1"':
        request.start(304, {"ETag": '"v1"'})
    else:
        request.reply(PAGE, {"ETag": '"v1"', "Last-Modified": MODIFIED})


def small(request):
    request.reply(PAGE[: SHORTEST - 1], {"ETag": '"v1"', "Last-Modified": MODIFIED})


def encoded(request):
    headers = {"ETag": '"v1"', "Last-Modified": MODIFIED, "Content-Encoding": "other"}
    request.reply(PAGE, headers)


def chunked(request):
    headers = {"ETag": '"v1"', "Last-Modified": MODIFIED, "Transfer-Encoding": "chunked"}
    request.start(headers=headers)
    request.chunk(PAGE)
    request.chunk(b"")


def typed(request):
    headers = {
        "ETag": '"v1"',
        "Last-Modified": MODIFIED,
        "Content-Type": "text/html; charset=utf-8",
    }
    request.reply(PAGE, headers)


def head_lines(response):
    """The status line and the headers, without Date."""
    return re.sub(rb"\r\nDate: [^\r]*", b"", response.raw.partition(b"\r\n\r\n")[0])


def setUpModule():
    global module, plain, bypass_log, capture_log
    pages = {
        "page.html": PAGE,
        "page.bin": PAGE,
        "short.html": PAGE[: SHORTEST - 1],
        "threshold.html": PAGE[:SHORTEST],
    }
    pages["parts.html"] = SSI_PREFIX + b'<!--# include virtual="/page.html" --><p>after</p>'
    root = web_root(pages, unittest.addModuleCleanup)
    bypass_log = root / "bypass.log"
    capture_log = root / "captures.log"
    routes = (status, cached, revalidated, small, encoded, chunked, typed)
    upstream = Upstream({route.__name__: route for route in routes}, unittest.addModuleCleanup)
    up = f"proxy_pass http://127.0.0.1:{upstream.port}/;"

    def http(on, off, fixed=""):
        return f"""
        {on}
        location /any/ {{ alias {root}/; gzip_types *; }}
        location = /made {{ return 200 "{"x" * 300}"; }}
        location /up/ {{ {up} }}
        location /up_off/ {{ {up} {off} }}
        location /cache/ {{ {up} proxy_cache pages; proxy_cache_valid 200 1h; }}
        location /again/ {{
            {up}
            proxy_cache pages;
            proxy_cache_key again$uri;
            proxy_cache_valid 200 1s;
            proxy_cache_revalidate on;
            add_header X-Cache $upstream_cache_status;
        }}
        location /ssi/ {{ alias {root}/; ssi on; }}
        location /fixed/ {{ alias {root}/; add_header Cache-Control no-transform; {fixed} }}
        location /proxied/ {{ alias {root}/; gzip_proxied any; }}
        location /not_proxied/ {{ alias {root}/; gzip_proxied off; }}
        location /vary_off/ {{ alias {root}/; gzip_vary off; }}
        location /off/ {{ alias {root}/; {off} }}
        """

    # What nginx's own gzip does not have.
    own = f"""
        set $bypass_query $arg_plain;
        location /guard/ {{ alias {root}/; autocompress_breach_guard on; }}
    """
    legacy = {"br": "brotli", "zstd": "zstd"}.get(CODING)
    if legacy:
        own += f"location /legacy/ {{ alias {root}/; autocompress off; {legacy} on; }}"
    if CODING != "gzip":
        # The type is in the variable for a 200, and nginx takes it out for a 304.
        rule = "autocompress_bypass $plain;"
        own += f"location /bypass/ {{ alias {root}/; {rule} }}"
        own += f"""
            location /bypass_proxy/ {{
                {up}
                proxy_cache pages;
                proxy_cache_valid 200 1h;
                access_log {bypass_log} probe;
                {rule}
            }}
            location /status_bypass/ {{
                alias {root}/;
                add_header X-Skip $status_skip always;
                autocompress_bypass $status_skip;
            }}
            location ~ ^/captures/(page)[.]html$ {{
                alias {root}/$1.html;
                autocompress_bypass $regex_skip;
                access_log {capture_log} captures if=$location_capture;
            }}
        """

    def cache(name):
        return f"proxy_cache_path {root}/{name} keys_zone=pages:1m;"

    outer = f"""
        map "$sent_http_content_type $bypass_query" $plain {{
            "text/html 1" 1;
            "text/html; charset=utf-8 1" 1;
            default "";
        }}
        map $status $status_skip {{ 200 1; default 0; }}
        map $status $regex_skip {{ ~^20(0)$ 0; default 0; }}
        map $1 $location_capture {{ page 1; default 0; }}
        log_format probe "$http_x_case|$sent_http_content_type|$plain";
        log_format captures "$http_x_case";
        {cache("module")}
    """
    module = Nginx(http(ON, OFF) + own, root, unittest.addModuleCleanup, outer=outer)
    # nginx's own gzip. The module sends Vary by itself.
    outer = f"gzip_vary on; {cache('plain')}"
    plain = Nginx(
        http(STOCK, "gzip off;", fixed="gzip off;"),
        root,
        unittest.addModuleCleanup,
        module=False,
        outer=outer,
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
    """RFC 9110, section 15.4.5: a 304 has the headers that the 200 would have, but no body
    and no coding. nginx's own gzip forgets Vary and the weak ETag."""

    # About the body, which a 304 does not have.
    BODY = ("content-type", "content-length", "content-encoding", "transfer-encoding")

    def get(self, path, headers, **options):
        """The answer, without a compressor for it."""
        start = len(module.module_log())
        response = fetch(module.port, path, headers, **options)
        self.assertNotIn("compressor", "\n".join(module.module_log(start)))
        return response

    def check(self, path, headers, coded, varies):
        """Every 304 of this page for a client that sends these headers."""
        full = fetch(module.port, path, headers)
        self.assertEqual(full.status, 200)
        self.assertEqual(full.headers.get("content-encoding"), CODING if coded else None)
        self.assertEqual("vary" in full.headers, varies)
        etag, date = full.headers["etag"], full.headers["last-modified"]
        self.assertEqual(etag.startswith("W/"), coded)
        strong = etag.removeprefix("W/")
        for condition in (
            {"If-None-Match": etag},
            {"If-None-Match": strong},
            {"If-None-Match": f'"other", W/{strong}'},
            {"If-None-Match": "*"},
            {"If-Modified-Since": date},
            {"If-Modified-Since": date, "If-None-Match": etag},
        ):
            for method in ("GET", "HEAD"):
                with self.subTest(path, headers=headers, condition=condition, method=method):
                    response = self.get(path, {**headers, **condition}, method=method)
                    self.assertEqual((response.status, response.wire), (304, b""))
                    self.assertEqual(
                        without(response.headers, "date"),
                        without(full.headers, "date", "accept-ranges", *self.BODY),
                    )
                    count = head_lines(response).count(b"\r\nVary: ")
                    self.assertEqual(count, int(varies))

    def test_page_that_is_compressed(self):
        for path in (
            "/page.html",
            "/threshold.html",
            # gzip_types * takes a response without a type too, as a 304 is.
            "/any/page.html",
            "/any/page.bin",
            # The 200 has Vary there too.
            "/vary_off/page.html",
            "/cache/cached/validated",
            "/cache/chunked/validated",
        ):
            with self.subTest(path=path):
                self.check(path, ACCEPT, coded=True, varies=True)
                self.check(path, {}, coded=False, varies=True)

    def test_page_that_stays_plain(self):
        """A plain 304 matches native nginx, with native gzip disabled for no-transform."""
        for path in (
            "/page.bin",
            "/short.html",
            "/any/short.html",
            "/cache/small/one",
            "/off/page.html",
            "/fixed/page.html",
        ):
            for headers in (ACCEPT, {}):
                with self.subTest(path=path, headers=headers):
                    self.check(path, headers, coded=False, varies=False)
                    full = fetch(module.port, path, headers)
                    conditions = {
                        "If-Modified-Since": full.headers["last-modified"],
                        "If-None-Match": full.headers["etag"],
                    }
                    response = fetch(module.port, path, {**headers, **conditions})
                    wanted = fetch(plain.port, path, {**(GZIP if headers else {}), **conditions})
                    self.assertEqual((response.status, wanted.status), (304, 304))
                    self.assertEqual(head_lines(response), head_lines(wanted))

    def test_status_dependent_cache_control_keeps_its_validator(self):
        root = web_root({"page.html": PAGE}, self.addCleanup)
        policies = {
            "on200": ("200 no-transform; default public;", True, "public"),
            "on304": ("304 no-transform; default public;", False, "no-transform"),
            "always": ("default no-transform;", True, "no-transform"),
            "never": ("default public;", False, "public"),
        }
        for name, (mapping, fixed, actual) in policies.items():
            server = Nginx(
                f"{ON} add_header Cache-Control $policy always;",
                root,
                self.addCleanup,
                outer=f"map $status $policy {{ {mapping} }}",
            )
            for method in ("GET", "HEAD"):
                with self.subTest(policy=name, method=method):
                    full = fetch(server.port, "/page.html", ACCEPT, method=method)
                    self.assertEqual(full.status, 200)
                    self.assertEqual(
                        full.headers.get("content-encoding"), None if fixed else CODING
                    )
                    tag = full.headers["etag"]
                    self.assertEqual(tag.startswith('W/"'), not fixed)
                    response = fetch(
                        server.port,
                        "/page.html",
                        {**ACCEPT, "If-None-Match": tag},
                        method=method,
                    )
                    self.assertEqual((response.status, response.wire), (304, b""))
                    self.assertEqual(response.headers["cache-control"], actual)
                    self.assertEqual(response.headers["etag"], tag)
                    self.assertEqual(response.headers.get("vary"), full.headers.get("vary"))

    def test_status_dependent_digest_keeps_its_validator(self):
        """The digest headers of the 200 decide for its 304, not those that the 304 has itself."""
        sha256 = base64.b64encode(hashlib.sha256(PAGE).digest()).decode()
        digests = {
            "Content-Digest": f"sha-256=:{sha256}:",
            "Repr-Digest": f"sha-256=:{sha256}:",
            "Digest": f"sha-256={sha256}",
            "Content-MD5": base64.b64encode(hashlib.md5(PAGE).digest()).decode(),
        }
        # The statuses that have the header.
        policies = {"on200": (200,), "on304": (304,), "always": (200, 304), "never": ()}
        modes = {"own": ON}
        if CODING in ("br", "zstd"):
            old = {"br": "brotli", "zstd": "zstd"}[CODING]
            modes["legacy"] = f"autocompress off; {old} on;"
        root = web_root({"page.html": PAGE}, self.addCleanup)
        maps, locations, cases = "", "", []
        for number, (name, value) in enumerate(digests.items()):
            for policy, statuses in policies.items():
                variable = f"$digest_{number}_{policy}"
                lines = "".join(f'{status} "{value}"; ' for status in statuses)
                maps += f'map $status {variable} {{ {lines}default ""; }}\n'
                for mode, directives in modes.items():
                    path = f"/{mode}/{policy}/{name}/"
                    locations += f"""
                        location {path} {{
                            alias {root}/;
                            add_header {name} {variable} always;
                            {directives}
                        }}
                    """
                    cases.append((f"{path}page.html", name.lower(), value, statuses))
        server = Nginx(locations, root, self.addCleanup, outer=maps)
        methods = ("GET", "HEAD")
        for path, name, value, statuses in cases:
            fixed = 200 in statuses
            for method in methods:
                full = fetch(server.port, path, ACCEPT, method=method)
                tag = full.headers["etag"]
                with self.subTest(path, status=200, method=method):
                    self.assertEqual(full.status, 200)
                    self.assertEqual(full.headers.get(name), value if fixed else None)
                    self.assertEqual(
                        full.headers.get("content-encoding"), None if fixed else CODING
                    )
                    self.assertEqual(tag.startswith("W/"), not fixed)
                    self.assertEqual("vary" in full.headers, not fixed)
                for again in methods:
                    with self.subTest(path, status=304, method=again, after=method):
                        response = fetch(
                            server.port, path, {**ACCEPT, "If-None-Match": tag}, method=again
                        )
                        self.assertEqual((response.status, response.wire), (304, b""))
                        self.assertEqual(
                            response.headers.get(name), value if 304 in statuses else None
                        )
                        self.assertEqual(
                            (response.headers["etag"], response.headers.get("vary")),
                            (tag, full.headers.get("vary")),
                        )

    def test_fixed_header_in_a_later_part_of_the_list(self):
        """nginx keeps the headers in parts of 20. "expires" rewrites Cache-Control where it
        is, so the headers that a 304 is judged by must be found in every part.
        The replay must leave the 304's repeated headers in origin order."""
        cache_control = ["no-transform", *(f"x-probe-{n}" for n in range(24))]
        links = [f"</asset-{n}>; rel=preload" for n in range(24)]

        def origin(request):
            request.send_response(200)
            for number in range(30):
                request.send_header(f"X-Filler-{number}", "public")
            request.send_header("Content-Type", "text/html")
            request.send_header("ETag", '"page"')
            request.send_header("Last-Modified", MODIFIED)
            request.send_header("Cache-Control", cache_control[0])
            for directive, link in zip(cache_control[1:], links, strict=True):
                request.send_header("Cache-Control", directive)
                request.send_header("Link", link)
            request.send_header("Content-Length", str(len(PAGE)))
            request.end_headers()
            request.wfile.write(PAGE)

        def values(response, name):
            return re.findall(rb"\r\n" + name + rb": ([^\r\n]+)", head_lines(response), re.I)

        root = web_root({}, self.addCleanup)
        upstream = Upstream({"page": origin}, self.addCleanup)
        server = Nginx(
            f"""{ON}
            location / {{
                proxy_pass http://127.0.0.1:{upstream.port};
                proxy_cache pages;
                proxy_cache_valid 200 1h;
                expires $expiry;
            }}""",
            root,
            self.addCleanup,
            outer=f"""
                proxy_cache_path {root}/later keys_zone=pages:1m;
                map $status $expiry {{ 200 epoch; default off; }}
            """,
        )
        full = fetch(server.port, "/page", ACCEPT)
        self.assertEqual(full.status, 200)
        # The 200 has no "no-transform" any more, so it is compressed.
        self.assertEqual(full.headers["cache-control"], "no-cache")
        self.assertEqual(values(full, b"Cache-Control"), [b"no-cache"])
        self.assertEqual(full.headers["content-encoding"], CODING)
        self.assertEqual(unpack(full.body), PAGE)
        self.assertEqual(full.headers["x-filler-29"], "public")
        self.assertEqual(values(full, b"Link"), [link.encode() for link in links])
        tag = full.headers["etag"]
        self.assertEqual(tag, 'W/"page"')
        response = fetch(server.port, "/page", {**ACCEPT, "If-None-Match": tag})
        self.assertEqual((response.status, response.wire), (304, b""))
        self.assertEqual(response.headers["etag"], tag)
        self.assertEqual(response.headers["last-modified"], MODIFIED)
        self.assertEqual(response.headers["vary"], full.headers["vary"])
        self.assertEqual(values(response, b"Cache-Control"), [v.encode() for v in cache_control])
        self.assertEqual(values(response, b"Link"), values(full, b"Link"))
        self.assertEqual(response.headers["x-filler-29"], "public")

    def test_status_dependent_expires_preserves_different_cache_control(self):
        def origin(request):
            request.reply(
                PAGE,
                {"Content-Type": "text/html", "ETag": '"page"', "Cache-Control": "no-transform"},
            )

        root = web_root({}, self.addCleanup)
        upstream = Upstream({"page": origin}, self.addCleanup)
        for expires_on in (200, 304):
            with self.subTest(expires_on=expires_on):
                server = Nginx(
                    f"""{ON}
                    location / {{
                        proxy_pass http://127.0.0.1:{upstream.port};
                        proxy_cache pages;
                        proxy_cache_valid 200 1h;
                        expires $expiry;
                    }}""",
                    root,
                    self.addCleanup,
                    outer=f"""
                        proxy_cache_path {root}/expiry-{expires_on} keys_zone=pages:1m;
                        map $status $expiry {{ {expires_on} epoch; default off; }}
                    """,
                )
                full = fetch(server.port, "/page", ACCEPT)
                self.assertEqual(full.status, 200)
                self.assertEqual(
                    full.headers["cache-control"],
                    "no-cache" if expires_on == 200 else "no-transform",
                )
                tag = full.headers["etag"]
                self.assertEqual(tag.startswith('W/"'), expires_on == 200)
                response = fetch(server.port, "/page", {**ACCEPT, "If-None-Match": tag})
                self.assertEqual((response.status, response.wire), (304, b""))
                self.assertEqual(
                    response.headers["cache-control"],
                    "no-cache" if expires_on == 304 else "no-transform",
                )
                self.assertEqual(response.headers["etag"], tag)
                self.assertEqual(response.headers.get("vary"), full.headers.get("vary"))

    def test_client_that_gets_it_plain(self):
        """Vary, and the strong ETag."""
        via = {**ACCEPT, "Via": "1.1 proxy"}
        self.check("/not_proxied/page.html", via, coded=False, varies=True)
        self.check("/proxied/page.html", via, coded=True, varies=True)
        cookie = {**ACCEPT, "Cookie": "a=b"}
        self.check("/guard/page.html", cookie, coded=False, varies=True)
        self.check("/guard/page.html", ACCEPT, coded=True, varies=True)

    @unittest.skipIf(CODING == "gzip", "a directive of autocompress on")
    def test_bypass(self):
        """Fails if the condition does not see the type of the page."""
        self.check("/bypass/page.html?plain=1", ACCEPT, coded=False, varies=True)
        self.check("/bypass/page.html", ACCEPT, coded=True, varies=True)
        self.check("/bypass_proxy/typed/one?plain=1", ACCEPT, coded=False, varies=True)
        self.check("/bypass_proxy/typed/one", ACCEPT, coded=True, varies=True)

    @unittest.skipIf(CODING == "gzip", "a directive of autocompress on")
    def test_bypass_uses_the_200_but_logs_the_304(self):
        path = "/bypass_proxy/typed/log?plain=1"
        full = fetch(module.port, path, {**ACCEPT, "X-Case": "full"})
        self.assertNotIn("content-encoding", full.headers)
        again = {**ACCEPT, "If-None-Match": full.headers["etag"], "X-Case": "conditional"}
        response = self.get(path, again)
        self.assertEqual((response.status, response.wire), (304, b""))
        self.assertNotIn("content-type", response.headers)
        self.assertEqual(response.headers["etag"], full.headers["etag"])

        def lines():
            return bypass_log.read_text().splitlines()

        wait_for(lambda: any(line.startswith("conditional|") for line in lines()), "the 304 log")
        observed = [line for line in lines() if line.startswith(("full|", "conditional|"))]
        self.assertEqual(observed, ["full|text/html; charset=utf-8|1", "conditional|-|"])

    @unittest.skipIf(CODING == "gzip", "a directive of autocompress on")
    def test_bypass_preserves_location_captures(self):
        path = "/captures/page.html"
        full = fetch(module.port, path, {**ACCEPT, "X-Case": "full"})
        self.assertEqual((full.status, full.headers["content-encoding"]), (200, CODING))
        again = {**ACCEPT, "If-None-Match": full.headers["etag"], "X-Case": "conditional"}
        response = self.get(path, again)
        self.assertEqual((response.status, response.wire), (304, b""))
        self.assertEqual(response.headers["etag"], full.headers["etag"])

        def logged():
            return "conditional" in capture_log.read_text().splitlines()

        wait_for(logged, "the conditional access log")
        self.assertEqual(capture_log.read_text().splitlines(), ["conditional"])

    @unittest.skipIf(CODING == "gzip", "a directive of autocompress on")
    def test_bypass_sees_what_the_headers_filter_changed(self):
        """A regex map that add_header evaluates sets captures, which are for the 200 what the
        bypass reads. The 304 needs those of its 200, and keeps its own for itself."""
        # The location's capture, the map, the condition, whether the 200 is compressed, and
        # the value of the condition's variable in the 304.
        cases = {
            "plain": ("x(0)", "$uri", "~[.](html)$ seen;", "$1", False, "html"),
            "coded": ("(x)0", "$uri", "~x(0)[.] seen;", "$1", True, "0"),
            "named": ("x(?<n>0)", "$uri", "~[.](?<n>html)$ seen;", "$n", False, "html"),
            "plain200": ("x(0)", "$status", "~^(2)00$ page; ~^3(0)4$ none;", "$1", False, "0"),
            "coded200": ("(x)0", "$status", "~^2(0)0$ page; ~^(3)04$ none;", "$1", True, "3"),
        }
        rules = {"own": f"{ON} autocompress_bypass", "zstd": f"{ON} zstd_bypass"}
        if CODING == "zstd":
            rules["legacy"] = "autocompress off; zstd on; zstd_bypass"
        root = web_root({"page.html": PAGE}, self.addCleanup)
        log = root / "values.log"
        maps, locations = "", ""
        for name, (pattern, source, lines, variable, _, _) in cases.items():
            maps += f'map {source} $probe_{name} {{ {lines} default ""; }}\n'
            # log_format takes no captures.
            maps += f"map {variable} $value_{name} {{ default {variable}; }}\n"
            maps += f'log_format {name} "$http_x_case $value_{name}";\n'
            for rule, directive in rules.items():
                locations += f"""
                    location ~ "^/{rule}/{name}/{pattern}[.]html$" {{
                        alias {root}/page.html;
                        add_header X-Probe $probe_{name};
                        add_header X-Value {variable};
                        access_log {log} {name};
                        {directive} {variable};
                    }}
                """
        server = Nginx(locations, root, self.addCleanup, outer=maps)
        logged = []
        for name, (*_, coded, value) in cases.items():
            for rule in rules:
                path = f"/{rule}/{name}/x0.html"
                full = fetch(server.port, path, {**ACCEPT, "X-Case": "full"})
                tag = full.headers["etag"]
                with self.subTest(path, status=200):
                    self.assertEqual(full.status, 200)
                    self.assertEqual(
                        full.headers.get("content-encoding"), CODING if coded else None
                    )
                    self.assertEqual(tag.startswith("W/"), coded)
                for method in ("GET", "HEAD"):
                    case = f"{method}{path}"
                    again = {**ACCEPT, "If-None-Match": tag, "X-Case": case}
                    response = fetch(server.port, path, again, method=method)
                    logged.append(f"{case} {value}")
                    with self.subTest(path, status=304, method=method):
                        self.assertEqual((response.status, response.wire), (304, b""))
                        self.assertEqual(response.headers["x-value"], value)
                        self.assertEqual(response.headers["etag"], tag)
                        self.assertEqual(response.headers.get("vary"), full.headers.get("vary"))

        def lines_of_304():
            lines = log.read_text().splitlines()
            return [line for line in lines if not line.startswith("full ")]

        wait_for(lambda: len(lines_of_304()) == len(logged), "the log of every 304")
        self.assertEqual(sorted(lines_of_304()), sorted(logged))

    @unittest.skipUnless(CODING in ("br", "zstd"), "Brotli and zstd legacy directives")
    def test_legacy(self):
        self.check("/legacy/page.html", ACCEPT, coded=True, varies=True)
        self.check("/legacy/page.html", {}, coded=False, varies=True)

    @unittest.skipIf(CODING == "gzip", "a directive of autocompress on")
    def test_status_bypass_keeps_its_validator(self):
        path = "/status_bypass/page.html"
        full = fetch(module.port, path, ACCEPT)
        tag = full.headers["etag"]
        self.assertRegex(tag, r'^"')
        self.assertEqual(full.headers["x-skip"], "1")
        response = self.get(path, {**ACCEPT, "If-None-Match": tag})
        self.assertEqual((response.status, response.wire), (304, b""))
        self.assertEqual(response.headers["x-skip"], "0")
        self.assertEqual(response.headers["etag"], tag)

    def test_page_that_has_a_coding(self):
        """It is not for this module, so its 304 is that of nginx."""
        path = "/cache/encoded/one"
        for server in (module, plain):
            self.assertEqual(fetch(server.port, path, ACCEPT).headers["content-encoding"], "other")
        again = {**ACCEPT, "If-None-Match": '"v1"'}
        response = self.get(path, again)
        self.assertEqual(response.status, 304)
        self.assertEqual(response.headers["etag"], '"v1"')
        self.assertEqual(head_lines(response), head_lines(fetch(plain.port, path, again)))

    def test_revalidated_cache(self):
        """After revalidation nginx evaluates the client's condition against the cached page.
        A matching validator yields 304 and a nonmatching one yields 200."""
        path = "/again/revalidated/one"
        fetch(module.port, path)
        for headers, condition, wanted in (
            (ACCEPT, 'W/"v1"', (304, 'W/"v1"')),
            ({}, '"v1"', (304, '"v1"')),
            (ACCEPT, '"other"', (200, 'W/"v1"')),
        ):
            with self.subTest(headers=headers, condition=condition):
                found = []

                def expired(headers=headers, condition=condition, found=found):
                    found[:] = [fetch(module.port, path, {**headers, "If-None-Match": condition})]
                    self.assertIn(found[0].headers["x-cache"], ("HIT", "REVALIDATED"))
                    return found[0].headers["x-cache"] == "REVALIDATED"

                wait_for(expired, "the end of the time in the cache", 60)
                response = found[0]
                self.assertEqual((response.status, response.headers["etag"]), wanted)
                self.assertEqual(response.headers["vary"], "Accept-Encoding")

    def test_page_with_parts(self):
        """SSI takes ETag and Last-Modified out of the 200, but nginx still has them to
        compare with. The parts are subrequests with the client's conditions."""
        etag = fetch(module.port, "/off/parts.html").headers["etag"]
        response = self.get("/ssi/parts.html", {**ACCEPT, "If-None-Match": etag})
        self.assertEqual((response.status, response.wire), (304, b""))
        self.assertEqual(response.headers["etag"], f"W/{etag}")
        self.assertEqual(response.headers["vary"], "Accept-Encoding")
        part = fetch(module.port, "/off/page.html").headers["etag"]
        response = fetch(module.port, "/ssi/parts.html", {**ACCEPT, "If-None-Match": part})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["vary"], "Accept-Encoding")
        self.assertEqual(unpack(response.body), SSI_PREFIX + PAGE + b"<p>after</p>")

    def test_conditions_are_those_of_nginx(self):
        """If-Match compares with the strong ETag, so the weak one that the client has does not
        match. RFC 9110, section 13.1.1, asks for that."""
        old, new = "Mon, 01 Jan 2001 00:00:00 GMT", "Fri, 01 Jan 2100 00:00:00 GMT"
        for path in ("/page.html", "/cache/cached/conditions", "/page.bin"):
            strong = fetch(plain.port, path).headers["etag"]
            self.assertRegex(strong, '^"')
            for conditions, code in (
                ({"If-Match": strong}, 200),
                ({"If-Match": f"W/{strong}"}, 412),
                ({"If-Match": "*"}, 200),
                ({"If-Match": '"other"'}, 412),
                ({"If-Match": strong, "If-None-Match": strong}, 304),
                ({"If-Match": strong, "If-None-Match": f"W/{strong}"}, 304),
                ({"If-Match": f"W/{strong}", "If-None-Match": strong}, 412),
                ({"If-Unmodified-Since": new}, 200),
                ({"If-Unmodified-Since": old}, 412),
                ({"If-Unmodified-Since": new, "If-None-Match": strong}, 304),
                ({"If-Unmodified-Since": old, "If-None-Match": strong}, 412),
                ({"If-None-Match": '"other"'}, 200),
                ({"If-Modified-Since": old}, 200),
            ):
                with self.subTest(path, conditions=conditions):
                    response = fetch(module.port, path, {**ACCEPT, **conditions})
                    reference = fetch(plain.port, path, {**GZIP, **conditions})
                    self.assertEqual((response.status, reference.status), (code, code))
                    if code == 200 and path != "/page.bin":
                        self.assertEqual(response.headers["etag"], f"W/{strong}")
                        self.assertEqual(unpack(response.body), PAGE)
                    if code == 304 and path != "/page.bin":
                        # This is all that differs.
                        reference.headers |= {"vary": "Accept-Encoding", "etag": f"W/{strong}"}
                    if code == 304:
                        self.assertEqual(
                            without(response.headers, "date"), without(reference.headers, "date")
                        )

    def test_if_range(self):
        """It takes a strong ETag only (RFC 9110, section 13.1.5), also in a request with a
        condition for a 304. Without a match the client gets the whole page."""
        for path in ("/page.html", "/page.bin"):
            strong = fetch(plain.port, path).headers["etag"]
            for tag, code in ((strong, 206), (f"W/{strong}", 200)):
                again = {"Range": "bytes=0-9", "If-Range": tag, "If-None-Match": '"other"'}
                for accepts in (ACCEPT, {}):
                    # A page that is compressed has no ranges.
                    coded = bool(accepts) and path == "/page.html"
                    with self.subTest(path, tag=tag, accepts=accepts):
                        response = fetch(module.port, path, {**accepts, **again})
                        reference = fetch(plain.port, path, {**(accepts and GZIP), **again})
                        self.assertEqual(response.status, 200 if coded else code)
                        self.assertEqual(reference.status, response.status)
                        if coded:
                            self.assertEqual(response.headers.get("content-encoding"), CODING)
                            self.assertEqual(unpack(response.body), PAGE)
                        else:
                            self.assertEqual(response.body, PAGE[:10] if code == 206 else PAGE)


if __name__ == "__main__":
    unittest.main()
