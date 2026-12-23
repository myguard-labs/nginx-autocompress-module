"""The column "nginx with the patch" of the comparison table in README.md, and
gzip_disable degradation, which only a server built with that module has.

NGINX_BIN must be a server of ci/tools/build-comparison.sh; "ci/run.sh comparison"
runs all classes on the patched one, and Degradation on the other too.
"""

import unittest

import test_comparison
from harness import GZIP, fetch
from test_comparison import FAR, KIB, PAGE, SMALL, symbols

setUpModule = test_comparison.setUpModule


class Degradation(test_comparison.Case):
    def test_degradation_turns_gzip_off(self):
        # More than one byte of memory is in use, but no terabyte.
        for limit, encoding in (("1", None), ("1048576m", "gzip")):
            with self.subTest(limit):
                self.start("gzip_disable degradation;", outer=f"degradation sbrk={limit};")
                response = fetch(self.nginx.port, "/page.html", GZIP)
                self.assertEqual(response.headers.get("content-encoding"), encoding)


class Patch(test_comparison.Stock):
    """What is not here is as in stock nginx, and has the same test."""

    # 20 to 33% larger.
    size_range = 1.17, 1.36
    # About 422.
    memory_range = 400, 445

    def test_library(self):
        """zlib-ng, also for gunzip and the gzipped log, and no zlib."""
        self.assertLessEqual({"zng_deflate", "zng_inflate"}, symbols())
        self.assertTrue({"deflate", "inflate"}.isdisjoint(symbols()))

    def test_less_memory_for_a_short_response(self):
        """Not here: as much as for any other."""
        _, memory = self.cost("/small.html", SMALL)
        self.assert_in_range(memory / KIB, self.memory_range)

    def test_window(self):
        """It works, but saves no memory."""
        size, memory = self.cost("/far.html", FAR)
        small_size, small_memory = self.cost("/far.html", FAR, "gzip_window 4k;")
        self.assertGreater(small_size, 3 * size)
        self.assertEqual(small_memory, memory)

    def test_hash(self):
        """No effect at level 1."""
        default = self.cost("/page.html", PAGE)
        self.assertEqual(self.cost("/page.html", PAGE, "gzip_hash 512;"), default)

    def test_no_transform_is_compressed(self):
        """test_header.py has this for stock nginx."""
        self.start("add_header Cache-Control no-transform;")
        self.get("/page.html", PAGE)


if __name__ == "__main__":
    unittest.main()
