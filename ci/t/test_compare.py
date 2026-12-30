"""The verdicts and recommendations of "compare-modes.py --matrix". No server runs: the
figures are made up, and the run of the failed decoding has a measurement of its own."""

import argparse
import contextlib
import gzip
import http.client
import io
import os
import runpy
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import zlib
from pathlib import Path
from unittest import mock

# harness.py and compare-modes.py takes both from ci/run.sh; nothing here starts them.
os.environ.setdefault("NGINX_BIN", "nginx")
os.environ.setdefault("MODULE_SO", "module.so")

import compare_matrix
import compare_streams
import compare_verdict
from compare_verdict import BASELINE, FULL, QUIET

modes = runpy.run_path(str(Path(__file__).with_name("compare-modes.py")))

AUTO = "auto-balanced"


def rows(rps=1000, *, busy=1.0, size=1000.0, cpu=100.0, link=0.01, rounds=5):
    values = rps if isinstance(rps, (tuple, list)) else [rps] * rounds
    times = {f"{kind}{p}": 0.001 for kind in ("ttfb", "ttlb") for p in (50, 95, 99)}
    return [
        {
            "rps": v,
            "link": link,
            "busy": busy,
            "bytes": size,
            "cpu": cpu,
            "peak": 9000,
            "fallbacks": 0.0,
            **times,
        }
        for v in values
    ]


def cell(candidate, baseline=None, load=FULL, split="explore", codings=("gzip", "zstd")):
    fixed = baseline or rows()
    return {
        "size": {BASELINE: fixed[0]["bytes"], AUTO: candidate[0]["bytes"]},
        "workload": "json",
        "split": split,
        "load": load,
        "offers": ["gzip, zstd", "gzip"],
        "policies": {BASELINE: fixed, AUTO: candidate},
        "codings": {BASELINE: list(codings), AUTO: ["gzip", "zstd"]},
    }


def result(*cells, runner="dedicated", sha=None, status="ok"):
    sha = sha or compare_matrix.sha256(compare_matrix.POLICIES[BASELINE].encode())
    inputs = {
        "policies": {BASELINE: {"sha256": sha}, AUTO: {"sha256": "x"}},
        "runner": runner,
        "rate": 100,
    }
    return compare_verdict.judge(
        {"status": status, "error": None, "inputs": inputs, "cells": list(cells)}
    )


class Markdown(unittest.TestCase):
    def test_verdicts_name_the_split(self):
        found = result(cell(rows()), cell(rows(), split="holdout"))
        self.assertEqual([item["split"] for item in found["verdicts"]], ["explore", "holdout"])
        text = self.render(found)
        self.assertIn(f"\n- json (explore) full {AUTO}: holds\n", text)
        self.assertIn(f"\n- json (holdout) full {AUTO}: holds\n", text)

    def render(self, found, **more):
        inputs = {"commit": "c", "server": "s", "rounds": 5, "seconds": 1, "link": 20}
        return compare_verdict.markdown({**found, **more, "inputs": {**inputs, **found["inputs"]}})

    def table(self, text, title):
        """The rows below this heading, each as its columns by name."""
        lines = text.partition(f"## {title}\n\n")[2].partition("\n\n")[0].splitlines()
        head, _, *body = [[part.strip() for part in line.split("|")[1:-1]] for line in lines]
        return [dict(zip(head, row, strict=True)) for row in body]

    def test_figures_are_in_their_columns(self):
        candidate = [
            {**row, "fallbacks": 0.25, "peak": 7000, "ttfb95": 0.002, "ttlb99": 0.003}
            for row in rows(1200, size=800.0, cpu=90.0)
        ]
        found = result(cell(candidate))
        row = self.table(self.render(found), "json (explore), full")[1]
        self.assertEqual(
            row,
            {
                "policy": AUTO,
                "req/s": "1200",
                "TTFB p50/p95/p99 ms": "1.000/2.000/1.000",
                "TTLB p50/p95/p99 ms": "1.000/1.000/3.000",
                "bytes/resp": "800",
                "CPU us/resp": "90",
                "peak RSS KiB": "7000",
                "fallbacks": "25.0%",
                "rps spread": "0%",
            },
        )
        self.assertIn(
            f"\n- json: {AUTO}, smaller output at comparable CPU time"
            " (80% of the idle output size; held-out corpus: not measured)\n",
            self.render(found),
        )

    def test_recovery_and_records(self):
        fixed = [{**row, "recovery_ms": 5.0} for row in rows(100)]
        lost = [*fixed[1:], {**fixed[0], "recovery_ms": None}]
        found = result(cell(lost, fixed, load=compare_verdict.RECOVERY))
        record = {
            "protocol": "h2",
            "policy": AUTO,
            "coding": "br",
            "first_record_median_ms": 1.5,
            "inter_record_median_ms": 2.5,
            "record_latency_median_ms": 3.5,
        }
        text = self.render(found, records=[record])
        self.assertEqual(
            [row["recovery ms"] for row in self.table(text, "json (explore), recovery")],
            ["5", "not in every round"],
        )
        self.assertEqual(
            [list(row.values()) for row in self.table(text, "Streamed records, medians in ms")],
            [["h2", AUTO, "br", "1.5", "2.5", "3.5"]],
        )
        self.assertIn(": no verdict: no recovery", text)
        self.assertIn("\n- none\n", text)


class Case(unittest.TestCase):
    def verdict(self, *args, **kwargs):
        [found] = result(*args, **kwargs)["verdicts"]
        return found

    def refused(self, why, *args, **kwargs):
        found = self.verdict(*args, **kwargs)
        self.assertEqual(found["verdict"], "no verdict", found)
        self.assertIn(why, "; ".join(found["reasons"]))


class Verdicts(Case):
    def test_good_result(self):
        self.assertEqual(self.verdict(cell(rows(1100)))["verdict"], "holds")
        self.assertEqual(self.verdict(cell(rows(950)))["verdict"], "holds")
        self.assertEqual(self.verdict(cell(rows(940)))["verdict"], "does not hold")
        quiet = cell(rows(100, link=0.0106), rows(100), load=QUIET)
        self.assertEqual(self.verdict(quiet)["verdict"], "does not hold")

    def test_pinned_baseline(self):
        directives = compare_matrix.POLICIES[BASELINE]
        self.assertEqual(
            compare_matrix.sha256(directives.encode()), compare_verdict.BASELINE_SHA256
        )

    def test_baseline_mismatch(self):
        self.assertEqual(self.verdict(cell(rows()))["verdict"], "holds")
        self.refused("not the agreed ones", cell(rows()), sha="0" * 64)
        self.refused("sent no zstd", cell(rows(), codings=["gzip"]))
        self.refused("not the same rounds", cell(rows(rounds=6)))
        missing = cell(rows())
        del missing["policies"][BASELINE]
        self.refused("there is no " + BASELINE, missing)
        self.assertEqual(result(missing)["recommendations"], [])

    def test_noisy_run(self):
        steady = (1000, 1010, 990, 1005, 995)
        self.assertEqual(self.verdict(cell(rows(steady)))["verdict"], "holds")
        self.refused("noise: the rounds spread", cell(rows((700, 800, 1000, 1200, 1300))))
        self.refused("noise: the rounds spread", cell(rows(), rows((700, 800, 1000, 1200, 1300))))
        # Each policy is steady enough, the differences within the rounds are not.
        self.refused(
            "distance to the margin",
            cell(rows((900, 960, 1000, 990, 930)), rows((1000, 1060, 940, 1000, 1000))),
        )

    def test_throughput_limited_run(self):
        self.assertEqual(self.verdict(cell(rows(busy=0.9)))["verdict"], "holds")
        self.refused("throughput limit: the worker", cell(rows(busy=0.89)))
        self.refused("throughput limit: the worker", cell(rows(), rows(busy=0.5)))
        self.assertEqual(self.verdict(cell(rows(90), rows(90), load=QUIET))["verdict"], "holds")
        self.refused("throughput limit: only 89", cell(rows(89), rows(89), load=QUIET))

    def test_shared_runner_and_few_rounds(self):
        self.refused("shared runner", cell(rows()), runner="shared")
        self.assertEqual(self.verdict(cell(rows()), runner="dedicated")["verdict"], "holds")
        self.refused("too few rounds", cell(rows(rounds=4), rows(rounds=4)))


class Recommendations(unittest.TestCase):
    def found(self, explore, holdout, runner="dedicated"):
        # Rows of its own for each cell: those of a quiet one get the rate of the server.
        cells = [
            cell([dict(row) for row in candidate], load=load, split=split)
            for split, candidate in (("explore", explore), ("holdout", holdout))
            for load in (QUIET, FULL)
        ]
        for one in cells:
            if one["load"] == QUIET:
                for name in one["policies"]:
                    for row in one["policies"][name]:
                        row["rps"] = 100
        return result(*cells, runner=runner)["recommendations"]

    def test_smaller_output(self):
        [item] = self.found(rows(size=900), rows(size=900))
        self.assertEqual(item["claim"], "smaller output at comparable CPU time")
        self.assertEqual(item["held_out"], "confirmed")
        [item] = self.found(rows(size=900), rows(size=1000))
        self.assertEqual(item["held_out"], "not confirmed")
        [item] = self.found(rows(size=900), rows(size=900, cpu=200))
        self.assertEqual(item["held_out"], "not confirmed")
        self.assertEqual(self.found(rows(size=990), rows(size=990)), [])
        self.assertEqual(self.found(rows(size=900, cpu=120), rows(size=900, cpu=120)), [])

    def test_a_load_without_the_agreed_baseline(self):
        """The quiet server alone cannot say what a policy costs under every load."""
        for size, cpu, sure, unsure in (
            (
                900,
                100,
                "smaller output at comparable CPU time",
                "smaller output; CPU time not established",
            ),
            (1000, 90, "less CPU time at comparable output", None),
        ):
            for codings, claim in ((("gzip", "zstd"), sure), (("gzip",), unsure)):
                # In either order: what one load lacks counts for all of them.
                for turn in (1, -1):
                    with self.subTest(size=size, codings=codings, turn=turn):
                        quiet = cell(rows(100, size=size, cpu=cpu), rows(100), load=QUIET)
                        full = cell(rows(size=size, cpu=cpu), codings=codings)
                        found = result(*(quiet, full)[::turn])["recommendations"]
                        self.assertEqual(
                            [item["claim"] for item in found], [claim] if claim else []
                        )

    def test_a_stronger_held_out_claim_confirms_the_size(self):
        noisy = rows((700, 800, 1000, 1200, 1300), size=900)
        for explore, holdout, expected in (
            (noisy, rows(size=900), "confirmed"),
            (noisy, noisy, "confirmed"),
            (noisy, rows(size=1000), "not confirmed"),
            (rows(size=900), noisy, "not confirmed"),
        ):
            [item] = self.found(explore, holdout)
            self.assertEqual(item["held_out"], expected, item)

    def test_less_cpu(self):
        [item] = self.found(rows(cpu=80), rows(cpu=80))
        self.assertEqual(item["claim"], "less CPU time at comparable output")
        self.assertEqual(self.found(rows(cpu=80, size=1100), rows(cpu=80, size=1100)), [])
        [item] = self.found(rows(cpu=80), rows(cpu=200))
        self.assertEqual(item["held_out"], "not confirmed")
        noisy = rows(cpu=80)
        for row, cpu in zip(noisy, (40, 60, 80, 100, 120), strict=True):
            row["cpu"] = cpu
        self.assertEqual(self.found(noisy, rows(cpu=80)), [])

    def test_larger_output_under_load(self):
        for loaded, claims in ((1000, 1), (1100, 0)):
            one = cell(rows(cpu=80, size=loaded))
            one["size"][AUTO] = 1000
            self.assertEqual(len(result(one)["recommendations"]), claims, loaded)

    def test_smaller_idle_output_but_larger_under_load(self):
        for runner in ("dedicated", "shared"):
            one = cell(rows(size=1100))
            one["size"][AUTO] = 900
            self.assertEqual(result(one, runner=runner)["recommendations"], [], runner)

    def test_slower_under_full_load_is_not_recommended(self):
        [item] = self.found(rows(960, size=900), rows(960, size=900))
        self.assertEqual(item["policy"], AUTO)
        for explore, holdout in ((900, 1000), (1000, 900)):
            with self.subTest(explore=explore, holdout=holdout):
                found = self.found(rows(explore, size=900), rows(holdout, size=900))
                self.assertEqual(found, [])

    def test_shared_runner_claims_only_the_size(self):
        self.assertEqual(self.found(rows(cpu=80), rows(cpu=80), runner="shared"), [])
        [item] = self.found(rows(size=900), rows(size=900), runner="shared")
        self.assertEqual(item["claim"], "smaller output; CPU time not established")
        self.assertIsNone(item["cpu_of_baseline"])


class Burst(Case):
    def probes(self, *after):
        """20 responses of 1 s and 100 bytes before a burst that ended at 10 s, and
        `after` as (start, seconds, bytes)."""
        before = [(n / 100, "r", 1.0, 100) for n in range(20)]
        return before, [(start, "r", took, wire) for start, took, wire in after], 10.0

    def test_recovery_time(self):
        slow = [(10 + n / 10, 2.0, 100) for n in range(10)]
        good = [(11 + n / 10, 1.0, 100) for n in range(20)]
        self.assertAlmostEqual(
            compare_verdict.recovery_ms(*self.probes(*slow, *good)), 1000, delta=100
        )
        # Smaller output is back only when its size is.
        large = [(10 + n / 10, 1.0, 200) for n in range(10)]
        self.assertGreater(compare_verdict.recovery_ms(*self.probes(*large, *good)), 500)
        self.assertEqual(compare_verdict.recovery_ms(*self.probes(*good)), 1000)
        self.assertIsNone(compare_verdict.recovery_ms(*self.probes(*slow)))
        self.assertIsNone(compare_verdict.recovery_ms(*self.probes(*good[:19])))

    def test_no_recovery_gives_no_verdict(self):
        fixed = [{**row, "recovery_ms": 5.0} for row in rows(100)]
        for value, expected in ((5.0, "holds"), (None, "no verdict")):
            found = [{**row, "recovery_ms": value} for row in rows(100)]
            item = self.verdict(cell(found, fixed, load=compare_verdict.RECOVERY))
            self.assertEqual(item["verdict"], expected, item)

    def test_burst_is_judged_by_throughput(self):
        found = self.verdict(cell(rows(500), load=compare_verdict.BURST))
        self.assertEqual(found["verdict"], "does not hold", found)
        self.refused("throughput limit", cell(rows(busy=0.5), load="full-c2"))

    def test_memory_budget_needs_the_same_plain_responses(self):
        plain = [{**row, "fallbacks": 0.2} for row in rows()]
        self.refused("plain responses", cell(plain, load="full-c16-mem1m"))
        self.assertEqual(self.verdict(cell(plain, load="full-c16"))["verdict"], "holds")

    def test_late_probe_does_not_catch_up(self):
        sent = []
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        class Slow:
            first = 0.0

            def __init__(self, port):
                pass

            def get(self, path, accept):
                sent.append(now[0])
                if len(sent) == 1:
                    sleep(0.2)
                return None, b"", 1

        # A clock that only sleep() moves: a late wakeup of this machine changes no send time.
        probe = modes["probe"]
        clock = types.SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
        with mock.patch.dict(probe.__globals__, {"Connection": Slow, "time": clock}):
            probe(0, [("/x", None)], 0, 0.0, 0.38, 0.05)
        # One right after the late one, then each after the interval again.
        expected = [0.0, 0.2, 0.25, 0.30, 0.35]
        self.assertEqual(len(sent), len(expected), sent)
        for at, when in zip(sent, expected, strict=True):
            self.assertAlmostEqual(at, when, msg=sent)

    def test_one_run_gives_burst_and_recovery(self):
        selected = {**compare_matrix.SMOKE, **compare_matrix.DIMENSIONS["burst"]}
        selected.update(workloads=["json"], policies=[BASELINE, AUTO], splits=["explore"])
        found = FailedDecoding().run_matrix(
            b"", selected, loads=(compare_verdict.BURST, compare_verdict.RECOVERY)
        )
        self.assertEqual(found["status"], "ok", found["error"])
        self.assertEqual([item["load"] for item in found["cells"]], ["burst", "recovery"])


class FailedDecoding(unittest.TestCase):
    """A run of run_matrix() with a measurement that answers from the files."""

    def run_matrix(self, damage, selected=compare_matrix.SMOKE, offer="gzip", loads=()):
        def measure_one(root, directives, requests, scenario, number):
            path, accept = requests[0]
            wrong = damage(directives, scenario) if callable(damage) else damage
            body = gzip.compress((root / path[1:]).read_bytes() + wrong)
            row = {
                **rows(rounds=1)[0],
                "ttlb": [0.002],
                "ttfb": [0.001],
            }
            for key in [f"{kind}{p}" for kind in ("ttfb", "ttlb") for p in (50, 95, 99)]:
                del row[key]
            if loads:
                row = {
                    load: {**row, "ttlb": [0.002], "ttfb": [0.001], "recovery_ms": 1.0}
                    for load in loads
                }
            return row, {(path, accept, "gzip"): body}

        def size_one(root, directives, requests):
            path, accept = requests[0]
            return 1000, {(path, accept, "gzip"): gzip.compress((root / path[1:]).read_bytes())}

        options = argparse.Namespace(
            rounds=2,
            seconds=1,
            warm=0,
            rate=100,
            clients=1,
            link=50,
            dedicated=True,
            order_seed=0,
        )
        # A client that takes gzip, so that the coding of the answer is allowed; `offer`
        # may add codings that the answers then lack.
        offers = compare_matrix.OFFERS["mixed"]
        saved = dict(offers)
        offers.clear()
        offers[offer] = 1
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                return modes["run_matrix"](
                    measure_one, size_one, modes["decoders"](), options, selected, {"commit": "c"}
                )
        finally:
            offers.clear()
            offers.update(saved)

    def test_wrong_body_gives_no_verdict(self):
        found = self.run_matrix(b"x")
        self.assertEqual(found["status"], "invalid", found)
        self.assertIn("wrong body", found["error"])
        self.assertEqual(
            (found["cells"], found["verdicts"], found["recommendations"]), ([], [], [])
        )
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    modes["write_result"](
                        {**found, "inputs": {**found["inputs"], "server": "s"}}, out
                    ),
                    3,
                )
            self.assertIn("Invalid run, no verdict", (out / "summary.md").read_text())

    def test_wrong_body_of_the_second_load_only(self):
        first = {}
        found = self.run_matrix(lambda name, load: b"x" * (first.setdefault(name, load) != load))
        self.assertIn("wrong body", str(found["error"]))

    def test_missing_cells_make_the_run_invalid(self):
        for selected in (
            {**compare_matrix.SMOKE, "workloads": []},
            {**compare_matrix.SMOKE, "splits": []},
        ):
            found = self.run_matrix(b"", selected)
            self.assertEqual(found["status"], "invalid", found)
            self.assertIn("missing cells", found["error"])

    def test_dictionary_policy_that_sent_no_dcz_is_invalid(self):
        selected = compare_matrix.DIMENSION_SMOKE["dcz"]
        found = self.run_matrix(b"", {**compare_matrix.SMOKE, "policies": selected["policies"]})
        self.assertEqual(found["status"], "invalid", found)
        self.assertIn("no response was dcz", found["error"])

    def test_static_policy_without_sidecars_is_invalid(self):
        written = []
        sidecars, compare_matrix.sidecars = compare_matrix.sidecars, written.append
        try:
            selected = {**compare_matrix.SMOKE, "policies": [BASELINE, "static"]}
            found = self.run_matrix(b"", selected, "zstd, gzip")
        finally:
            compare_matrix.sidecars = sidecars
        # The measurement of this test answers with gzip only.
        self.assertEqual(len(written), 1)
        self.assertEqual(found["status"], "invalid", found)
        self.assertIn("static: no sidecar of ['zstd']", found["error"])

    def test_needed_codings(self):
        offers = list(compare_matrix.OFFERS["mixed"])
        self.assertEqual(compare_matrix.needed_codings("static", offers), {"zstd", "gzip"})
        self.assertEqual(compare_matrix.needed_codings(BASELINE, offers), set())
        # Brotli comes before gzip, so these clients never get the .gz file.
        offers = list(compare_matrix.OFFERS["br-gzip"])
        self.assertEqual(compare_matrix.needed_codings("static", offers), {"br"})

    def test_sidecar_codings(self):
        offers = list(compare_matrix.OFFERS["mixed"])
        self.assertEqual(compare_matrix.sidecar_codings("static", offers), {"zstd", "br", "gzip"})
        self.assertEqual(compare_matrix.sidecar_codings("static", ["zstd, gzip", None]), {"zstd"})
        self.assertEqual(compare_matrix.sidecar_codings(BASELINE, offers), set())
        for offer, wanted in (("br-gzip", {"br"}), ("zstd-gzip", {"zstd"}), ("gzip", {"gzip"})):
            with self.subTest(offer):
                offers = list(compare_matrix.OFFERS[offer])
                self.assertEqual(compare_matrix.sidecar_codings("static", offers), wanted)

    def test_right_body_gives_verdicts(self):
        found = self.run_matrix(b"")
        self.assertEqual(found["status"], "ok", found["error"])
        self.assertEqual(len(found["verdicts"]), 2)
        self.assertEqual(len(found["cells"][0]["policies"][BASELINE]), 2)


def frame(kind, flags, stream, payload=b""):
    head = len(payload).to_bytes(3, "big") + bytes([kind, flags]) + stream.to_bytes(4, "big")
    return head + payload


class Wire:
    """A socket with what a server has sent."""

    def __init__(self, data):
        self.data = data
        self.sent = b""
        self.reads = []

    def sendall(self, data):
        self.sent += data

    def recv(self, size):
        self.reads.append(time.monotonic())
        part, self.data = self.data[:size], self.data[size:]
        return part


class Heads:
    """A header decoder that gives these headers."""

    def __init__(self, **headers):
        self.headers = {":status": "200", **headers}

    def decode(self, payload):
        return list(self.headers.items())


class Versions(unittest.TestCase):
    def test_a_command_that_says_nothing_is_unknown(self):
        self.assertEqual(compare_matrix.output("echo", "v1"), "v1")
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired("brotli", 30)):
            with mock.patch.object(compare_matrix.subprocess, "run", side_effect=failure):
                self.assertEqual(compare_matrix.output("brotli", "--version"), "unknown")


class Http2Client(unittest.TestCase):
    def get(self, *frames, **headers):
        connection = compare_streams.Connection(
            0, decode=Heads(**headers), sock=Wire(b"".join(frames))
        )
        return connection.get("/x", "gzip")

    def test_response(self):
        head = frame(1, 4, 1, b"h")
        found = self.get(head, frame(0, 0, 1, b"ab"), frame(0, 1, 1, b"c"))
        self.assertEqual(found, (None, b"abc", 9 + 1 + 9 + 2 + 9 + 1))

    def test_first_byte_is_that_of_the_headers_frame(self):
        wire = Wire(frame(1, 5, 1, b"h"))
        connection = compare_streams.Connection(0, decode=Heads(), sock=wire)
        connection.get("/x", "gzip")
        head, payload = wire.reads
        self.assertTrue(head < connection.first < payload, (wire.reads, connection.first))

    def test_connection_window_is_opened(self):
        wire = Wire(b"")
        compare_streams.Connection(0, decode=Heads(), sock=wire)
        # WINDOW_UPDATE for the connection, up to the window of the streams.
        more = (compare_streams.WINDOW - 65535).to_bytes(4, "big")
        self.assertIn(frame(8, 0, 0, more), wire.sent)

    def test_refused_responses(self):
        head, data = frame(1, 4, 1, b"h"), frame(0, 1, 1, b"abc")
        for why, frames, headers in (
            ("status 500", (head, data), {":status": "500"}),
            ("truncated", (head, data), {"content-length": "4"}),
            ("without response headers", (data,), {}),
            ("frame 3", (head, frame(3, 0, 1, bytes(4))), {}),
            ("closed", (head,), {}),
        ):
            with self.subTest(why), self.assertRaisesRegex(AssertionError, why):
                self.get(*frames, **headers)


class Dictionary(unittest.TestCase):
    def test_sizes_leaves_the_dictionary_out(self):
        sizes = compare_matrix.DIMENSIONS["sizes"]
        self.assertNotIn("json-dcz", sizes["workloads"])
        self.assertNotIn("static", sizes["policies"])
        self.assertFalse(compare_matrix.DCZ_POLICIES.keys() & set(sizes["policies"]))
        self.assertIn(BASELINE, sizes["policies"])

    def test_only_a_body_of_this_dictionary(self):
        frame_of_zstd = b"not even a frame"
        for data in (frame_of_zstd, modes["DCZ_HEAD"][:-1] + b"?" + frame_of_zstd):
            with self.assertRaisesRegex(AssertionError, "of this dictionary"):
                modes["undcz"](data)


class Unlengthed(unittest.TestCase):
    def test_only_responses_without_length(self):
        def lengthed(request):
            request.reply(b"abc")

        cleanup = []
        origin = compare_streams.Upstream(
            {"chunked": lambda request: request.chunks([b"ab", b"c"]), "lengthed": lengthed},
            cleanup.append,
        )
        try:
            connection = modes["Unlengthed"](origin.port)
            self.assertEqual(connection.get("/chunked", None)[1], b"abc")
            with self.assertRaisesRegex(AssertionError, "has a length"):
                connection.get("/lengthed", None)
            connection.sock.close()
        finally:
            for stop in cleanup:
                stop()

    def test_the_upstream_of_files(self):
        cleanup = []
        origin = compare_streams.files_upstream(cleanup.append)
        try:
            with tempfile.TemporaryDirectory() as directory:
                body = bytes(range(256)) * 40
                (Path(directory) / "1.json").write_bytes(body)
                (Path(directory) / "other.json").write_bytes(body)
                connection = http.client.HTTPConnection("127.0.0.1", origin.port, timeout=30)
                asked = {"X-Root": directory, "X-Token": compare_streams.TOKEN}
                for path, headers in (
                    ("/file/other.json", asked),
                    ("/file/1.json", {"X-Root": directory}),
                    ("/file/1.json", {}),
                ):
                    connection.request("GET", path, headers=headers)
                    refused = connection.getresponse()
                    self.assertEqual((refused.status, refused.read()), (403, b""), path)
                self.assertIn(compare_streams.TOKEN, compare_streams.proxied(1))
                connection.request("GET", "/file/1.json", headers=asked)
                found = connection.getresponse()
                self.assertEqual(found.read(), body)
                self.assertEqual(found.getheader("Transfer-Encoding"), "chunked")
                self.assertEqual(found.getheader("Content-Type"), "application/json")
                connection.close()
        finally:
            for stop in cleanup:
                stop()


class Options(unittest.TestCase):
    def test_a_smoke_run_is_not_dedicated(self):
        main, said = modes["main"], io.StringIO()
        ran = mock.Mock(return_value=0)
        for mode, status in (("smoke", 3), ("full", 0)):
            words = ["compare-modes.py", "--matrix", mode, "--dedicated", "--out", "x"]
            with (
                mock.patch.object(sys, "argv", words),
                mock.patch.dict(main.__globals__, matrix=ran),
                contextlib.redirect_stderr(said),
            ):
                try:
                    found = main()
                except SystemExit as error:
                    found = error.code
            self.assertEqual(found, status, said.getvalue())
        self.assertIn("a smoke run gives no verdict", said.getvalue())
        ran.assert_called_once()

    def test_refuses_numbers_without_meaning(self):
        refused = [
            (option, value)
            for option in ("--seconds", "--warm", "--rate", "--link")
            for value in ("nan", "inf", "-inf", "1e999", "-1", "x")
        ]
        refused += [(option, "0") for option in ("--seconds", "--rate", "--link")]
        refused += [("--rounds", "1"), ("--rounds", "nan"), ("--clients", "0")]
        refused += [("--clients", "inf"), ("--order-seed", "nan")]
        accepted = [("--warm", "0"), ("--seconds", "0.1"), ("--rounds", "2"), ("--clients", "1")]
        main = modes["main"]
        for mode in (["--matrix", "full", "--out", "x"], [__file__]):
            for option, value in refused + accepted:
                # Both modes pin first: the end of what is checked here.
                pinned = mock.Mock(side_effect=InterruptedError)
                words = ["compare-modes.py", *mode, f"{option}={value}"]
                with (
                    self.subTest(words=words),
                    mock.patch.object(sys, "argv", words),
                    mock.patch.dict(main.__globals__, pin=pinned),
                    contextlib.redirect_stderr(io.StringIO()) as said,
                ):
                    if (option, value) in accepted:
                        self.assertRaises(InterruptedError, main)
                        continue
                    with self.assertRaises(SystemExit) as ended:
                        main()
                    self.assertEqual(ended.exception.code, 3)
                    self.assertIn(option, said.getvalue())


class TimedClient(unittest.TestCase):
    def test_uses_the_connection_of_the_dimension(self):
        made = []

        class Fake:
            def __init__(self, port):
                made.append(port)

            def get(self, path, accept):
                raise AssertionError("the response has a length")

        now = time.monotonic()
        with self.assertRaisesRegex(AssertionError, "has a length"):
            modes["client"](7, [("/x", None)], 0, now, now, now + 1, 0, connect=Fake)
        self.assertEqual(made, [7])


class Records(unittest.TestCase):
    def run_records(self, damage=lambda body: body, rounds=2):
        records = compare_streams.Records()

        def fetch(port, path, accept, reader):
            response = records.responses[path.rpartition("/")[2]]
            body = b"".join(records.lines)
            if accept == "gzip":
                body = gzip.compress(body)
            response["sent"] += [0.0] * len(records.lines)
            # Only gzip and identity have a decoder that every host has.
            reader.coding = "gzip" if accept == "gzip" else None
            reader.unpack = zlib.decompressobj(31).decompress if reader.coding else bytes
            reader.decoder = reader.unpack.__self__ if reader.coding else None
            reader.feed(damage(body) if reader.coding else body)

        return compare_streams.measure_records(0, records, AUTO, rounds, {"h2": fetch})

    def test_rows(self):
        rows = self.run_records()
        self.assertEqual([row["coding"] for row in rows], ["gzip", "br", "zstd", "identity"])
        for row in rows:
            self.assertEqual(len(row["first_record_ms"]), 2)
            self.assertEqual(len(row["inter_record_ms"]), 2 * (compare_streams.RECORDS - 1))
            self.assertEqual(len(row["record_latency_ms"]), 2 * compare_streams.RECORDS)

    def test_records_are_sent_without_delay(self):
        records = compare_streams.Records()
        records.open("k")
        records.responses["k"]["release"].release(compare_streams.RECORDS)
        options = []
        request = types.SimpleNamespace(
            argument="k",
            connection=types.SimpleNamespace(setsockopt=lambda *args: options.append(args)),
            start=lambda **kwargs: None,
            chunk=lambda data: None,
        )
        records(request)
        self.assertIn((socket.IPPROTO_TCP, socket.TCP_NODELAY, 1), options)

    def test_a_chunked_response_has_an_end(self):
        def answer(listener, data):
            peer, _ = listener.accept()
            with peer:
                peer.recv(4096)
                peer.sendall(data)

        head = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        for end, whole in ((b"0\r\n\r\n", True), (b"0\r\n", False)):
            records = compare_streams.Records()
            records.open("k")
            reader = compare_streams.Reader(records, "k", None)
            body = b"".join(records.lines)
            data = head + b"%x\r\n%b\r\n%b" % (len(body), body, end)
            with socket.create_server(("127.0.0.1", 0)) as listener:
                peer = threading.Thread(target=answer, args=(listener, data))
                peer.start()
                try:
                    port = listener.getsockname()[1]
                    if whole:
                        self.assertIsNone(compare_streams.h1_records(port, "/k", None, reader))
                        reader.check()
                    else:
                        with self.assertRaisesRegex(AssertionError, "truncated"):
                            compare_streams.h1_records(port, "/k", None, reader)
                finally:
                    peer.join()

    def test_missing_end_and_wrong_record(self):
        for why, damage in (
            ("has no end", lambda body: body[:-8]),
            ("goes on after its end", lambda body: body + b"x"),
            ("of 20 records", lambda body: body[: len(body) // 2]),
            ("differs", lambda body: gzip.compress(b"{}\n")),
        ):
            with self.subTest(why), self.assertRaisesRegex(AssertionError, why):
                self.run_records(damage)

    def test_worker_has_the_core_of_the_other_measurements(self):
        nginx = mock.Mock(port=1, **{"worker.return_value": 42})
        records_of = modes["records_of"]
        with (
            mock.patch.dict(records_of.__globals__, start_nginx=lambda *args: nginx),
            mock.patch.object(os, "sched_setaffinity") as pinned,
            mock.patch.object(compare_streams, "measure_records", return_value=["row"]) as run,
        ):
            run.side_effect = lambda *args: pinned.assert_called_once_with(42, {3}) or ["row"]
            self.assertEqual(records_of(argparse.Namespace(rounds=2, worker_cpu=3)), ["row"])
        nginx.stop.assert_called_once_with()

    def test_failed_records_make_the_run_invalid(self):
        def failed():
            raise AssertionError("record 0 differs")

        with contextlib.redirect_stderr(io.StringIO()):
            found = modes["add_records"](result(cell(rows())), failed)
        self.assertEqual((found["status"], found["cells"], found["verdicts"]), ("invalid", [], []))
        self.assertIn("record 0", found["error"])


if __name__ == "__main__":
    unittest.main()
