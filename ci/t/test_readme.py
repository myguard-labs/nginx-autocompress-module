"""The configuration in README.md, on top of the nginx.conf that distributions ship.

A directive that is there twice in one block stops the server, so lines that work in a file
of their own can fail in the one that a reader has. ci/t/nginx-conf/ has that file from
Debian, nginx.org and Angie. The lines come from README.md itself, and go where it says:

- "load_module" lines at the top of the file
- of a block "http { }" what is in it, in the http block
- of a whole configuration, one with "events", its http block in the same way
- a location in a server of the site
- anything else in the http block

If the README says that a distribution's `nginx.conf` already has a line, as in "Debian's
`nginx.conf` already has `name value;`", in the text before a block, that line of the block is left out
there. If it says so and it is not true, that is a failure too.
"""

import os
import re
import resource
import shutil
import subprocess
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path

from harness import GZIP, MAX_RESPONSE, MODULE_SO, NGINX_BIN, Nginx, Upstream, free_port, gunzip

ROOT = Path(__file__).resolve().parents[2]
README = Path(os.environ.get("README", ROOT / "README.md"))
# The name in the README, and the file.
DISTRIBUTIONS = {"Debian": "debian", "nginx.org": "nginx.org", "Angie": "angie"}
PAGE = b"<p>A page that is worth to compress.</p>\n" * 400
FENCE = re.compile(r"^```nginx\n(.*?)^```$", re.MULTILINE | re.DOTALL)
HTTP = re.compile(r"^http \{\n(.*?)^\}$", re.MULTILINE | re.DOTALL)
LOAD_MODULE = re.compile(
    r"""^[ \t]*load_module[ \t]+("[^"\r\n]+"|'[^'\r\n]+'|[^\s;#]+)[ \t]*;""",
    re.MULTILINE,
)
LISTEN = re.compile(
    r"""(?P<ignored>\#[^\r\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
    r"|(?P<active>\blisten[ \t]+[^;#\r\n]*;)"
)
MODULE_BASENAME = "libngx_http_autocompress_filter_module.so"
SERVER = re.compile(r"^([ \t]*)server[ \t]*\{", re.MULTILINE)
EXAMPLE_HOST = "readme-example.test"
SITE_HOST = "packaged-site.test"
EXAMPLE_PROXY = re.compile(r"^([ \t]*proxy_pass[ \t]+http://127\.0\.0\.1:)8080(?=[ \t]*;)", re.M)


def packaged(distribution):
    return (
        Path(__file__).parent / "nginx-conf" / f"{DISTRIBUTIONS[distribution]}.conf"
    ).read_text()


class Recipe:
    """One block of the README, with the text between it and the block before it."""

    def __init__(self, text, before):
        self.before = before
        self.name = next(line for line in text.splitlines() if line.strip())
        for path in LOAD_MODULE.findall(text):
            name = Path(path.strip("\"'")).name
            if name != MODULE_BASENAME:
                raise AssertionError(f"README.md: expected {MODULE_BASENAME}, found {name!r}")
        self.top = self.http = self.site = ""
        inside = HTTP.search(text)
        # What this turns on must work, not only be accepted.
        self.compresses = bool(inside)
        if inside:
            self.http = inside[1]
        elif re.fullmatch(r"(\s*load_module [^;]*;)+\s*", text):
            self.top = text
        elif text.startswith("location "):
            self.site = text
        else:
            self.http = text

    def without(self, distribution):
        """The lines for the http block, less those that the README says are there."""

        # The packages put more spaces after a name than a README does.
        def words(line):
            return " ".join(line.strip().split(maxsplit=1))

        lines = self.http.splitlines()
        said = rf"{re.escape(distribution)}'s\s+`nginx\.conf`\s+already\s+has\s+`([^`]+)`"
        there = [words(line) for line in HTTP.search(packaged(distribution))[1].splitlines()]
        for line in map(words, re.findall(said, self.before)):
            directive = re.compile(rf"{re.escape(line)}(?:[ \t]*#.*)?")
            if not any(directive.fullmatch(other) for other in there):
                raise AssertionError(f"README.md: {distribution} does not have {line!r}")
            remaining = [other for other in lines if not directive.fullmatch(words(other))]
            if len(remaining) == len(lines):
                raise AssertionError(f"README.md: {line!r} is not in the block after that")
            lines = remaining
        return "\n".join(lines)


def recipes(readme):
    # Text, block, text, block, ..., text.
    parts = FENCE.split(readme)
    return [Recipe(block, before) for before, block in zip(parts[::2], parts[1::2], strict=False)]


RECIPES = recipes(README.read_text())
# The other lines need the module, so this one is always there.
LOAD = [recipe.top for recipe in RECIPES if recipe.top]


def configuration(work, port, distribution, http="", site=""):
    """The nginx.conf of a distribution with these lines, and the files it includes.

    Changed is only what depends on the machine: paths, the user, the number of workers and
    of files, and the addresses to listen on.
    """
    address = f"listen 127.0.0.1:{port}"
    text = packaged(distribution)
    files = work / "etc"
    (files / "modules-enabled").mkdir(parents=True, exist_ok=True)
    shutil.copy(Path(NGINX_BIN).parents[1] / "conf" / "mime.types", files)
    (work / "html").mkdir(exist_ok=True)
    (work / "html/index.html").write_bytes(PAGE)
    cpu = 1 << min(os.sched_getaffinity(0))
    for directive, value in {
        "user": "root" if os.geteuid() == 0 else "nobody",
        "worker_processes": "1",
        "worker_cpu_affinity": f"{cpu:b}",
        "worker_rlimit_nofile": resource.getrlimit(resource.RLIMIT_NOFILE)[0],
    }.items():
        text = re.sub(rf"^{directive}\s[^;]*;", f"{directive} {value};", text, flags=re.M)
    text = re.sub(r"/etc/(nginx|angie)/", f"{files}/", text)
    text = re.sub(r"/var/log/(nginx|angie)/", f"{work}/", text)
    text = re.sub(r"/run/(nginx|angie)\.pid", f"{work}/nginx.pid", text)

    # Give the README's dictionary example two distinct files inside this test server.
    for version in (1, 2):
        name = f"app-v{version}.js"
        example = f"/etc/nginx/dictionaries/{name}"
        if example in site:
            dictionary = files / "dictionaries" / name
            dictionary.parent.mkdir(exist_ok=True)
            dictionary.write_text(f"export const version = {version};\n", encoding="utf-8")
            site = site.replace(example, str(dictionary))

    # The site is where the package looks for it.
    include = re.findall(r"^\s*include\s+(\S+)/\*\S*;", HTTP.search(text)[1], re.M)[-1]
    Path(include).mkdir(exist_ok=True)
    (Path(include) / "site.conf").write_text(
        f"server {{\n{address} default_server;\nserver_name {SITE_HOST};\nroot html;\n{site}\n}}\n"
    )

    if SERVER.search(http):
        listeners = any(match["active"] for match in LISTEN.finditer(http))
        http = LISTEN.sub(lambda match: f"{address};" if match["active"] else match[0], http)
        name = f"server_name {EXAMPLE_HOST};"
        if not listeners:
            name += f" {address};"
        http, servers = SERVER.subn(rf"\1server {{ {name}", http)
        if servers != 1:
            raise AssertionError("README.md: expected one server in the example")
    load = re.sub(r"load_module [^;]*;", f"load_module {MODULE_SO};", "".join(LOAD))
    text = text.replace(
        "\nhttp {\n", f"\nhttp {{\nadd_header X-Readme-Server $server_name;\n{http}\n", 1
    )
    return f"{load}\ndaemon off;\n{text}"


class Packaged(Nginx):
    """A server with the nginx.conf of a distribution."""

    def _config(self, lines, *_):
        return configuration(self.work, self.port, *lines)


def refusal(*lines):
    """What nginx -t says about the configuration, or None if it is good."""
    with tempfile.TemporaryDirectory(prefix="autocompress-readme-") as work:
        path = Path(work) / "nginx.conf"
        path.write_text(configuration(Path(work), free_port(), *lines))
        result = subprocess.run(
            [NGINX_BIN, "-t", "-p", work, "-c", path, "-e", "stderr"],
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    return result.stderr if result.returncode else None


class Readme(unittest.TestCase):
    def test_every_block(self):
        """Fails if a line of the README is wrong, or is in one of the files already."""
        self.assertEqual(len(LOAD), 1, "how to load the module")
        self.assertTrue(any(recipe.compresses for recipe in RECIPES), "nothing turns it on")
        for distribution in DISTRIBUTIONS:
            for number, recipe in enumerate(RECIPES, 1):
                with self.subTest(distribution, block=number, starts=recipe.name):
                    self.check(distribution, recipe)

    def check(self, distribution, recipe):
        site = recipe.site
        if EXAMPLE_PROXY.search(site):
            upstream = Upstream({"": self.reply_without_accept_encoding}, self.addCleanup)
            site = EXAMPLE_PROXY.sub(rf"\g<1>{upstream.port}", site)
        lines = (distribution, recipe.without(distribution), site)
        self.assertIsNone(refusal(*lines))
        example = bool(SERVER.search(lines[1]))
        host = EXAMPLE_HOST if example else SITE_HOST
        nginx = Packaged(lines, None)
        try:
            self.check_response(nginx.port, host, host, recipe.compresses)
            if example:
                # An unmatched Host reaches the packaged default on the same socket.
                self.check_response(nginx.port, "unknown.test", SITE_HOST, False)
        finally:
            nginx.stop()

    @staticmethod
    def reply_without_accept_encoding(request):
        if request.headers.get("Accept-Encoding") is None:
            request.reply(PAGE)
        else:
            request.reply(b"Unexpected Accept-Encoding", status=400)

    def check_response(self, port, host, server, compresses):
        connection = HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            connection.request("GET", "/", headers={**GZIP, "Host": host})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("X-Readme-Server"), server)
            encoding = response.getheader("Content-Encoding")
            if compresses:
                self.assertEqual(encoding, "gzip")
            body = response.read(MAX_RESPONSE + 1)
            self.assertLessEqual(len(body), MAX_RESPONSE)
            self.assertEqual(gunzip(body) if encoding == "gzip" else body, PAGE)
        finally:
            connection.close()


class Control(unittest.TestCase):
    """What must be found is found."""

    def test_documented_module_basename(self):
        load = f"load_module /path/to/{MODULE_BASENAME};"
        for text in (load, f"{load}\nevents {{}}\nhttp {{\n}}\n"):
            with self.subTest(text=text):
                self.assertEqual(len(recipes(f"```nginx\n{text}\n```")), 1)
                wrong = text.replace(MODULE_BASENAME, "wrong_module.so")
                with self.assertRaisesRegex(AssertionError, "found 'wrong_module.so'"):
                    recipes(f"```nginx\n{wrong}\n```")

    def test_commented_listener(self):
        with tempfile.TemporaryDirectory(prefix="autocompress-readme-") as work:
            config = configuration(
                Path(work),
                12345,
                "nginx.org",
                "    server {\n        # listen 127.0.0.1:8080;\n    }",
            )
        self.assertIn(f"server_name {EXAMPLE_HOST}; listen 127.0.0.1:12345;", config)
        self.assertIn("# listen 127.0.0.1:8080;", config)

    def test_a_line_twice(self):
        for distribution in DISTRIBUTIONS:
            there = HTTP.search(packaged(distribution))[1]
            name, line = re.search(r"^\s*((?!include)\w+)\s+[^;{]*;", there, re.M).group(1, 0)
            self.assertIn(f'"{name}" directive is duplicate', refusal(distribution, line) or "")

    def test_an_unknown_directive(self):
        for lines in (("no_such_line on;", ""), ("", "location /a { no_such_line on; }")):
            self.assertIn('unknown directive "no_such_line"', refusal("Debian", *lines) or "")

    def test_trailing_comments_on_existing_directives(self):
        requirement = "Debian's `nginx.conf` already has `server_tokens off;`.\n"
        block = (
            "```nginx\nhttp {\n"
            "    server_tokens off; # This is set in the package.\n"
            "    server_tokens on; # A different setting must stay.\n"
            "}\n```\n"
        )
        [recipe] = recipes(requirement + block)
        self.assertEqual(
            recipe.without("Debian"), "    server_tokens on; # A different setting must stay."
        )

    def test_what_the_readme_says_is_there(self):
        """The line is left out in that distribution only, and only if it is there."""
        there = HTTP.search(packaged("Debian"))[1]
        line = re.search(r"^\s*(\w+ on;)", there, re.M)[1]
        block = f"```nginx\nhttp {{\n    {line}\n    other on;\n}}\n```\n"
        [recipe] = recipes(f"Debian's `nginx.conf`\nalready has `{line}`.\n{block}")
        self.assertEqual(recipe.without("Debian").split(), ["other", "on;"])
        self.assertIn(line, recipe.without("Angie"))
        # The package of nginx.org puts more spaces after the name than a README does.
        spaced = "```nginx\nhttp {\n    sendfile   on;\n    other on;\n}\n```\n"
        [recipe] = recipes(f"nginx.org's `nginx.conf` already has `sendfile on;`.\n{spaced}")
        self.assertEqual(recipe.without("nginx.org").split(), ["other", "on;"])
        [recipe] = recipes(f"Debian's `nginx.conf` already has `other on;`.\n{block}")
        with self.assertRaisesRegex(AssertionError, "Debian does not have"):
            recipe.without("Debian")
        [recipe] = recipes(f"Debian's `nginx.conf` already has `{line}`.\n```nginx\na on;\n```\n")
        with self.assertRaisesRegex(AssertionError, "is not in the block"):
            recipe.without("Debian")


if __name__ == "__main__":
    unittest.main()
