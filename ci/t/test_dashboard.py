"""dashboard/ and tools/log-to-sqlite.py. The queries run in the SQLite of Python, so this
needs no nginx and no dashboard server.
"""

import gzip
import importlib.util
import io
import json
import os
import re
import sqlite3
import struct
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("log_to_sqlite", ROOT / "tools" / "log-to-sqlite.py")
log_to_sqlite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(log_to_sqlite)

DASHBOARD = json.loads((ROOT / "dashboard/autocompress.json").read_text(encoding="utf-8"))
SAMPLE = ROOT / "dashboard/sample.jsonl"
DOCS = (ROOT / "docs/README.md").read_text(encoding="utf-8")
FIRST, LAST = 1796126400, 1796127300  # the times of the sample
A, B, C = "a.example", "b.example", "c.example"
# bytes out of bytes in, over all responses that have both counters.
SAVED_A, SAVED_B = 1 - 4830 / 10100, 1 - 11260 / 80200
TOTALS = "Totals and weighted savings per vhost"
CODINGS = "Codings per vhost"
FALLBACK = "Bypass and memory fallback per vhost"
REASONS = "All reasons for a plain response"
STEPS = "Load step distribution per vhost"
SKIPPED = "Log lines skipped at the last load (all times)"
EXPECTED = {
    TOTALS: [
        (A, 7, 3, 10100, 4830, SAVED_A),
        (B, 8, 3, 80200, 11260, SAVED_B),
        (C, 1, 0, None, None, None),
    ],
    CODINGS: [
        (A, "br", 1, 9000, 4500, 0.5),
        (A, "gzip", 1, 1000, 200, 0.8),
        (A, "none recorded", 4, None, None, None),
        (A, "zstd", 1, 100, 130, -0.3),
        (B, "gzip", 1, 200, 260, -0.3),
        (B, "none recorded", 5, None, None, None),
        (B, "zstd", 2, 80000, 11000, 1 - 11000 / 80000),
        (C, "none recorded", 1, None, None, None),
    ],
    FALLBACK: [(A, 2, 1), (B, 1, 2), (C, 0, 0)],
    REASONS: [
        (A, "bypass", 2),
        (A, "memory", 1),
        (B, "bypass", 1),
        (B, "client", 1),
        (B, "memory", 2),
    ],
    STEPS: [(A, 1, 2), (A, 3, 1), (B, 2, 2), (B, 5, 1)],
    SKIPPED: [(2,)],
}


def queries():
    return {panel["title"]: panel["targets"][0]["queryText"] for panel in DASHBOARD["panels"]}


def run(database, query, start=FIRST, end=LAST):
    """What Grafana does with a query: fill in the time range, in ms, and ask SQLite."""
    query = query.replace("$__from", str(start * 1000)).replace("$__to", str(end * 1000))
    connection = sqlite3.connect(database)
    try:
        return connection.execute(query).fetchall()
    finally:
        connection.close()


def line(**fields):
    entry = dict.fromkeys(("coding", "level", "step", "bytes_in", "bytes_out", "reason"), "")
    entry |= {"time": f"{FIRST}.000", "vhost": A}
    return json.dumps(entry | fields)


def posix_acl(user):
    """user::rw-, user:<user>:r--, group::---, mask::r--, other::---, as Linux stores it."""
    entries = [(1, 6, -1), (2, 4, user), (4, 0, -1), (16, 4, -1), (32, 0, -1)]
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *entry) for entry in entries)


class Case(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)

    def load(self, *logs):
        """The tool on these files: exit status, its output and the database."""
        database = self.work / "compression.db"
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = log_to_sqlite.main([str(database), *map(str, logs)])
        return status, output.getvalue(), database

    def load_lines(self, lines):
        log = self.work / "access.json"
        log.write_text("".join(f"{entry}\n" for entry in lines), encoding="utf-8")
        status, output, database = self.load(log)
        self.assertEqual(status, 0, output)
        return database

    def assert_rows(self, actual, expected):
        self.assertEqual(len(actual), len(expected), actual)
        for row, wanted in zip(actual, expected, strict=True):
            self.assertEqual(len(row), len(wanted), row)
            for value, want in zip(row, wanted, strict=True):
                if isinstance(want, float):
                    self.assertIsNotNone(value, row)
                    self.assertAlmostEqual(value, want, msg=row)
                else:
                    self.assertEqual(value, want, row)


class Sample(Case):
    def setUp(self):
        super().setUp()
        status, output, self.database = self.load(SAMPLE)
        self.assertEqual(status, 0, output)
        self.assertIn("16 lines stored, 2 skipped", output)

    def test_every_panel(self):
        shipped = queries()
        self.assertEqual(set(shipped), set(EXPECTED))
        for title, expected in EXPECTED.items():
            with self.subTest(panel=title):
                self.assert_rows(run(self.database, shipped[title]), expected)

    def test_savings_are_weighted(self):
        query = queries()[TOTALS]
        weighted = "1.0 - 1.0 * SUM(bytes_out) / NULLIF(SUM(bytes_in), 0)"
        self.assertIn(weighted, query)
        # Control: the average of the percentages of the responses is another number.
        averaged = run(self.database, query.replace(weighted, "AVG(1.0 - 1.0*bytes_out/bytes_in)"))
        self.assertAlmostEqual(averaged[0][5], (0.8 + 0.5 - 0.3) / 3)
        with self.assertRaises(AssertionError):
            self.assert_rows(averaged, EXPECTED[TOTALS])

    def test_missing_counters_are_not_zero(self):
        head_only = run(self.database, queries()[TOTALS])[2]
        self.assertEqual(head_only, (C, 1, 0, None, None, None))
        # Control: with zero for a missing counter the dashboard would claim bytes.
        connection = sqlite3.connect(self.database)
        with connection:
            connection.execute(
                "UPDATE requests SET bytes_in = COALESCE(bytes_in, 0),"
                " bytes_out = COALESCE(bytes_out, 0)"
            )
        connection.close()
        with self.assertRaises(AssertionError):
            self.assert_rows(run(self.database, queries()[TOTALS]), EXPECTED[TOTALS])

    def test_vhosts_stay_apart(self):
        query = queries()[TOTALS]
        # Control: without the grouping two sites become one row.
        merged = query.replace("GROUP BY vhost ORDER BY vhost", "")
        self.assertNotEqual(merged, query)
        self.assertEqual(len(run(self.database, merged)), 1)
        renamed = self.work / "renamed.log"
        renamed.write_bytes(SAMPLE.read_bytes().replace(B.encode(), A.encode()))
        status, output, database = self.load(renamed)
        self.assertEqual(status, 0, output)
        with self.assertRaises(AssertionError):
            self.assert_rows(run(database, query), EXPECTED[TOTALS])

    def test_time_range(self):
        shipped = queries()
        for title in EXPECTED:
            if title == SKIPPED:
                continue
            with self.subTest(panel=title):
                self.assertEqual(run(self.database, shipped[title], LAST + 1, LAST + 2), [])
        # Both ends count: the first line alone.
        self.assertEqual(
            run(self.database, shipped[TOTALS], FIRST, FIRST),
            [(A, 1, 1, 1000, 200, 0.8)],
        )

    def test_a_second_run_counts_nothing_twice(self):
        status, output, database = self.load(SAMPLE)
        self.assertEqual(status, 0, output)
        self.assert_rows(run(database, queries()[TOTALS]), EXPECTED[TOTALS])
        # Control: the same file given twice does count twice.
        status, output, database = self.load(SAMPLE, SAMPLE)
        self.assertEqual(run(database, queries()[TOTALS])[0][1], 14)

    def test_compressed_rotated_log(self):
        rotated = self.work / "access.json.1.gz"
        rotated.write_bytes(gzip.compress(SAMPLE.read_bytes()))
        status, output, database = self.load(rotated)
        self.assertEqual(status, 0, output)
        self.assert_rows(run(database, queries()[TOTALS]), EXPECTED[TOTALS])
        # Control: a damaged file is an error and the database stays.
        rotated.write_bytes(rotated.read_bytes()[:-9])
        status, output, database = self.load(rotated)
        self.assertEqual(status, 1, output)
        self.assert_rows(run(database, queries()[TOTALS]), EXPECTED[TOTALS])
        self.assertEqual(list(self.work.glob("*.tmp")), [])


class Lines(Case):
    def test_malformed_lines_are_skipped_and_counted(self):
        good = line(bytes_in="10", bytes_out="5")
        bad = [
            "",
            "not JSON",
            good[:-7],
            "[]",
            '"text"',
            "[" * 100000,
            line(bytes_in="10"),
            line(bytes_out="10"),
            line(bytes_in="-1", bytes_out="5"),
            line(bytes_in="1.5", bytes_out="5"),
            line(bytes_in="9" * 16, bytes_out="5"),
            line(step="high"),
            line(time=""),
            line(time="nan"),
            line(vhost=None),
            line(coding=7),
            line(vhost="\ud800"),
            line(coding="\udfff"),
            line(reason="\ud800"),
            # The format of the recipe for reading, without time and vhost.
            '{"coding":"","level":"","step":"","bytes_in":"","bytes_out":"","reason":""}',
        ]
        database = self.load_lines([good, *bad])
        self.assertEqual(run(database, queries()[SKIPPED]), [(len(bad),)])
        self.assertEqual(run(database, queries()[TOTALS]), [(A, 1, 1, 10, 5, 0.5)])

    def test_bytes_that_are_not_utf8(self):
        log = self.work / "access.json"
        log.write_bytes(b"\xff\xfe\n" + line().encode() + b"\n")
        status, output, database = self.load(log)
        self.assertEqual(status, 0, output)
        self.assertEqual(run(database, queries()[SKIPPED]), [(1,)])

    def test_nothing_of_the_format_keeps_the_database(self):
        database = self.load_lines([line(bytes_in="10", bytes_out="5")])
        before = database.read_bytes()
        other = self.work / "combined.log"
        other.write_text("127.0.0.1 - - GET / 200\n", encoding="utf-8")
        status, output, _ = self.load(other)
        self.assertEqual(status, 1)
        self.assertIn("none of the 1 lines", output)
        self.assertEqual(database.read_bytes(), before)
        status, output, _ = self.load(self.work / "missing.log")
        self.assertEqual(status, 1, output)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(list(self.work.glob("*.tmp")), [])

    def test_database_mode(self):
        for mask, mode in ((0o022, 0o644), (0o000, 0o644), (0o077, 0o600)):
            previous = os.umask(mask)
            try:
                database = self.load_lines([line()])
            finally:
                os.umask(previous)
            self.assertEqual(database.stat().st_mode & 0o777, mode, oct(mask))
            database.unlink()

    def test_a_refresh_keeps_the_mode_of_the_database(self):
        database = self.load_lines([line()])
        database.chmod(0o600)
        previous = os.umask(0o022)
        try:
            self.load_lines([line()])
        finally:
            os.umask(previous)
        self.assertEqual(database.stat().st_mode & 0o777, 0o600)

    def test_a_refresh_keeps_the_owner_and_group(self):
        database = self.load_lines([line()])
        there = database.stat()
        with patch("os.chown") as chown:
            self.load_lines([line()])
        [(temporary, owner, group)] = [call.args for call in chown.call_args_list]
        self.assertTrue(str(temporary).endswith(".tmp"), temporary)
        self.assertEqual((owner, group), (there.st_uid, there.st_gid))
        # Without the right to do that the database that is there stays.
        before = database.read_bytes()
        log = self.work / "more.log"
        log.write_text(f"{line()}\n{line()}\n", encoding="utf-8")
        with patch("os.chown", side_effect=PermissionError("not permitted")):
            status, output, _ = self.load(log)
        self.assertEqual(status, 1, output)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(list(self.work.glob("*.tmp")), [])

    def test_a_refresh_keeps_the_acl(self):
        database = self.load_lines([line()])
        acl = posix_acl(os.getuid())
        os.setxattr(database, log_to_sqlite.ACL, acl)
        self.load_lines([line()])
        self.assertEqual(os.getxattr(database, log_to_sqlite.ACL), acl)

    def test_a_refresh_adds_no_acl(self):
        database = self.load_lines([line()])
        os.setxattr(self.work, "system.posix_acl_default", posix_acl(os.getuid()))
        self.load_lines([line()])
        self.assertNotIn(log_to_sqlite.ACL, os.listxattr(database))

    def test_a_refresh_without_extended_attributes(self):
        self.load_lines([line()])
        # What os has where Python reads none, as on FreeBSD.
        getxattr = os.getxattr
        del os.getxattr
        try:
            self.load_lines([line()])
        finally:
            os.getxattr = getxattr

    def test_a_link_to_the_database_stays(self):
        target = self.load_lines([line()])
        link = self.work / "link.db"
        link.symlink_to(target.name)
        log = self.work / "more.log"
        log.write_text(f"{line()}\n{line()}\n", encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(log_to_sqlite.main([str(link), str(log)]), 0)
        self.assertTrue(link.is_symlink())
        self.assertEqual(run(target, queries()[TOTALS])[0][1], 2)

    def test_a_log_is_not_written_over(self):
        first, second = self.work / "compression.json", self.work / "compression.json.1"
        for log in (first, second):
            log.write_text(f"{line()}\n", encoding="utf-8")
        output = io.StringIO()
        with redirect_stderr(output):
            # The database was forgotten.
            self.assertEqual(log_to_sqlite.main([str(first), str(second)]), 1)
        self.assertIn("is not an SQLite database", output.getvalue())
        self.assertEqual(first.read_text(encoding="utf-8"), f"{line()}\n")
        # Also not the empty file that a rotation leaves.
        first.write_bytes(b"")
        with redirect_stderr(output):
            status = log_to_sqlite.main([str(first), str(second)])
        self.assertEqual(status, 1, output.getvalue())
        self.assertEqual(first.read_bytes(), b"")

    def test_large_sums(self):
        big = "9" * 15
        database = self.load_lines([line(bytes_in=big, bytes_out=big)] * 10000)
        totals = run(database, queries()[TOTALS])
        [(vhost, responses, measured, bytes_in, bytes_out, saved)] = totals
        self.assertEqual((vhost, responses, measured, saved), (A, 10000, 10000, 0.0))
        # Not to the last digit: older SQLite versions add REAL values less exactly.
        for total in (bytes_in, bytes_out):
            self.assertAlmostEqual(total / (int(big) * 10000), 1.0)

    def test_standard_input_twice(self):
        stdin = io.TextIOWrapper(io.BytesIO(f"{line()}\n".encode()))
        with patch("sys.stdin", stdin):
            status, output, database = self.load("-", "-")
        self.assertEqual(status, 0, output)
        self.assertEqual(run(database, queries()[TOTALS])[0][1], 1)

    def test_empty_log(self):
        database = self.load_lines([])
        self.assertEqual(run(database, queries()[TOTALS]), [])

    def test_other_fields_are_not_stored(self):
        database = self.load_lines([line(url="/secret?token=1", request_id="abc123", vhost="")])
        contents = database.read_bytes()
        self.assertNotIn(b"secret", contents)
        self.assertNotIn(b"abc123", contents)
        # Control: what is stored can be found that way.
        self.assertIn(b"(no server_name)", contents)


class Shipped(Case):
    def test_documented_format_loads(self):
        [block] = re.findall(
            r"^```nginx\n(# Autocompress dashboard log format\n.*?)^```$", DOCS, re.M | re.S
        )
        text = "".join(re.findall(r"'([^']*)'", block))
        used = re.findall(r"\$(\w+)", text)
        self.assertNotIn("host", used)
        values = {
            "msec": f"{FIRST}.123",
            "server_name": A,
            "autocompress_coding": "br",
            "autocompress_level": "4",
            "autocompress_step": "2",
            "autocompress_bytes_in": "1000",
            "autocompress_bytes_out": "100",
            "autocompress_reason": "",
        }
        self.assertEqual(set(used), set(values))
        filled = re.sub(r"\$(\w+)", lambda match: values[match[1]], text)
        database = self.load_lines([filled])
        self.assertEqual(run(database, queries()[TOTALS]), [(A, 1, 1, 1000, 100, 0.9)])
        self.assertEqual(run(database, queries()[STEPS]), [(A, 2, 1)])

    def test_every_panel_asks_the_imported_datasource(self):
        [wanted] = DASHBOARD["__inputs"]
        uid = "${" + wanted["name"] + "}"
        for panel in DASHBOARD["panels"]:
            [target] = panel["targets"]
            for source in (panel["datasource"], target["datasource"]):
                self.assertEqual(source, {"type": wanted["pluginId"], "uid": uid})
            # The plugin reads one, the editor shows the other.
            self.assertEqual(target["queryText"], target["rawQueryText"])


if __name__ == "__main__":
    unittest.main()
