"""The comparison of variant_reuse.py's servers: what it counts, and what it finds wrong."""

import copy
import gzip
import os
import random
import signal
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import compare_reuse
from compare_reuse import (
    ANONYMOUS,
    CELLS,
    CREDENTIALS,
    LIMITS,
    PUBLIC,
    REQUESTS,
    USERS,
    Cell,
    Checker,
    Request,
    allocated,
    client_pool,
    drawn,
    kept_bytes,
    kind_of,
    measure,
    merged,
    point_to,
    report,
    row_of,
    stale,
    start_origin,
    write_pages,
)
from harness import fetch
from reuse_verdict import (
    ARMS,
    BASELINE,
    CEILING,
    CHURN,
    COLD,
    FULL,
    NEEDED,
    PLAIN,
    PRIVATE,
    QUIET,
    REUSE,
    WARM,
)
from variant_reuse import config

PAGES = 6


def draw(cell, count=200):
    return drawn(cell, count, random.Random(1))


class Pages(unittest.TestCase):
    """With the origin's files."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="reuse-pages-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.root.chmod(0o755)
        write_pages(self.root, PAGES)


class Counted(Pages):
    def wrong(self, request, coding, body):
        kind = kind_of(request, {"content-encoding": coding}, body)
        return Checker(self.root).wrong({kind: 3}, {kind: body})

    def test_requests_are_those_of_the_cell(self):
        mixed = CELLS["mixed"]
        found = drawn(mixed, REQUESTS, random.Random(1))
        self.assertEqual({request.accept for request in found}, set(mixed.accepts))
        for user, share in ((PUBLIC, 0.8), (CREDENTIALS, 0.1), (ANONYMOUS, 0.1)):
            count = sum(request.user == user for request in found)
            self.assertAlmostEqual(count / len(found), share, delta=0.03)
        for request in found:
            self.assertEqual(request.path.startswith("/page/"), request.user == PUBLIC)
            self.assertEqual(request.name in USERS, request.user != PUBLIC)

    def test_verdict_needs_every_cell_with_a_criterion(self):
        named = [
            name for name, cell in CELLS.items() if cell.workload in (WARM, COLD, PRIVATE, CHURN)
        ]
        self.assertEqual(named, list(NEEDED))

    def test_a_body_that_clients_share_is_kept_once(self):
        kinds = [
            (Request(page, accept, *user), coding, size)
            for page, accept, user, coding, size in (
                ("0.json", "gzip", (), "gzip", 100),
                ("0.json", "gzip, deflate", (), "gzip", 100),
                # The same entry after a purge.
                ("0.json", "gzip", (), "gzip", 90),
                ("0.json", "gzip, deflate, br, zstd", (), "zstd", 70),
                ("1.json", "gzip", (), "gzip", 50),
                # Not in the cache.
                ("0.json", "gzip;q=0.5, br", (), "br", 60),
                ("0.json", "gzip", (ANONYMOUS, "one"), "gzip", 80),
                ("2.json", "gzip", (), None, 1000),
            )
        ]
        bodies = {kind: bytes(kind[2]) for kind in kinds}
        self.assertEqual(kept_bytes(CEILING, None, dict.fromkeys(kinds, 5), bodies), 90 + 70 + 50)

    def test_a_variant_that_nginx_removes_meanwhile_has_no_size(self):
        self.assertEqual(allocated(self.root / "gone"), 0)
        for kind, size in ((stat.S_IFREG, 4096), (stat.S_IFDIR, 0)):
            found = SimpleNamespace(st_mode=kind, st_blocks=8)
            self.assertEqual(allocated(SimpleNamespace(stat=lambda found=found: found)), size)

    def test_a_refused_purge_is_no_old_page(self):
        refused = mock.patch.object(
            compare_reuse, "fetch", return_value=SimpleNamespace(status=403)
        )
        checker = Checker(self.root)
        with refused, self.assertRaisesRegex(AssertionError, "PURGE /page/0.json: 403"):
            stale(SimpleNamespace(port=0), self.root, [Request("0.json", "gzip")], checker)
        self.assertEqual(os.readlink(self.root / "now"), "v1")

    def test_only_the_page_itself_is_right(self):
        one, two = (Request("0.json", "gzip", ANONYMOUS, name) for name in USERS)
        page = Request("0.json", "gzip")
        body = {request: (self.root / request.file).read_bytes() for request in (one, two, page)}
        self.assertEqual(len(set(body.values())), 3)
        for request, own in body.items():
            packed = gzip.compress(own)
            self.assertEqual(self.wrong(request, None, own), 0)
            self.assertEqual(self.wrong(request, "gzip", packed), 0)
            # A coding that was not offered, bytes in another one, and a page cut short.
            self.assertEqual(self.wrong(request, "br", packed), 3)
            self.assertEqual(self.wrong(request, None, packed), 3)
            self.assertEqual(self.wrong(request, "gzip", packed[:-9]), 3)
        # The right page in a coding that this client does not take.
        other = Request("0.json", "br")
        self.assertEqual(self.wrong(other, "gzip", gzip.compress(body[page])), 3)
        self.assertEqual(self.wrong(one, "gzip", gzip.compress(body[two])), 3)
        self.assertEqual(self.wrong(page, "gzip", gzip.compress(body[one])), 3)

    def test_a_private_page_from_a_cache_is_wrong(self):
        checker = Checker(self.root)
        for user, wrong in ((ANONYMOUS, 1), (CREDENTIALS, 1), (PUBLIC, 0)):
            request = Request("0.json", "gzip", user, "" if user == PUBLIC else "one")
            # The right body, so that only the headers tell.
            body = (self.root / request.file).read_bytes()
            for name, state, stored in (
                ("x-variant", "REVALIDATED", True),
                ("x-variant", "HIT", True),
                ("x-variant", "FRESH", True),
                ("x-variant-source", "FRESH", True),
                ("x-variant", "MISS", False),
                ("x-variant-source", "-", False),
            ):
                with self.subTest(user=user, name=name, state=state):
                    kind = kind_of(request, {name: state}, body)
                    self.assertEqual(checker.wrong({kind: 1}, {kind: body}), wrong * stored)

    def test_a_failed_start_leaves_no_directory(self):
        with tempfile.TemporaryDirectory(prefix="reuse-") as place:
            fails = mock.patch.object(compare_reuse, "Server", side_effect=RuntimeError("no start"))
            with mock.patch.object(tempfile, "tempdir", place), fails:
                with self.assertRaisesRegex(RuntimeError, "no start"):
                    origin = SimpleNamespace(port=1)
                    cell = CELLS["warm-full"]
                    measure(None, self.root, origin, BASELINE, cell, [], None, 0, None)
            self.assertEqual(os.listdir(place), [])

    def test_an_old_version_is_wrong(self):
        checker = Checker(self.root)
        page = Request("0.json", "gzip")
        old = (self.root / page.file).read_bytes()
        kind = kind_of(page, {}, old)
        self.assertTrue(checker.right(kind, old))
        point_to(self.root, "v2")
        self.assertFalse(checker.right(kind, old))
        point_to(self.root, "v1")
        self.assertTrue(checker.right(kind, old))

    def test_figures_of_a_measurement(self):
        results = [(0.002, 100, True, True)] * 97 + [(0.004, 300, False, False)] * 3
        row = row_of(results, 9, 2, (0, 10**9), (10**9, 18 * 10**8))
        self.assertEqual(row["cpu_us"], 10_000)
        self.assertEqual((row["p95_ms"], row["p99_ms"]), (2, 4))
        self.assertEqual(row["bytes"], 106)
        # Of the 97 public ones.
        self.assertEqual((row["encodes"], row["reused"]), (9 / 97, 1))
        self.assertEqual(row["busy"], 0.9)
        with self.assertRaises(AssertionError):
            row_of([], 0, 2, (0, 0), (1, 1))

    def test_clients_end_without_a_traceback(self):
        # harness.py has a handler that raises, and a fork inherits it.
        self.assertIsNot(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        with client_pool(1) as pool:
            self.assertEqual(pool.apply(signal.getsignal, (signal.SIGTERM,)), signal.SIG_DFL)

    def test_a_result_with_nan_is_refused(self):
        self.assertEqual(compare_reuse.loaded('{"busy": 0.9}'), {"busy": 0.9})
        for name in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, f"^{name} in a result"):
                compare_reuse.loaded(f'{{"busy": {name}}}')

    def test_parts_of_a_run_are_judged_together(self):
        row = dict.fromkeys(compare_reuse.COLUMNS, 1.0)
        part = {
            "schema": compare_reuse.SCHEMA,
            "dedicated": False,
            "options": {"rounds": 2},
            "identity_bytes": 10,
            "inputs": dict.fromkeys(compare_reuse.SAME, "same"),
            "cells": [
                {
                    "name": "warm-full",
                    "workload": "warm",
                    "load": FULL,
                    "arms": {arm: [dict(row, wrong=0)] * 2 for arm in ARMS},
                }
            ],
        }
        other = copy.deepcopy(part)
        other["cells"][0].update(name="warm-quiet", load=QUIET)
        both = merged([part, other])
        self.assertEqual(
            [cell["name"] for cell in both["cells"]],
            ["warm-full", "warm-quiet"],
        )
        self.assertIn("verdict: no verdict", report(both))
        with self.assertRaisesRegex(ValueError, "more than one"):
            merged([part, part])
        for changes in ({"workload": "mixed"}, {"load": QUIET}, {"name": "warm"}):
            with self.subTest(changes):
                renamed = {**part, "cells": [{**part["cells"][0], **changes}]}
                with self.assertRaisesRegex(ValueError, "is not a cell of this comparison"):
                    merged([renamed])
        with self.assertRaisesRegex(ValueError, "not of schema"):
            merged([{**part, "schema": "autocompress-reuse/0"}])
        for where, key in ((other, "options"), (other["inputs"], "module_sha256")):
            before, where[key] = where[key], "another"
            with self.assertRaisesRegex(ValueError, key):
                merged([part, other])
            where[key] = before


class Servers(Pages):
    """A short measurement of each server."""

    def setUp(self):
        super().setUp()
        cpu = min(os.sched_getaffinity(0))
        self.options = SimpleNamespace(
            clients=2, rate=200, rounds=2, seconds=0.4, warm=0.1, worker_cpu=cpu
        )
        self.pool = client_pool(2)
        self.addCleanup(self.pool.terminate)
        self.origin = start_origin(self.root, max(os.sched_getaffinity(0)))
        self.addCleanup(self.origin.stop)

    def rows(self, cell):
        requests = draw(cell)
        checker = Checker(self.root)
        return {
            arm: measure(
                self.pool, self.root, self.origin, arm, cell, requests, self.options, 0, checker
            )
            for arm in ARMS
        }

    def test_changing_pages(self):
        rows = self.rows(Cell(CHURN, FULL, pages=PAGES, purge_after=50))
        self.assertEqual({arm: row["wrong"] for arm, row in rows.items()}, dict.fromkeys(ARMS, 0))
        self.assertEqual((rows[PLAIN]["encodes"], rows[PLAIN]["reused"]), (0, 0))
        self.assertGreater(rows[BASELINE]["encodes"], 0.95)
        self.assertEqual(rows[BASELINE]["reused"], 0)
        for arm in (REUSE, CEILING):
            with self.subTest(arm):
                self.assertGreater(rows[arm]["reused"], 0.5)
                self.assertLess(rows[arm]["encodes"], 0.5)
                self.assertGreater(rows[arm]["kept_bytes"], 0)
        # A purge ends the variants of the prototype, and not those of the ceiling.
        self.assertGreater(rows[REUSE]["encodes"], 0)
        self.assertEqual(rows[CEILING]["encodes"], 0)

    def test_cold_pages(self):
        rows = self.rows(Cell(COLD, QUIET, pages=PAGES))
        self.assertEqual({arm: row["wrong"] for arm, row in rows.items()}, dict.fromkeys(ARMS, 0))
        for arm in (BASELINE, REUSE):
            with self.subTest(arm):
                self.assertEqual(rows[arm]["reused"], 0)
                self.assertGreater(rows[arm]["encodes"], 0.95)

    def test_each_cold_page_is_new_to_the_source(self):
        # With variants too: the headers must show a hit of the source behind them.
        for arm in (BASELINE, REUSE):
            with self.subTest(arm), tempfile.TemporaryDirectory(prefix="reuse-") as work:
                Path(work).chmod(0o755)
                outer, http = config(arm, self.origin.port, work, LIMITS)
                nginx = compare_reuse.Server(
                    compare_reuse.modes.COMMON + http, self.root, self.addCleanup, outer=outer
                )
                for number in range(3):
                    path = f"/page/0.json?0-{number}"
                    found = [
                        fetch(nginx.port, path, {"Accept-Encoding": "gzip"}).headers.get(
                            "x-variant-source"
                        )
                        for _ in range(2)
                    ]
                    self.assertNotEqual(found[0], "FRESH")
                    self.assertEqual(found[1], "FRESH")
                nginx.stop()

    def test_pages_of_two_users(self):
        for user in (CREDENTIALS, ANONYMOUS):
            rows = self.rows(Cell(PRIVATE, FULL, pages=PAGES, users=((user, 1),)))
            for arm, row in rows.items():
                with self.subTest(user=user, arm=arm):
                    # None is the page of the other user, and none came from a cache.
                    self.assertEqual(row["wrong"], 0)
                    self.assertEqual(row["kept_bytes"], 0)

    def test_finds_old_pages(self):
        """The ceiling has them: its pages do not end with their source."""
        requests = draw(Cell(CHURN, FULL, pages=PAGES))
        for arm, old in ((REUSE, False), (CEILING, True)):
            with self.subTest(arm), tempfile.TemporaryDirectory(prefix="reuse-") as work:
                Path(work).chmod(0o755)
                outer, http = config(arm, self.origin.port, work, LIMITS)
                nginx = compare_reuse.Server(
                    compare_reuse.modes.COMMON + http, self.root, self.addCleanup, outer=outer
                )
                checker = Checker(self.root)
                self.assertEqual(
                    checker.wrong(*compare_reuse.fetch_all(nginx.port, requests, 3)), 0
                )
                self.assertEqual(stale(nginx, self.root, requests, checker) > 0, old)
                nginx.stop()


if __name__ == "__main__":
    unittest.main()
