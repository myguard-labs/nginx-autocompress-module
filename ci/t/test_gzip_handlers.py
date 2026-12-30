"""Next to a module that puts its own handlers in front of nginx's for gzip directives.

pagespeed does that. ci/fixtures/redirected-gzip stands in for it here.
"""

import os
import signal
import unittest
from pathlib import Path

import harness
from harness import GZIP, Nginx, fetch, gunzip, wait_for, web_root
from test_coexist import LINES, Case, load_order
from test_legacy import error, messages

# Built by ci/tools/build-filter.sh redirected-gzip.
REDIRECTED_SO = str(
    Path(__file__).resolve().parents[2]
    / ".build/redirected-gzip/ngx_http_redirected_gzip_module.so"
)
ORDERS = {
    "autocompress first": (harness.MODULE_SO, REDIRECTED_SO),
    "autocompress last": (REDIRECTED_SO, harness.MODULE_SO),
}
REDIRECTED = ("gzip", "gzip_types", "gzip_http_version", "gzip_vary", "gzip_proxied")


class Redirected(Case):
    """nginx's handlers still store the values, so the directives work as they always do."""

    @classmethod
    def setUpClass(cls):
        files = {"page.html": LINES, "page.txt": LINES, "page.bin": LINES}
        cls.root = web_root(files, cls.addClassCleanup)

    def in_both_orders(self, http, check):
        for name, modules in ORDERS.items():
            with self.subTest(name):
                with load_order(*modules):
                    nginx = Nginx(http, self.root, self.addCleanup)
                check(nginx)

    def compressed_by_this_module(self, nginx, path, headers=GZIP, **options):
        start = len(nginx.module_log())
        response = fetch(nginx.port, path, headers, **options)
        self.once(response, "gzip")
        self.assertEqual(gunzip(response.body), LINES)
        used = [line for line in nginx.module_log(start) if ", level " in line]
        self.assertEqual(len(used), 1, used)

    def test_gzip_directives(self):
        """Fails if a redirected directive is refused, or its value is not read."""

        def check(nginx):
            for name in REDIRECTED:
                self.assertIn(f'redirected "{name}"', nginx.log_text())
            self.compressed_by_this_module(nginx, "/page.html")
            self.compressed_by_this_module(nginx, "/page.txt")
            via = {**GZIP, "Via": "1.0 proxy"}
            self.compressed_by_this_module(nginx, "/page.html", via, version="1.0")
            self.plain(fetch(nginx.port, "/page.bin", GZIP), LINES, varies=False)
            self.plain(fetch(nginx.port, "/off/page.html", GZIP), LINES, varies=False)

        self.in_both_orders(
            f"""
            gzip on; gzip_types text/plain; gzip_http_version 1.0; gzip_vary on;
            gzip_proxied any;
            location /off/ {{ gzip off; gzip_vary off; alias {self.root}/; }}
            """,
            check,
        )

    def test_turned_on_by_the_other_module(self):
        """Fails if both nginx and this module compress, or neither does."""

        def check(nginx):
            self.compressed_by_this_module(nginx, "/page.html")
            self.plain(fetch(nginx.port, "/page.html"), LINES, varies=True)

        self.in_both_orders("redirected_gzip_on;", check)

    def test_taken_back_by_the_other_module(self):
        """Fails if this module keeps to what the other one has taken back."""

        def check(nginx):
            self.plain(fetch(nginx.port, "/page.html", GZIP), LINES, varies=False)
            self.compressed_by_this_module(nginx, "/on/page.html")

        self.in_both_orders(
            f"redirected_gzip_on; location /on/ {{ gzip on; alias {self.root}/; }}", check
        )

    def test_automatic(self):
        """Fails if nginx's gzip filter cannot be turned off, at the start or on a reload,
        which finds the handlers redirected by the configuration before it."""

        def check(nginx):
            self.compressed_by_this_module(nginx, "/page.html")
            previous = set(nginx.workers())
            os.kill(nginx.process.pid, signal.SIGHUP)

            def reloaded():
                self.assertNotIn("[emerg]", nginx.log_text())
                workers = set(nginx.workers())
                return workers and previous.isdisjoint(workers)

            wait_for(reloaded, "a new worker after the reload")
            self.compressed_by_this_module(nginx, "/page.txt")

        self.in_both_orders("autocompress on; gzip on; gzip_types text/plain;", check)


class Different(unittest.TestCase):
    """A directive that is not nginx's is refused, whatever its handler is."""

    def refused(self, name, change):
        expected = f'autocompress: directive "{name}" is missing in this nginx or works differently'
        for order, modules in ORDERS.items():
            with self.subTest(order, name=name, change=change):
                found = error(
                    f"redirected_gzip_entry {name} {change}; server {{}}", modules=modules
                )
                self.assertEqual(found, expected)

    def test_unchanged(self):
        """Without a change nginx starts, so the change is why it does not in the others."""
        for order, modules in ORDERS.items():
            with self.subTest(order):
                self.assertIsNone(error("gzip on; gzip_types text/css; server {}", modules=modules))

    def test_the_changes_leave_nginx_working(self):
        """Without this module nginx starts, so this module is what refuses them."""
        for name in ("gzip", "gzip_types"):
            found = messages(
                f"redirected_gzip_entry {name} arguments; server {{}}", modules=(REDIRECTED_SO,)
            )
            self.assertNotIn("emerg", [level for level, _ in found])

    def test_missing(self):
        """Fails if a directive is not looked up by its name."""
        for name in ("gzip", "gzip_types"):
            self.refused(name, "missing")

    def test_other_level(self):
        """Fails if a value is read from the configuration of another level."""
        for name in ("gzip", "gzip_types"):
            self.refused(name, "level")

    def test_other_arguments(self):
        """Fails if a directive with other arguments counts as one with the same value."""
        for name in ("gzip", "gzip_types"):
            self.refused(name, "arguments")

    def test_other_post(self):
        """Fails if a directive is accepted that gives its handler something else to go by."""
        for name in ("gzip", "gzip_types"):
            self.refused(name, "post")

    def test_handler_of_another_type(self):
        """Fails if a foreign handler is accepted for a type of value that is not checked."""
        self.refused("gzip_comp_level", "handler")

    def test_no_handler(self):
        """Fails if a directive that cannot store a value counts as one that does."""
        for name in ("gzip", "gzip_types"):
            self.refused(name, "no-handler")

    def test_offset_of_another_directive(self):
        """Fails if two directives can have their value in the same place."""
        for name in ("gzip", "gzip_types"):
            self.refused(name, "shared-offset")

    def test_no_memory_to_compare_with(self):
        """Fails if this module reads a new configuration that nginx could not make. That goes
        for the whole gzip module, so the message has the directive that is read first."""
        self.refused("gzip", "no-memory")

    def test_offset_of_another_value(self):
        """Fails if the place of a flag can be one that does not hold a flag at first."""
        self.refused("gzip", "other-offset")


if __name__ == "__main__":
    unittest.main()
