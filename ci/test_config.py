"""Directive defaults, inheritance and override, seen in the responses."""

import random
import tempfile
import unittest
from pathlib import Path

import harness
from harness import Nginx, fetch, gunzip

PAGE = " ".join(
    random.Random(0).choices("alpha beta gamma delta <div> </div> = item".split(), k=8000)
).encode()
SIZES = (6, 7, 19, 20, 1023, 1024)


class Config(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="zlibng-root-"))
        self.addCleanup(harness.shutil.rmtree, self.root)
        for suffix in ("html", "txt", "bin"):
            (self.root / f"page.{suffix}").write_bytes(PAGE)
        for size in SIZES:
            (self.root / f"{size}.html").write_bytes(PAGE[:size])
            (self.root / f"{size}.txt").write_bytes(PAGE[:size])

    def start(self, server, outer=""):
        refs = "".join(
            f"location /ref{n}/ {{ alias {self.root}/; zlibng on; zlibng_comp_level {n}; }}\n"
            for n in (1, 2, 3, 5, 9)
        )
        self.nginx = Nginx(refs + server, self.root, outer=outer)
        self.addCleanup(self.nginx.stop)
        self.refs = {
            n: self.packed(f"/ref{n}/page.html") for n in (1, 2, 3, 5, 9)
        }
        # The levels must be tellable apart, or the tests below prove nothing.
        self.assertEqual(len(set(self.refs.values())), len(self.refs))

    def packed(self, path):
        """The compressed body, or None if the response is plain."""
        response = fetch(self.nginx.port, path, {"Accept-Encoding": "gzip"})
        self.assertEqual(response.status, 200)
        if "content-encoding" not in response.headers:
            return None
        name = path.rsplit("/", 1)[1]
        self.assertTrue(gunzip(response.body) == (self.root / name).read_bytes())
        return response.body

    def check(self, location, level, shortest, types):
        if level is None:
            self.assertIsNone(self.packed(f"{location}/page.html"))
            return
        self.assertTrue(self.packed(f"{location}/page.html") == self.refs[level])
        self.assertIsNone(self.packed(f"{location}/{shortest - 1}.html"))
        self.assertIsNotNone(self.packed(f"{location}/{shortest}.html"))
        for suffix in ("txt", "bin"):
            packed = self.packed(f"{location}/page.{suffix}")
            self.assertEqual(packed is not None, suffix in types, suffix)

    def test_defaults(self):
        root = self.root
        self.start(f"location /d/ {{ alias {root}/; }} location /on/ {{ alias {root}/; zlibng on; }}")
        self.check("/d", None, 0, ())
        self.check("/on", 2, 20, ())

    def test_inheritance_and_override(self):
        root = self.root
        self.start(
            f"""
            location /inherit/ {{ alias {root}/; }}
            location /override/ {{
                alias {root}/;
                zlibng off;
                location /override/nested/ {{ alias {root}/; }}
                location /override/on/ {{ alias {root}/; zlibng on; }}
            }}
            location /own/ {{
                alias {root}/;
                zlibng_comp_level 9;
                zlibng_min_length 7;
                zlibng_types application/octet-stream;
                location /own/nested/ {{ alias {root}/; }}
            }}
            location /any/ {{ alias {root}/; zlibng_types *; }}
            """,
            outer="zlibng on; zlibng_comp_level 5; zlibng_min_length 1k; zlibng_types text/plain;",
        )
        self.check("/inherit", 5, 1024, ("txt",))
        self.check("/override", None, 0, ())
        self.check("/override/nested", None, 0, ())
        self.check("/override/on", 5, 1024, ("txt",))
        self.check("/own", 9, 7, ("bin",))
        self.check("/own/nested", 9, 7, ("bin",))
        self.check("/any", 5, 1024, ("txt", "bin"))

    def test_server_overrides_http(self):
        self.start(
            f"zlibng_comp_level 3; location /s/ {{ alias {self.root}/; }}",
            outer="zlibng on; zlibng_comp_level 5;",
        )
        self.check("/s", 3, 20, ())


if __name__ == "__main__":
    unittest.main()
