"""Angie's ACME client: the answer to a challenge must reach the ACME server as it is."""

import base64
import hashlib
import json
import os
import subprocess
import threading
import time
import unittest

from codings import unpack
from harness import GZIP, NGINX_BIN, Nginx, Upstream, fetch, free_port, web_root

# Angie is built with it, see ci/tools/build-nginx.sh. nginx does not have it.
ACME = (
    b"--with-http_acme_module"
    in subprocess.run([NGINX_BIN, "-V"], capture_output=True, check=True).stderr
)
TOKEN = "token-of-the-test"


def base64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class AcmeServer(Upstream):
    """Just enough of RFC 8555 to make Angie wait for a challenge; it checks nothing."""

    def __init__(self, add_cleanup):
        super().__init__({"acme": self.answer}, add_cleanup)
        self.RequestHandlerClass.do_POST = self.RequestHandlerClass.do_GET
        self.url = f"http://127.0.0.1:{self.port}/acme"
        self.key_authorization = None
        self.ready = threading.Event()
        self.give_up = False

    def answer(self, request):
        body = request.rfile.read(int(request.headers.get("Content-Length", 0)))
        step, url = request.argument, self.url
        challenge = {"type": "http-01", "status": "pending", "url": f"{url}/try", "token": TOKEN}
        status, reply = {
            "directory": (
                200,
                {name: f"{url}/{name}" for name in ("newNonce", "newAccount", "newOrder")},
            ),
            "newNonce": (204, None),
            "newAccount": (200, {"status": "valid"}),
            "newOrder": (201, {"status": "pending", "authorizations": [f"{url}/authorization"]}),
            "authorization": (
                200,
                {
                    "status": "pending",
                    "identifier": {"type": "dns", "value": "test.invalid"},
                    "challenges": [challenge],
                },
            ),
            "try": (200, {**challenge, "status": "invalid"} if self.give_up else challenge),
        }[step]
        if step == "newAccount":
            # The only request with the public key. Its hash is in the key authorization.
            protected = json.loads(body)["protected"]
            key = json.loads(base64.urlsafe_b64decode(protected + "=="))["jwk"]
            canonical = json.dumps(key, sort_keys=True, separators=(",", ":")).encode()
            self.key_authorization = f"{TOKEN}.{base64url(hashlib.sha256(canonical).digest())}"
        data = b"" if reply is None else json.dumps(reply).encode()
        headers = {"Content-Type": "application/json", "Replay-Nonce": "nonce"}
        if reply is not None:
            headers["Content-Length"] = str(len(data))
        request.start(status, {**headers, "Location": f"{url}/{step}"})
        request.wfile.write(data)
        if step == "try":
            self.ready.set()


class Acme(unittest.TestCase):
    def test_acme_is_there_on_angie(self):
        """Without this, test_challenge could be skipped everywhere."""
        if os.environ.get("NGINX") == "angie":
            self.assertTrue(ACME)

    @unittest.skipUnless(ACME, "the server is built without the ACME module")
    def test_challenge(self):
        """Fails if merge() in src/lib.rs takes over the settings of the http block for
        the block that answers: they are not merged there, and "not set" counts as on."""
        for settings, ordinary_coding in (
            ("gzip_types *;", None),
            ("gzip on; gzip_types *; gzip_buffers 32 4k;", "gzip"),
            ("autocompress on; gzip_types *; gzip_min_length 0;", "gzip"),
        ):
            with self.subTest(settings):
                server = AcmeServer(self.addCleanup)
                port = free_port()
                root = web_root({}, self.addCleanup)
                angie = Nginx(
                    "server_name test.invalid; acme test;",
                    root,
                    self.addCleanup,
                    outer=f"""
                    {settings}
                    acme_client_path {root}/acme;
                    acme_http_port 127.0.0.1:{port};
                    acme_client test {server.url}/directory;
                    """,
                )
                self.assertTrue(server.ready.wait(30), "Angie did not get to the challenge")
                # The same short payload can be compressed outside the challenge handler.
                authorization = server.key_authorization.encode()
                (root / "ordinary.txt").write_bytes(authorization)
                ordinary = fetch(angie.port, "/ordinary.txt", GZIP)
                self.assertEqual(ordinary.status, 200)
                self.assertEqual(ordinary.headers.get("content-encoding"), ordinary_coding)
                self.assertEqual(unpack(ordinary.body, ordinary_coding), authorization)
                response = fetch(port, f"/.well-known/acme-challenge/{TOKEN}", GZIP)
                self.assertEqual(response.status, 200)
                self.assertNotIn("content-encoding", response.headers)
                self.assertEqual(response.body.decode(), server.key_authorization)
                # Angie frees what it holds for the order when it gives up. A worker that
                # stops before that leaves it behind, and Valgrind reports it as lost.
                server.give_up = True
                deadline = time.monotonic() + 30
                while "will retry to obtain certificate" not in angie.log_text():
                    self.assertLess(time.monotonic(), deadline, "Angie did not give up")
                    time.sleep(0.02)


if __name__ == "__main__":
    unittest.main()
