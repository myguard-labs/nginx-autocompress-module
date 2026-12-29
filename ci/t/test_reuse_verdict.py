"""The verdict on keeping compressed responses, from made-up figures. No server."""

import copy
import unittest

from reuse_verdict import (
    ARMS,
    BASELINE,
    CEILING,
    CHURN,
    COLD,
    CRITERIA,
    FULL,
    GO,
    NATIVE_ONLY,
    NEEDED,
    NO_GO,
    NONE,
    PRIVATE,
    QUIET,
    REUSE,
    WARM,
    cutoff,
    judge,
)

# Every criterion holds in it, for both servers that keep compressed bytes.
ROW = {
    "cpu_us": 100.0,
    "p95_ms": 1.0,
    "p99_ms": 2.0,
    "bytes": 1000,
    "encodes": 1.0,
    "reused": 0.0,
    "kept_bytes": 0,
    "rss_mib": 20.0,
    "busy": 1.0,
    "wrong": 0,
}
KEEPS = {"encodes": 0.01, "reused": 0.99, "kept_bytes": 2000}


def cell(name, workload, load, cpu, **more):
    arms = {arm: [dict(ROW) for _ in range(5)] for arm in ARMS}
    for arm in (REUSE, CEILING):
        arms[arm] = [{**ROW, **KEEPS, "cpu_us": cpu, **more} for _ in range(5)]
    return {"name": name, "workload": workload, "load": load, "arms": arms}


def good():
    return {
        "dedicated": True,
        "identity_bytes": 10_000,
        "cells": [
            cell("warm-quiet", WARM, QUIET, 50.0),
            cell("warm-full", WARM, FULL, 50.0),
            cell("cold-quiet", COLD, QUIET, 110.0),
            cell("private-credentials", PRIVATE, FULL, 100.0),
            cell("private-anonymous", PRIVATE, FULL, 100.0),
            cell("churn-100", CHURN, FULL, 60.0, reused=0.9),
            cell("churn-20", CHURN, FULL, 90.0, reused=0.5),
            cell("churn-5", CHURN, FULL, 120.0, reused=0.2),
        ],
    }


def changed(index, arm, **figures):
    result = good()
    for row in result["cells"][index]["arms"][arm]:
        row.update(figures)
    return result


class Verdict(unittest.TestCase):
    def test_go_when_every_criterion_holds(self):
        found = judge(good())
        self.assertEqual((found["verdict"], found["reasons"]), (GO, []))
        names = {row["name"].split(",")[0] for row in found["checks"][REUSE]}
        self.assertEqual(names, set(CRITERIA))

    def test_each_criterion_alone_stops_the_go(self):
        limits = {
            "cpu": (1, {"cpu_us": 71.0}),
            "p95": (0, {"p95_ms": 1.06}),
            "p99": (0, {"p99_ms": 2.21}),
            "cold_p95": (2, {"p95_ms": 1.26}),
            "private_cpu": (3, {"cpu_us": 106.0}),
            "bytes": (0, {"bytes": 1021}),
            "encodes": (0, {"encodes": 0.06}),
            "kept": (0, {"kept_bytes": 5001}),
            "rss_mib": (0, {"rss_mib": 36.1}),
            "cutoff": (6, {"cpu_us": 130.0}),
        }
        self.assertEqual(set(limits), set(CRITERIA))
        for name, (index, figures) in limits.items():
            with self.subTest(name):
                found = judge(changed(index, REUSE, **figures))
                self.assertEqual(found["verdict"], NATIVE_ONLY)
                self.assertEqual({reason.split(",")[0] for reason in found["reasons"]}, {name})

    def test_a_figure_at_its_limit_holds(self):
        for figures in ({"cpu_us": 70.0}, {"p95_ms": 1.05}, {"bytes": 1020}, {"rss_mib": 36.0}):
            with self.subTest(figures):
                self.assertEqual(judge(changed(0, REUSE, **figures))["verdict"], GO)

    def test_no_go_when_the_ceiling_fails_too(self):
        result = changed(1, REUSE, cpu_us=90.0)
        for row in result["cells"][1]["arms"][CEILING]:
            row["cpu_us"] = 80.0
        self.assertEqual(judge(result)["verdict"], NO_GO)

    def test_one_wrong_response_is_a_no_go_on_any_host(self):
        result = good()
        result["dedicated"] = False
        result["cells"][3]["arms"][REUSE][2]["wrong"] = 1
        found = judge(result)
        self.assertEqual((found["verdict"], found["reasons"]), (NO_GO, ["1 wrong responses"]))

    def test_no_verdict_from_figures_that_are_not_good_enough(self):
        shared = good()
        shared["dedicated"] = False
        short = good()
        short["cells"][0]["arms"][REUSE].pop()
        idle = changed(1, REUSE, busy=0.89)
        uneven = good()
        for row, cpu in zip(uneven["cells"][1]["arms"][REUSE], (30, 40, 50, 60, 70), strict=True):
            row["cpu_us"] = float(cpu)
        baseline = good()
        baseline["cells"][0]["arms"][BASELINE][0]["wrong"] = 1
        for result, reason in (
            (shared, "dedicated"),
            (short, "4 rounds"),
            (idle, "busy"),
            (uneven, "spread"),
            (baseline, "compared with"),
        ):
            with self.subTest(reason):
                found = judge(result)
                self.assertEqual(found["verdict"], NONE)
                self.assertEqual(len(found["reasons"]), 1)
                self.assertIn(reason, found["reasons"][0])

    def test_no_verdict_without_each_cell_that_has_a_criterion(self):
        self.assertEqual([cell["name"] for cell in good()["cells"]], list(NEEDED))
        for index, name in enumerate(NEEDED):
            with self.subTest(name):
                result = good()
                del result["cells"][index]
                found = judge(result)
                self.assertEqual((found["verdict"], found["reasons"]), (NONE, [f"no cell {name}"]))

    def test_cutoff_is_on_the_line_between_two_cells(self):
        # 0.9 at half, 1.2 at a fifth: even at 0.4.
        self.assertAlmostEqual(cutoff(good(), REUSE), 0.4)
        never = copy.deepcopy(good())
        for index in (1, 5, 6, 7):
            for row in never["cells"][index]["arms"][REUSE]:
                row["cpu_us"] = 101.0
        self.assertIsNone(cutoff(never, REUSE))


if __name__ == "__main__":
    unittest.main()
