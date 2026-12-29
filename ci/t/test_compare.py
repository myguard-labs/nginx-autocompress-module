"""The verdicts and recommendations of "compare-modes.py --matrix". No server runs: the
figures are made up, and the run of the failed decoding has a measurement of its own."""

import argparse
import contextlib
import gzip
import io
import os
import runpy
import tempfile
import unittest
from pathlib import Path

import compare_matrix
import compare_verdict
from compare_verdict import BASELINE, FULL, QUIET

# compare-modes.py takes both from ci/run.sh; nothing here starts them.
os.environ.setdefault("NGINX_BIN", "nginx")
os.environ.setdefault("MODULE_SO", "module.so")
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
            "span the margin",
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
        cells = [
            cell(explore, load=load, split=split)
            if split == "explore"
            else cell(holdout, load=load, split=split)
            for split in ("explore", "holdout")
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

    def test_shared_runner_claims_only_the_size(self):
        self.assertEqual(self.found(rows(cpu=80), rows(cpu=80), runner="shared"), [])
        [item] = self.found(rows(size=900), rows(size=900), runner="shared")
        self.assertEqual(item["claim"], "smaller output; CPU time not established")
        self.assertIsNone(item["cpu_of_baseline"])


class FailedDecoding(unittest.TestCase):
    """A run of run_matrix() with a measurement that answers from the files."""

    def run_matrix(self, damage):
        def measure_one(root, directives, requests, scenario, number):
            path, accept = requests[0]
            body = gzip.compress((root / path[1:]).read_bytes() + damage)
            row = {
                **rows(rounds=1)[0],
                "ttlb": [0.002],
                "ttfb": [0.001],
            }
            for key in [f"{kind}{p}" for kind in ("ttfb", "ttlb") for p in (50, 95, 99)]:
                del row[key]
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
        selected = compare_matrix.SMOKE
        # A client that takes gzip, so that the coding of the answer is allowed.
        offers = compare_matrix.OFFERS["mixed"]
        saved = dict(offers)
        offers.clear()
        offers["gzip"] = 1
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

    def test_right_body_gives_verdicts(self):
        found = self.run_matrix(b"")
        self.assertEqual(found["status"], "ok", found["error"])
        self.assertEqual(len(found["verdicts"]), 2)
        self.assertEqual(len(found["cells"][0]["policies"][BASELINE]), 2)


if __name__ == "__main__":
    unittest.main()
