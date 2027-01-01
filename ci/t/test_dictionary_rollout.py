"""The dictionary rollout recipes of docs/README.md, run as written: an nginx with this module
behind an nginx cache that terminates HTTPS. Changed in them is only what depends on the machine:
ports and paths.

The client is Python with the reference decoders, libzstd and libbrotlidec of the system.
"""

import hashlib
import json
import os
import random
import re
import socket
import ssl
import subprocess
import unittest
from pathlib import Path

from harness import Nginx, Response, Upstream, free_port, gunzip, read_all, web_root
from test_dictionaries import (
    DCB_MAGIC,
    MAGIC,
    headers_of,
    named,
    reload,
    unbrotli,
    unzstd,
    vary_of,
)

GUIDE = Path(os.environ.get("DOCS_README", Path(__file__).resolve().parents[2] / "docs/README.md"))
FENCE = re.compile(r"^```nginx\n(.*?)^```$", re.MULTILINE | re.DOTALL)
CACHE = "Dictionary cache in front"
JSON = "Dictionary recipe: recurring JSON"
ASSETS = "Dictionary recipe: versioned JavaScript and CSS"
RETIRED_ASSETS = "Retire versioned assets"
VARY = ["Accept-Encoding", "Available-Dictionary, Sec-Fetch-Site"]


def recipe(title):
    [block] = [
        block
        for block in FENCE.findall(GUIDE.read_text(encoding="utf-8"))
        if block.startswith(f"# {title}\n")
    ]
    return block


def replaced(text, old, new):
    if old not in text:
        raise AssertionError(f"the recipe no longer has {old!r}")
    return text.replace(old, new)


def filler(seed):
    """Text that is in no other block, so that a body made against it needs exactly it."""
    return random.Random(seed).randbytes(3000).hex()


def versions(template):
    """Two dictionaries, and a page that has parts which only one of them has."""
    both, first, second, new = (filler(seed) for seed in (1, 2, 3, 4))
    return (
        template(both, first),
        template(both, second),
        template(both, first[:3000], second[3000:], new[:200]),
    )


def as_json(*parts):
    return json.dumps({"items": [{"sku": part, "state": "in stock"} for part in parts]}).encode()


def as_script(*parts):
    return "".join(f'export const p{n} = "{part}";\n' for n, part in enumerate(parts)).encode()


def as_style(*parts):
    return "".join(
        f'.p{n}::after {{ content: "{part}"; }}\n' for n, part in enumerate(parts)
    ).encode()


class Kind:
    """One sort of response: its URL, the dictionary of each version and the newest page."""

    def __init__(self, recipe_title, url, dictionary_url, template):
        self.recipe = recipe_title
        self.url = url
        self.dictionary_url = dictionary_url
        self.old, self.new, self.page = versions(template)


KINDS = {
    "json": Kind(JSON, "/api/items", "/dictionaries/api-v{}.dict", as_json),
    "js": Kind(ASSETS, "/assets/app-v3.js", "/assets/app-v{}.js", as_script),
    "css": Kind(ASSETS, "/assets/app-v3.css", "/assets/app-v{}.css", as_style),
}


class Rollout:
    """The two servers of a recipe and its client."""

    def __init__(self, title, add_cleanup, front="", origin=None, staged_assets=False):
        root = web_root({}, add_cleanup)
        self.root = root
        self.dictionaries = (
            web_root({}, add_cleanup) if title == ASSETS else root
        ) / "dictionaries"
        self.dictionaries.mkdir()
        (root / "assets").mkdir()
        for kind in KINDS.values():
            if kind.recipe != title:
                continue
            for number, content in ((1, kind.old), (2, kind.new)):
                name = Path(kind.dictionary_url.format(number)).name
                (self.dictionaries / name).write_bytes(content)
                if title == ASSETS and (number == 1 or not staged_assets):
                    (root / "assets" / name).write_bytes(content)
            if title == ASSETS:
                (root / kind.url[1:]).write_bytes(kind.page)

        self.origin_port = free_port()
        text = recipe(title)
        text = replaced(text, "listen 127.0.0.1:8081;", f"listen 127.0.0.1:{self.origin_port};")
        text = replaced(text, "/etc/nginx/dictionaries/", f"{self.dictionaries}/")
        if title == JSON:
            upstream = Upstream({"api": self.application}, add_cleanup)
            text = replaced(text, "127.0.0.1:8080;", f"127.0.0.1:{upstream.port};")
        else:
            text = replaced(text, "root /var/www/example;", f"root {root};")
        self.origin = Nginx("", root, add_cleanup, outer=origin(text) if origin else text)

        key, certificate = root / "key.pem", root / "certificate.pem"
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256"]
            + ["-nodes", "-subj", "/CN=example.com", "-addext", "subjectAltName=DNS:example.com"]
            + ["-keyout", key, "-out", certificate],
            capture_output=True,
            check=True,
        )
        self.context = ssl.create_default_context(cafile=certificate)
        self.port = free_port()
        cache = web_root({}, add_cleanup)
        text = recipe(CACHE)
        for old, new in (
            ("listen 443 ssl;", f"listen 127.0.0.1:{self.port} ssl;"),
            ("/etc/nginx/tls/example.com.crt", str(certificate)),
            ("/etc/nginx/tls/example.com.key", str(key)),
            ("/var/cache/nginx/dictionaries", f"{cache}/cache"),
            ("127.0.0.1:8081;", f"127.0.0.1:{self.origin_port};"),
            ("proxy_cache dictionaries;", f"proxy_cache dictionaries;\n{front}"),
        ):
            text = replaced(text, old, new)
        Nginx("", cache, add_cleanup, module=False, outer=text)

    def publish_assets(self):
        for kind in (KINDS["js"], KINDS["css"]):
            name = Path(kind.dictionary_url.format(2)).name
            (self.root / "assets" / name).write_bytes(kind.new)

    def fetch_origin(self, path):
        sock = socket.create_connection(("127.0.0.1", self.origin_port), 30)
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: example.com\r\nConnection: close\r\n\r\n".encode()
        )
        return Response(read_all(sock))

    @staticmethod
    def application(request):
        if request.headers.get("Accept-Encoding") is not None:
            request.reply(b"Unexpected Accept-Encoding", status=400)
            return
        headers = {"Content-Type": "application/json", "Cache-Control": "max-age=600"}
        request.reply(KINDS["json"].page, headers)

    def fetch(self, path, headers=()):
        lines = [f"GET {path} HTTP/1.1", "Host: example.com", "Connection: close"]
        lines += [f"{name}: {value}" for name, value in headers]
        plain = socket.create_connection(("127.0.0.1", self.port), 30)
        sock = self.context.wrap_socket(plain, server_hostname="example.com")
        sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        return Response(read_all(sock))


class Client:
    def __init__(self, dictionary=None, coding=None, accept=None, site=None, gets=None):
        self.dictionary = dictionary
        takes = f"gzip, br, zstd, {coding}" if coding else "gzip, br, zstd"
        self.accept = takes if accept is None else accept
        self.headers = headers_of(
            self.accept or None, [named(dictionary)] if dictionary else [], site
        )
        # The dictionary coding that it must get, None for a current coding.
        self.gets = gets


def clients(old, new):
    """Who asks: with the old, the new and no dictionary, for dcz and dcb."""
    result = {
        "none": Client(),
        "takes nothing": Client(new, accept=""),
        "unknown": Client(b"another", "dcz"),
        "current codings only": Client(new),
        "another site": Client(new, "dcz", site="cross-site"),
        "both codings": Client(old, "dcb, dcz", gets="dcz"),
    }
    for coding in ("dcz", "dcb"):
        result[f"old {coding}"] = Client(old, coding, gets=coding)
        result[f"new {coding}"] = Client(new, coding, gets=coding)
        result[f"none {coding}"] = Client(None, coding)
    return result


class Case(unittest.TestCase):
    def decoded(self, response, client, page):
        """The response is the page for this client, in a coding that it can read."""
        self.assertEqual(response.status, 200)
        coding = response.headers.get("content-encoding")
        body = response.body
        if client.gets:
            self.assertEqual(coding, client.gets)
            digest = hashlib.sha256(client.dictionary).digest()
            if coding == "dcz":
                self.assertEqual(body[:40], MAGIC + digest)
                plain = unzstd(body, client.dictionary)
            else:
                self.assertEqual(body[:36], DCB_MAGIC + digest)
                plain = unbrotli(body[36:], client.dictionary)
        elif not client.accept:
            self.assertIsNone(coding)
            plain = body
        else:
            self.assertIn(coding, ("zstd", "br", "gzip"))
            if coding == "zstd":
                plain = unzstd(body)
            elif coding == "br":
                plain = unbrotli(body)
            else:
                plain = gunzip(body)
        self.assertTrue(plain == page, "not the page")

    def needs_its_dictionary(self, response, client, other, page):
        """A body with a dictionary is not the page for a client with the other one."""
        body = response.body
        try:
            if client.gets == "dcz":
                plain = unzstd(body, other)
            else:
                plain = unbrotli(body[36:], other)
        except ValueError:
            return
        self.assertFalse(plain == page, "made without the dictionary")

    def published(self, rollout, kind):
        """The dictionaries as a client gets them, over HTTPS."""
        result = []
        for number in (1, 2):
            response = rollout.fetch(kind.dictionary_url.format(number))
            self.assertEqual(response.status, 200)
            self.assertIsNone(response.headers.get("content-encoding"))
            match = f"/assets/app-*{Path(kind.url).suffix}" if kind.recipe == ASSETS else "/api/*"
            self.assertEqual(response.headers["use-as-dictionary"], f'match="{match}"')
            self.assertIn("max-age=", response.headers["cache-control"])
            result.append(response.body)
        self.assertEqual(result, [kind.old, kind.new])
        return tuple(result)

    def isolated(self, rollout, kind, order, url):
        """A miss for each client, then hits for all: each can read what it gets."""
        everyone = clients(*self.published(rollout, kind))
        names = order(list(everyone))
        for turn, status in ((names, "MISS"), (names, "HIT"), (names[::-1], "HIT")):
            for name in turn:
                with self.subTest(name, status=status):
                    client = everyone[name]
                    response = rollout.fetch(url, client.headers)
                    self.decoded(response, client, kind.page)
                    self.assertEqual(response.headers["x-cache-status"], status)
                    self.assertEqual(vary_of(response), VARY)
                    if client.gets:
                        other = kind.new if client.dictionary == kind.old else kind.old
                        self.needs_its_dictionary(response, client, other, kind.page)


class Recipes(Case):
    @classmethod
    def setUpClass(cls):
        cls.rollouts = {title: Rollout(title, cls.addClassCleanup) for title in (JSON, ASSETS)}

    def test_each_client_gets_what_it_can_read(self):
        for name, kind in KINDS.items():
            with self.subTest(name):
                rollout = self.rollouts[kind.recipe]
                self.isolated(rollout, kind, list, f"{kind.url}?order=1")
                self.isolated(rollout, kind, lambda names: names[::-1], f"{kind.url}?order=2")

    def test_the_json_answer_names_the_new_dictionary(self):
        response = self.rollouts[JSON].fetch(KINDS["json"].url)
        self.assertEqual(
            response.headers["link"],
            '</dictionaries/api-v2.dict>; rel="compression-dictionary"',
        )


class Versions(Case):
    """The steps of the guide on a running server: introduce, then retire."""

    def test_introduce_and_retire(self):
        for name, kind in KINDS.items():
            with self.subTest(name):
                self.steps(kind)

    def steps(self, kind):
        suffix = Path(kind.url).suffix or ".dict"
        stem = "api" if kind.recipe == JSON else "app"
        written = {}

        def line(number):
            return f"zstd_dcz_dict_file {written['directory']}/{stem}-v{number}{suffix};"

        def link(number):
            return f'</dictionaries/api-v{number}.dict>; rel="compression-dictionary"'

        def without_the_new(text):
            """The recipe as it is before version 2, which nothing offers then either."""
            [written["directory"]] = set(re.findall(r"zstd_dcz_dict_file (\S+)/", text))
            written["published"] = text
            written["added"] = replaced(text, link(2), link(1)) if kind.recipe == JSON else text
            written["before"] = replaced(written["added"], line(2), "")
            return written["before"]

        rollout = Rollout(kind.recipe, self.addCleanup, origin=without_the_new, staged_assets=True)
        config = rollout.origin.work / "nginx.conf"

        def apply(old, new):
            config.write_text(replaced(config.read_text(), old, new))
            reload(rollout.origin)

        old = Client(kind.old, "dcz", gets="dcz")
        new = Client(kind.new, "dcz", gets="dcz")
        without = Client(kind.new, "dcz")

        def check(client, url, status, offered=2):
            response = rollout.fetch(f"{kind.url}?{url}", client.headers)
            self.assertEqual(response.headers["x-cache-status"], status)
            self.decoded(response, client, kind.page)
            if kind.recipe == JSON:
                self.assertEqual(response.headers["link"], link(offered))

        def asset_phase(published):
            for asset in (KINDS["js"], KINDS["css"]):
                private_path = f"/dictionaries/{Path(asset.dictionary_url.format(2)).name}"
                private_response = rollout.fetch_origin(private_path)
                self.assertEqual(private_response.status, 404)
                self.assertNotIn("use-as-dictionary", private_response.headers)
                response = rollout.fetch_origin(asset.dictionary_url.format(2))
                if published:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.body, asset.new)
                    self.assertEqual(
                        response.headers.get("use-as-dictionary"),
                        f'match="/assets/app-*{Path(asset.url).suffix}"',
                    )
                else:
                    self.assertNotIn("use-as-dictionary", response.headers)
                    self.assertEqual(response.status, 404)

        if kind.recipe == ASSETS:
            asset_phase(False)
        check(old, "before", "MISS", offered=1)
        check(without, "before", "MISS", offered=1)
        apply(written["before"], written["added"])
        # Every server can use the new one before any response offers it.
        if kind.recipe == ASSETS:
            asset_phase(False)
        check(new, "added", "MISS", offered=1)
        if kind.recipe == JSON:
            apply(written["added"], written["published"])
        else:
            rollout.publish_assets()
            asset_phase(True)
        check(old, "during", "MISS")
        check(new, "during", "MISS")
        # The cache goes on offering the old one until its copy expires.
        check(old, "before", "HIT", offered=1)
        if kind.recipe == ASSETS:
            text = config.read_text()
            marker = "zstd_dcz_assume_secure_transport on;"
            text = replaced(text, marker, f"{marker}\n{recipe(RETIRED_ASSETS)}")
            config.write_text(text)
            reload(rollout.origin)
            asset_phase(True)
            old_asset = rollout.fetch_origin(f"{kind.dictionary_url.format(1)}?suppressed")
            self.assertEqual(old_asset.status, 200)
            self.assertNotIn("use-as-dictionary", old_asset.headers)
            check(old, "suppressed", "MISS")
            # Simulate the interval; these reloads do not wait for max-age to elapse.
            apply(line(1), "")
        else:
            apply(line(1), "")
        # What the cache has stays right for the client that it was made for.
        check(old, "during", "HIT")
        check(new, "during", "HIT")
        check(Client(kind.old, "dcz"), "after", "MISS")
        check(new, "after", "MISS")
        if kind.recipe == ASSETS:
            asset_phase(True)
            old_asset = rollout.fetch(f"{kind.dictionary_url.format(1)}?after")
            current_asset = rollout.fetch(f"{kind.dictionary_url.format(2)}?after")
            self.assertNotIn("use-as-dictionary", old_asset.headers)
            self.assertIn("use-as-dictionary", current_asset.headers)


class Control(Case):
    """A cache that leaves the dictionary out of what tells its copies apart is found."""

    def test_a_cache_without_vary(self):
        for name, kind in KINDS.items():
            with self.subTest(name):
                rollout = Rollout(kind.recipe, self.addCleanup, front="proxy_ignore_headers Vary;")
                everyone = clients(kind.old, kind.new)
                first = rollout.fetch(kind.url, everyone["old dcz"].headers)
                self.decoded(first, everyone["old dcz"], kind.page)
                for other in ("new dcz", "none"):
                    response = rollout.fetch(kind.url, everyone[other].headers)
                    self.assertEqual(response.headers["x-cache-status"], "HIT")
                    with self.assertRaises(AssertionError):
                        self.decoded(response, everyone[other], kind.page)


if __name__ == "__main__":
    unittest.main()
