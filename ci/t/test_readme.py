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

import json
import os
import re
import resource
import shlex
import shutil
import signal
import subprocess
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

import test_coexist
import test_legacy
from harness import (
    GZIP,
    MAX_RESPONSE,
    MODULE_SO,
    NGINX_BIN,
    Nginx,
    Upstream,
    free_port,
    gunzip,
    wait_for,
    web_root,
)
from test_cdn_check import brotli

ROOT = Path(__file__).resolve().parents[2]
README = Path(os.environ.get("README", ROOT / "README.md"))
DOCS_README = Path(os.environ.get("DOCS_README", ROOT / "docs/README.md"))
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


# The probe runs only in a dedicated nginx -t child. Retaining a loader reference
# keeps the exact library alive until our atexit callback, after preconfiguration.
PROBE_SOURCE = r"""
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>

static void *module_handle;
static int valid_name(const unsigned char *name, size_t length) {
    if (!name || !length || length > 128) return 0;
    for (size_t i = 0; i < length; i++) {
        unsigned char c = name[i];
        if (!((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_')) return 0;
    }
    return 1;
}
static void report(void) {
    const char *path = getenv("AUTOCOMPRESS_PROBE_OUTPUT");
    FILE *out = path ? fopen(path, "w") : NULL;
    if (!out || !module_handle) return;
    ngx_module_t **modules = dlsym(module_handle, "ngx_modules");
    const char **names = dlsym(module_handle, "ngx_module_names");
    if (!modules || !names) { fprintf(out, "ERROR symbols\n"); fclose(out); return; }
    size_t i;
    for (i = 0; i < 128 && modules[i]; i++) {
        if (!names[i] || !valid_name((const unsigned char *) names[i], strnlen(names[i], 129))) {
            fprintf(out, "ERROR module name\n"); fclose(out); return;
        }
        fprintf(out, "M %s\n", names[i]);
        ngx_command_t *commands = modules[i]->commands;
        if (!commands) continue;
        size_t j;
        for (j = 0; j < 512; j++) {
            ngx_str_t name = commands[j].name;
            if (!name.len) {
                if (name.data) { fprintf(out, "ERROR sentinel\n"); fclose(out); return; }
                break;
            }
            if (!valid_name(name.data, name.len)) {
                fprintf(out, "ERROR directive bytes\n"); fclose(out); return;
            }
            fprintf(out, "D %.*s\n", (int) name.len, name.data);
        }
        if (j == 512) { fprintf(out, "ERROR sentinel missing\n"); fclose(out); return; }
    }
    if (i == 128 || names[i]) { fprintf(out, "ERROR module sentinel\n"); fclose(out); return; }
    if (fflush(out) != 0 || ferror(out) || fputs("END\n", out) == EOF || fflush(out) != 0) {
        fclose(out); remove(path); return;
    }
    if (fclose(out) != 0) remove(path);
}

void *dlopen(const char *path, int flags) {
    void *(*next)(const char *, int) = dlsym(RTLD_NEXT, "dlopen");
    if (!next) return NULL;
    void *handle = next(path, flags);
    const char *expected = getenv("AUTOCOMPRESS_PROBE_MODULE");
    if (handle && path && expected && strcmp(path, expected) == 0) {
        if (module_handle) return handle;
        module_handle = next(path, RTLD_NOLOAD | RTLD_LAZY);
        if (module_handle && atexit(report) != 0) {
            dlclose(module_handle);
            module_handle = NULL;
        }
    }
    return handle;
}
"""


# A loadable module with the same server ABI and a different identity.
OTHER_MODULE_SOURCE = """
#include <ngx_config.h>
#include <ngx_core.h>
#include <ngx_http.h>

static ngx_http_module_t other_context = {0};
static ngx_module_t other = {
    NGX_MODULE_V1,
    &other_context, NULL, NGX_HTTP_MODULE,
    NULL, NULL, NULL, NULL, NULL, NULL, NULL,
    NGX_MODULE_V1_PADDING
};

ngx_module_t *ngx_modules[] = { &other, NULL };
char *ngx_module_names[] = { "ngx_http_unrelated_test_module", NULL };
char *ngx_module_order[] = { NULL };
"""


# Each case consists of the same statements sent to nginx -t.
DIRECTIVE_CASES = [
    *((((name, good[0]),)) for name, (_, good, _) in test_legacy.DIRECTIVES.items() if good),
    (("zstd_dict_file", "a.dict"), ("zstd_dict_file_unsafe", "on")),
    *(
        (((name, value),))
        for name, value in (
            ("autocompress_breach_guard", "on"),
            ("autocompress", "on"),
            ("autocompress_codings", "gzip"),
            ("autocompress_prefer", "balanced"),
            ("autocompress_memory", "1m"),
            ("autocompress_decompress", "on"),
            ("autocompress_cpu_budget", "10%"),
            ("autocompress_upstream_hint", "on"),
            ("autocompress_bypass", "$arg_a"),
            ("brotli_static", "on"),
            ("zstd_static", "on"),
            ("zstd_static_dict_bypass", "on"),
        )
    ),
]


class DirectiveCoverage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.TemporaryDirectory(prefix="autocompress-directives-")
        cls.addClassCleanup(cls.work.cleanup)
        work = Path.cwd().joinpath(cls.work.name)
        cls.probe = work / "probe.so"
        cls.other_module = work / "other.so"
        objs = Path.cwd().joinpath(os.environ["NGINX_BUILD_DIR"])
        makefile = (objs / "Makefile").read_text(encoding="utf-8")
        match = re.search(r"^ALL_INCS = ((?:.*\\\n)*.*)", makefile, re.MULTILINE)
        if not match:
            raise AssertionError("nginx build does not expose ALL_INCS")
        includes = shlex.split(match[1].replace("\\\n", " "), comments=True)
        compiler = shlex.split(os.environ.get("CC", "cc"))
        for library, text, libs in (
            (cls.probe, PROBE_SOURCE, ["-ldl"]),
            (cls.other_module, OTHER_MODULE_SOURCE, []),
        ):
            source = library.with_suffix(".c")
            source.write_text(text, encoding="utf-8")
            subprocess.run(
                [
                    *compiler,
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-shared",
                    "-fPIC",
                    *includes,
                    "-o",
                    library,
                    source,
                    *libs,
                ],
                cwd=objs.parent,
                check=True,
            )

    def inventory(self, module, preload=None):
        work = Path.cwd().joinpath(self.work.name)
        module = str(Path.cwd().joinpath(module).resolve())
        output = work / "inventory"
        output.unlink(missing_ok=True)
        config = work / "nginx.conf"
        self.assertNotRegex(module, r"[\r\n]", "newline in module path")
        module_arg = module.replace("\\", "\\\\").replace('"', '\\"')
        pid_arg = str(work / "nginx.pid").replace("\\", "\\\\").replace('"', '\\"')
        self.assertNotRegex(pid_arg, r"[\r\n]", "newline in pid path")
        config.write_text(
            f'load_module "{module_arg}"; pid "{pid_arg}"; events {{}} http {{}}\n',
            encoding="utf-8",
        )
        env = {
            name: value for name, value in os.environ.items() if name not in ("NGINX", "LD_PRELOAD")
        }
        env.update(
            LD_PRELOAD="./probe.so" if preload is None else str(preload),
            AUTOCOMPRESS_PROBE_MODULE=module,
            AUTOCOMPRESS_PROBE_OUTPUT=str(output),
        )
        result = subprocess.run(
            [NGINX_BIN, "-t", "-p", str(work), "-c", str(config), "-e", "stderr"],
            env=env,
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(output.is_file(), f"module inventory probe did not report: {result.stderr}")
        return self.parse_inventory(output.read_text(encoding="utf-8").splitlines())

    def parse_inventory(self, lines):
        self.assertTrue(lines and lines[-1] == "END", f"incomplete probe: {lines!r}")
        modules, names = set(), set()
        for line in lines[:-1]:
            kind, separator, name = line.partition(" ")
            self.assertTrue(
                separator and re.fullmatch(r"[a-z0-9_]+", name), f"invalid probe record: {line!r}"
            )
            if kind == "M":
                self.assertTrue(
                    name.startswith("ngx_http_autocompress_"), f"unexpected module: {name}"
                )
                self.assertNotIn(name, modules, f"duplicate module: {name}")
                modules.add(name)
            elif kind == "D":
                self.assertTrue(modules, line)
                self.assertNotIn(name, names, f"duplicate directive: {name}")
                names.add(name)
            else:
                self.fail(f"bad probe record: {line!r}")
        self.assertTrue(
            {
                "ngx_http_autocompress_filter_module",
                "ngx_http_autocompress_legacy_module",
                "ngx_http_autocompress_static_module",
            }
            <= modules,
            modules,
        )
        self.assertTrue(names, "empty command inventory")
        self.assertNotIn("autocompress_test", names, "test directive in production module")
        return names

    def assert_coverage(self, inventory, cases):
        self.assertEqual(inventory, {name for case in cases for name, _ in case})

    def test_registered_directives_have_executable_cases(self):
        inventory = self.inventory(MODULE_SO)
        self.assert_coverage(inventory, DIRECTIVE_CASES)
        for case in DIRECTIVE_CASES:
            with self.subTest(case=case):
                self.assertIsNone(
                    test_legacy.error(" ".join(f"{name} {args};" for name, args in case))
                )
        for target in ("autocompress_prefer", "zstd_dict_file_unsafe"):
            cases = [
                tuple(statement for statement in case if statement[0] != target)
                for case in DIRECTIVE_CASES
            ]
            with self.subTest(missing=target), self.assertRaisesRegex(AssertionError, target):
                self.assert_coverage(inventory, cases)

    def test_incomplete_or_malformed_probe_is_rejected(self):
        with self.assertRaisesRegex(AssertionError, "probe did not report"):
            self.inventory(MODULE_SO, preload="/dev/null")
        for lines, expected in (
            ([], "incomplete probe"),
            (["M ngx_http_autocompress_filter_module", "D x"], "incomplete probe"),
            (
                ["M ngx_http_unexpected_module", "END"],
                "unexpected module: ngx_http_unexpected_module",
            ),
            (["ERROR symbols", "END"], "bad probe record"),
            (
                ["M ngx_http_autocompress_filter_module", "D bad-name", "END"],
                "invalid probe record",
            ),
            (
                ["M ngx_http_autocompress_filter_module", "D x", "D x", "END"],
                "duplicate directive: x",
            ),
            (
                [
                    "M ngx_http_autocompress_filter_module",
                    "M ngx_http_autocompress_filter_module",
                    "END",
                ],
                "duplicate module: ngx_http_autocompress_filter_module",
            ),
        ):
            with self.subTest(lines=lines), self.assertRaisesRegex(AssertionError, expected):
                self.parse_inventory(lines)

    def test_wrong_and_test_only_modules_are_rejected(self):
        with self.assertRaisesRegex(
            AssertionError, "unexpected module: ngx_http_zstd_filter_module"
        ):
            self.inventory(test_coexist.ZSTD_SO)
        with self.assertRaisesRegex(
            AssertionError, "unexpected module: ngx_http_unrelated_test_module$"
        ):
            self.inventory(self.other_module)
        production = Path.cwd().joinpath(MODULE_SO)
        testing = production.parent / "testing" / production.name
        with self.assertRaisesRegex(AssertionError, "test directive in production module"):
            self.inventory(testing)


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
            unpacks = "autocompress_decompress on;" in site
            reply = self.reply_in_brotli if unpacks else self.reply_without_accept_encoding
            upstream = Upstream({"": reply}, self.addCleanup)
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

    @staticmethod
    def reply_in_brotli(request):
        """To everyone, also to a client that takes gzip only."""
        request.reply(brotli(PAGE), {"Content-Encoding": "br"})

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


class AccessLog(unittest.TestCase):
    def test_json_recipe(self):
        [snippet] = [
            block
            for block in FENCE.findall(DOCS_README.read_text(encoding="utf-8"))
            if block.startswith("# Autocompress JSON access log format\n")
        ]
        nginx = Nginx(
            "autocompress on; autocompress_codings gzip; autocompress_bypass $arg_skip; "
            "access_log access.json autocompress_json;",
            web_root({"page.html": PAGE}, self.addCleanup),
            self.addCleanup,
            outer=snippet,
        )
        checked = subprocess.run(
            [
                NGINX_BIN,
                "-t",
                "-p",
                str(nginx.work),
                "-c",
                str(nginx.work / "nginx.conf"),
                "-e",
                "stderr",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        log = nginx.work / "access.json"

        def request(method, path):
            connection = HTTPConnection("127.0.0.1", nginx.port, timeout=30)
            try:
                connection.request(method, path, headers=GZIP)
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                encoding, body = response.getheader("Content-Encoding"), response.read()
            finally:
                connection.close()
            return encoding, body

        encoding, body = request("GET", "/page.html")
        self.assertEqual(encoding, "gzip")
        self.assertEqual(gunzip(body), PAGE)
        compressed_size = len(body)
        encoding, body = request("GET", "/page.html?skip=1")
        self.assertIsNone(encoding)
        self.assertEqual(body, PAGE)
        encoding, body = request("HEAD", "/page.html")
        self.assertEqual(encoding, "gzip")
        self.assertEqual(body, b"")
        wait_for(
            lambda: log.exists() and len(log.read_text(encoding="utf-8").splitlines()) >= 3,
            "access log",
        )
        compressed, bypass, head = [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(compressed["coding"], "gzip")
        self.assertTrue(compressed["level"].isdigit())
        self.assertTrue(compressed["step"].isdigit())
        self.assertEqual(compressed["bytes_in"], str(len(PAGE)))
        self.assertEqual(compressed["bytes_out"], str(compressed_size))
        self.assertEqual(compressed["reason"], "")
        self.assertEqual(bypass["reason"], "bypass")
        for field in ("coding", "level", "step"):
            self.assertEqual(bypass[field], "")
        for entry in (bypass, head):
            self.assertEqual(entry["bytes_in"], "")
            self.assertEqual(entry["bytes_out"], "")
        self.assertEqual(head["coding"], "")
        self.assertEqual(head["level"], "")
        self.assertEqual(head["step"], "")


class Canary(test_coexist.Case):
    """Apply the README's actual vhost excerpt to a running master and roll it back."""

    DECODERS = test_coexist.CompressionOwnership.DECODERS
    FILTERS = test_coexist.CompressionOwnership.FILTERS
    SUPPRESSION_NOTICE = test_coexist.CompressionOwnership.SUPPRESSION_NOTICE
    compressed_by = test_coexist.CompressionOwnership.compressed_by
    assert_suppression_notices = test_coexist.CompressionOwnership.assert_suppression_notices

    def test_rollout_and_rollback(self):
        [snippet] = [
            block
            for block in FENCE.findall(README.read_text())
            if block.startswith("# Canary vhost\n")
        ]
        root = web_root({"page.html": test_coexist.LINES}, self.addCleanup)
        sibling_port = free_port()
        outer = (
            f"{test_coexist.CompressionOwnership.ENABLE} "
            f"server {{ listen 127.0.0.1:{sibling_port}; }}"
        )
        modules = (test_coexist.ZSTD_SO, test_coexist.BROTLI_SO, MODULE_SO)
        with test_coexist.load_order(*modules):
            nginx = test_coexist.TwoWorkerNginx(
                f"# canary settings\nlocation /excluded/ {{ autocompress off; alias {root}/; }}",
                root,
                self.addCleanup,
                outer=outer,
            )
        sibling = SimpleNamespace(port=sibling_port, module_log=nginx.module_log)
        config = nginx.work / "nginx.conf"
        original = config.read_text()
        weighted = "br;q=0.1, gzip;q=1"

        def responses(canary_encoding, adaptive):
            self.compressed_by(
                nginx, "/page.html", weighted, canary_encoding, autocompress=adaptive
            )
            self.compressed_by(sibling, "/page.html", weighted, "br", autocompress=False)
            self.compressed_by(nginx, "/excluded/page.html", weighted, "br", autocompress=False)

        def apply(text):
            previous = set(nginx.workers())
            config.write_text(text)
            check = subprocess.run(
                [NGINX_BIN, "-t", "-p", str(nginx.work), "-c", str(config), "-e", "stderr"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(check.returncode, 0, check.stderr)
            os.kill(nginx.process.pid, signal.SIGHUP)
            wait_for(
                lambda: len(nginx.workers()) == 2 and previous.isdisjoint(nginx.workers()),
                "new workers after canary reload",
            )

        wait_for(lambda: len(nginx.workers()) == 2, "two startup workers")
        responses("br", False)
        start = len(nginx.log_text())
        apply(original.replace("# canary settings", snippet))
        self.assert_suppression_notices(nginx, self.FILTERS, start=start)
        responses("gzip", True)
        start = len(nginx.log_text())
        apply(original)
        self.assert_suppression_notices(nginx, (), start=start)
        responses("br", False)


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
