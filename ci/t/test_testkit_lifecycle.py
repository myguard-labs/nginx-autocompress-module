"""Exercise reload with the standalone nginx-module-testkit reference probe.

Build t/module from testkit commit c5c40506e100b4487bfa467874562ff61cb9882e
against the same nginx build as AutoCompress, then run manually:

    NGINX_BIN=/path/to/nginx MODULE_SO=/path/to/autocompress.so \
      TESTKIT_MODULE_SO=/path/to/ngx_http_test_ref_module.so \
      python3 -B ci/t/test_testkit_lifecycle.py

The probe reports generic nginx telemetry, not AutoCompress allocation coverage.
"""

import json
import os
import signal
import unittest

import harness
from harness import GZIP, Nginx, fetch, gunzip, wait_for, web_root
from test_coexist import load_order

BODY = b"AutoCompress lifecycle test body\n" * 1024


class TestkitLifecycle(unittest.TestCase):
    def test_reload(self):
        root = web_root({"page.html": BODY}, self.addCleanup)
        config = """
            gzip off;
            autocompress on;
            add_header X-Worker-Pid $pid always;
            location = /__probe { test_ref_probe; }
        """
        with load_order(harness.MODULE_SO, os.environ["TESTKIT_MODULE_SO"]):
            server = Nginx(config, root, self.addCleanup)

        def probe():
            response = fetch(server.port, "/__probe")
            self.assertEqual(response.status, 200)
            data = json.loads(response.body)
            self.assertEqual(int(response.headers["x-worker-pid"]), data["pid"])
            return data

        def check(data):
            self.assertIn(data["flavor"], ("nginx", "angie"))
            self.assertRegex(data["flavor_version"], r"^\d+\.\d+\.\d+")
            self.assertEqual(data["ppid"], server.process.pid)
            self.assertGreater(data["pid"], 0)
            self.assertGreater(data["config_generation"], 0)
            connections = data["connections"]
            self.assertGreater(connections["total"], 0)
            self.assertGreaterEqual(connections["free"], 0)
            self.assertLessEqual(connections["free"], connections["total"])
            self.assertGreaterEqual(data["fds"], 0)
            pool = data["pool"]
            self.assertGreater(pool["cycle_used"], 0)
            self.assertGreater(pool["cycle_blocks"], 0)
            self.assertGreaterEqual(pool["cycle_large"], 0)
            self.assertGreaterEqual(pool["cycle_cleanup"], 0)

        def compressed(worker):
            response = fetch(server.port, "/page.html", GZIP)
            self.assertEqual(response.status, 200)
            self.assertEqual(
                response.headers.get("content-encoding"), "gzip", msg="AutoCompress gzip response"
            )
            self.assertEqual(int(response.headers["x-worker-pid"]), worker)
            self.assertEqual(gunzip(response.body), BODY)

        before = probe()
        check(before)
        compressed(before["pid"])
        old_workers = set(server.workers())
        self.assertIn(before["pid"], old_workers)
        os.kill(server.process.pid, signal.SIGHUP)

        after = before

        def reloaded():
            nonlocal after
            workers = set(server.workers())
            if not workers or old_workers & workers:
                return False
            after = probe()
            return after["pid"] != before["pid"]

        wait_for(reloaded, "new worker after SIGHUP", seconds=10)
        check(after)
        self.assertGreater(after["config_generation"], before["config_generation"])
        compressed(after["pid"])


if __name__ == "__main__":
    unittest.main()
