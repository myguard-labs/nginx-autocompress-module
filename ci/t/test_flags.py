"""Request flag and gzip descriptor checks for the builds made by ci/t/test-flags.sh."""

import unittest

from harness import GZIP, Nginx, fetch, gunzip, web_root
from test_legacy import error

LINES = b"".join(b"<p>line %d</p>\n" % n for n in range(4000))
# Not HTML: the SSI filter would then ask for this file in memory by itself.
PAGE = b'<b>begin</b><!--# include virtual="/part.txt" --><b>end</b>'


class Flags(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pages = {"page.html": PAGE, "part.txt": LINES, "plain.html": LINES}
        root = web_root(pages, cls.addClassCleanup)
        cls.server = Nginx(
            "gzip on; gzip_min_length 0; ssi on; sendfile on;", root, cls.addClassCleanup
        )

    def check(self, path, expected):
        response = fetch(self.server.port, path, GZIP)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("content-encoding"), "gzip")
        body = gunzip(response.body)
        self.assertEqual(len(body), len(expected))
        self.assertEqual(body, expected)

    def test_file(self):
        self.check("/plain.html", LINES)

    def test_included_file(self):
        """A subrequest reads the file into memory only if the right flag is set."""
        self.check("/page.html", b"<b>begin</b>" + LINES + b"<b>end</b>")


class IncompatibleGzip(unittest.TestCase):
    def test_incompatible_gzip_descriptor(self):
        # Leave gzip implicit so nginx never calls the setter with the altered selector.
        config = "server {}"
        self.assertIsNone(error(config, modules=()))
        self.assertEqual(
            error(config),
            'autocompress: directive "gzip" is missing in this nginx or works differently',
        )


if __name__ == "__main__":
    unittest.main(defaultTest="Flags")
