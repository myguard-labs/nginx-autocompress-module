"""How nginx's gzip directives reach this module: defaults, inheritance, override."""

import random
import re
import unittest

from harness import (
    GZIP,
    Nginx,
    Response,
    connect,
    fetch,
    gunzip,
    read_all,
    unpacks_in_window,
    wait_for,
    web_root,
)

WORDS = ["alpha", "beta", "gamma", "delta", "<div>", "</div>", "=", "item"]
PAGE = " ".join(random.Random(0).choices(WORDS, k=8000)).encode()
NOISE = random.Random(1).randbytes(300_000)
SIZES = (6, 7, 19, 20, 1023, 1024)
# What nginx allows for gzip_window, and the power of two.
WINDOWS = {"512": 9, "1k": 10, "2k": 11, "4k": 12, "8k": 13, "16k": 14, "32k": 15}
# For each window something that comes back just inside it.
FAR = b"".join(NOISE[: (1 << bits) - 300] * 2 for bits in WINDOWS.values())


class Config(unittest.TestCase):
    def setUp(self):
        pages = {f"page.{suffix}": PAGE for suffix in ("html", "txt", "bin")}
        pages |= {f"{size}.html": PAGE[:size] for size in SIZES}
        self.root = web_root(pages | {"noise.html": NOISE, "far.html": FAR}, self.addCleanup)

    def start(self, server, outer=""):
        refs = "".join(
            f"location /ref{n}/ {{ alias {self.root}/; gzip on; gzip_comp_level {n}; }}\n"
            for n in range(1, 10)
        )
        self.nginx = Nginx(
            refs + server,
            self.root,
            self.addCleanup,
            listen="sndbuf=4k",
            outer=f"output_buffers 1 1m; {outer}",
        )
        self.refs = {n: self.packed(f"/ref{n}/page.html") for n in (2, 3, 5, 9)}
        # The levels must be tellable apart, or the tests below prove nothing.
        self.assertEqual(len(set(self.refs.values())), len(self.refs))

    def packed(self, path, arguments=""):
        """The compressed body, or None if the response is plain."""
        response = fetch(self.nginx.port, path + arguments, GZIP)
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
        # More than the sockets take. The client reads nothing yet, so no buffer is used twice.
        start = len(self.nginx.module_log())
        number, size = buffers
        sock = connect(self.nginx.port, f"{location}/noise.html", GZIP, receive_buffer=4096)
        self.addCleanup(sock.close)
        wait_for(lambda: len(self.nginx.output_buffers(start)) >= number, "every buffer")
        self.assertTrue(gunzip(Response(read_all(sock)).body) == NOISE)
        self.assertEqual(self.nginx.output_buffers(start), [size] * number)

    def test_defaults(self):
        root = self.root
        self.start(f"location /d/ {{ alias {root}/; }} location /on/ {{ alias {root}/; gzip on; }}")
        self.check("/d", None, 0, ())
        self.check("/on", 2, 20, (), (32, 4096))

    def test_levels(self):
        """Level 1, nginx's default, runs as level 2 for all but small bodies; the
        others as they are."""
        self.start("")
        for page, first in (("page", 2), ("1024", 1)):
            with self.subTest(page):
                start = len(self.nginx.module_log())
                for level in range(1, 10):
                    self.packed(f"/ref{level}/{page}.html")
                log = "\n".join(self.nginx.module_log(start))
                self.assertEqual(
                    [int(level) for level in re.findall(r"compressor \w+, level (\d)", log)],
                    [first, *range(2, 10)],
                )

    def check_window(self, location, bits):
        """The body needs a window of 2**bits bytes, no larger and no smaller one."""
        packed = self.packed(f"{location}/far.html")
        self.assertTrue(unpacks_in_window(packed, bits), location)
        if bits > 9:  # the smallest that zlib has
            self.assertFalse(unpacks_in_window(packed, bits - 1), location)
        return len(packed)

    def test_windows(self):
        root = self.root
        self.start(
            f"location /default/ {{ alias {root}/; }}"
            + "".join(
                f"location /{size}/ {{ alias {root}/; gzip_window {size}; }}" for size in WINDOWS
            ),
            outer="gzip on;",
        )
        default = self.check_window("/default", 15)
        sizes = [self.check_window(f"/{size}", bits) for size, bits in WINDOWS.items()]
        self.assertEqual(sizes[-1], default)
        # Each larger window finds what the smaller ones do not.
        self.assertEqual(sizes, sorted(set(sizes), reverse=True))

    def test_window_inheritance_and_override(self):
        root = self.root
        self.start(
            f"""
            location /inherit/ {{ alias {root}/; }}
            location /own/ {{
                alias {root}/;
                gzip_window 32k;
                location /own/nested/ {{ alias {root}/; }}
                location /own/other/ {{ alias {root}/; gzip_window 1k; }}
            }}
            """,
            outer="gzip on; gzip_window 4k;",
        )
        for location, bits in (("inherit", 12), ("own", 15), ("own/nested", 15), ("own/other", 10)):
            with self.subTest(location):
                self.check_window(f"/{location}", bits)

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
