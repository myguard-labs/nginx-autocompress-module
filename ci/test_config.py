"""How nginx's gzip directives reach this module: defaults, inheritance, override."""

import random
import re
import tempfile
import unittest
from pathlib import Path

import harness
from harness import Nginx, fetch, gunzip

WORDS = ["alpha", "beta", "gamma", "delta", "<div>", "</div>", "=", "item"]
PAGE = " ".join(random.Random(0).choices(WORDS, k=8000)).encode()
NOISE = random.Random(1).randbytes(300_000)
SIZES = (6, 7, 19, 20, 1023, 1024)


class Config(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="zlibng-root-"))
        self.addCleanup(harness.shutil.rmtree, self.root)
        for suffix in ("html", "txt", "bin"):
            (self.root / f"page.{suffix}").write_bytes(PAGE)
        (self.root / "noise.html").write_bytes(NOISE)
        for size in SIZES:
            (self.root / f"{size}.html").write_bytes(PAGE[:size])
            (self.root / f"{size}.txt").write_bytes(PAGE[:size])

    def start(self, server, outer=""):
        refs = "".join(
            f"location /ref{n}/ {{ alias {self.root}/; gzip on; gzip_comp_level {n}; }}\n"
            for n in range(1, 10)
        )
        self.nginx = Nginx(refs + server, self.root, outer=f"output_buffers 1 1m; {outer}")
        self.addCleanup(self.nginx.stop)
        self.refs = {n: self.packed(f"/ref{n}/page.html") for n in (2, 3, 5, 9)}
        # The levels must be tellable apart, or the tests below prove nothing.
        self.assertEqual(len(set(self.refs.values())), len(self.refs))

    def packed(self, path, arguments=""):
        """The compressed body, or None if the response is plain."""
        response = fetch(self.nginx.port, path + arguments, {"Accept-Encoding": "gzip"})
        self.assertEqual(response.status, 200)
        if "content-encoding" not in response.headers:
            return None
        name = path.rsplit("/", 1)[1]
        self.assertTrue(gunzip(response.body) == (self.root / name).read_bytes())
        return response.body

    def check(self, location, level, shortest, types, buffers=()):
        if level is None:
            self.assertIsNone(self.packed(f"{location}/page.html"))
            return
        self.assertTrue(self.packed(f"{location}/page.html") == self.refs[level])
        self.assertIsNone(self.packed(f"{location}/{shortest - 1}.html"))
        self.assertIsNotNone(self.packed(f"{location}/{shortest}.html"))
        for suffix in ("txt", "bin"):
            packed = self.packed(f"{location}/page.{suffix}")
            self.assertEqual(packed is not None, suffix in types, suffix)
        # The whole file is in memory, so every buffer is filled before one is sent.
        start = len(self.nginx.module_log())
        self.packed(f"{location}/noise.html")
        number, size = buffers
        self.assertEqual(self.nginx.output_buffers(start), [size] * number)

    def test_defaults(self):
        root = self.root
        self.start(f"location /d/ {{ alias {root}/; }} location /on/ {{ alias {root}/; gzip on; }}")
        self.check("/d", None, 0, ())
        self.check("/on", 2, 20, (), (32, 4096))

    def test_levels(self):
        """Level 1, nginx's default, runs as level 2; the others as they are."""
        self.start("")
        start = len(self.nginx.module_log())
        for level in range(1, 10):
            self.packed(f"/ref{level}/page.html")
        log = "\n".join(self.nginx.module_log(start))
        self.assertEqual(
            [int(level) for level in re.findall(r"compressor \w+, level (\d)", log)],
            [2, 2, 3, 4, 5, 6, 7, 8, 9],
        )

    def test_small_buffers_are_1k(self):
        self.start(f"gzip on; gzip_buffers 3 512; location /s/ {{ alias {self.root}/; }}")
        self.check("/s", 2, 20, (), (3, 1024))

    def test_inheritance_and_override(self):
        root = self.root
        self.start(
            f"""
            location /inherit/ {{ alias {root}/; }}
            location /override/ {{
                alias {root}/;
                gzip off;
                location /override/nested/ {{ alias {root}/; }}
                location /override/on/ {{ alias {root}/; gzip on; }}
                location /override/if/ {{ alias {root}/; if ($arg_gzip) {{ gzip on; }} }}
            }}
            location /own/ {{
                alias {root}/;
                gzip_comp_level 9;
                gzip_min_length 7;
                gzip_buffers 5 4k;
                gzip_types application/octet-stream;
                location /own/nested/ {{ alias {root}/; }}
            }}
            location /any/ {{
                alias {root}/;
                gzip_types *;
                location /any/nested/ {{ alias {root}/; }}
            }}
            """,
            outer="""
            gzip on;
            gzip_comp_level 5;
            gzip_min_length 1k;
            gzip_buffers 3 2k;
            gzip_types text/plain;
            """,
        )
        self.check("/inherit", 5, 1024, ("txt",), (3, 2048))
        self.check("/override", None, 0, ())
        self.check("/override/nested", None, 0, ())
        self.check("/override/on", 5, 1024, ("txt",), (3, 2048))
        self.check("/override/if", None, 0, ())
        self.assertTrue(self.packed("/override/if/page.html", "?gzip=1") == self.refs[5])
        self.check("/own", 9, 7, ("bin",), (5, 4096))
        self.check("/own/nested", 9, 7, ("bin",), (5, 4096))
        self.check("/any", 5, 1024, ("txt", "bin"), (3, 2048))
        self.check("/any/nested", 5, 1024, ("txt", "bin"), (3, 2048))

    def test_every_type_from_the_http_block(self):
        self.start(f"location /s/ {{ alias {self.root}/; }}", outer="gzip on; gzip_types *;")
        self.check("/s", 2, 20, ("txt", "bin"), (32, 4096))

    def test_server_overrides_http(self):
        self.start(
            f"gzip_comp_level 3; gzip_buffers 4 8k; location /s/ {{ alias {self.root}/; }}",
            outer="gzip on; gzip_comp_level 5; gzip_buffers 3 2k;",
        )
        self.check("/s", 3, 20, (), (4, 8192))


if __name__ == "__main__":
    unittest.main()
