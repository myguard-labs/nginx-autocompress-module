#!/usr/bin/env python3
"""The verdict of compare_selector.py, its documents and its cost tables. No server."""

import contextlib
import functools
import io
import json
import os
import random
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

# The modules of the harness read them at import time; no server is started here.
os.environ.setdefault("NGINX_BIN", "nginx")
os.environ.setdefault("MODULE_SO", "module.so")

import adaptive_corpus
import compare_matrix
import compare_selector
import compare_verdict
from compare_selector import MEM, NO_GO, NONE, WIN
from compare_verdict import BURST, FULL, QUIET, RECOVERY

AUTO = compare_selector.DEFAULT
POLICIES = compare_selector.POLICIES
TOOLS = Path(__file__).resolve().parents[1] / "tools"
cost_table = runpy.run_path(str(TOOLS / "cost-table.py"))
measure_costs = runpy.run_path(str(TOOLS / "measure-costs.py"))

ROW = {
    "cpu": 100.0,
    "bytes": 1000.0,
    "peak": 1000.0,
    "ttlb50": 0.01,
    "ttlb95": 0.02,
    "ttlb99": 0.03,
    "link": 0.01,
    "rps": 1000.0,
    "fallbacks": 0.0,
    "busy": 1.0,
    "recovery_ms": 1000,
}
# The bytes of the sequence that halve nothing but count as a gain.
GAIN = 980


def result(module="current", *, size=1000, rounds=5, classes=("json",), edit=None, **inputs):
    """A result.json of one run. `edit(workload, load, policy, rows, sizes)` changes it."""
    found = {key: "same" for key in compare_selector.SAME}
    found.update(
        runner="dedicated",
        rate=100,
        cpu_model="one",
        dirty=False,
        module_sha256=module,
        commit=f"commit of {module}",
    )
    cells = []
    for name in classes:
        for load in compare_selector.LOADS:
            cell = {
                "workload": f"adaptive-{name}",
                "load": load,
                "split": "holdout",
                "size": dict.fromkeys(POLICIES, size),
                "policies": {p: [dict(ROW) for _ in range(rounds)] for p in POLICIES},
            }
            for policy in POLICIES:
                if edit:
                    edit(name, load, policy, cell["policies"][policy], cell["size"])
            cells.append(cell)
    return {
        "schema": compare_verdict.SCHEMA,
        "status": "ok",
        "error": None,
        "inputs": {**found, **inputs},
        "cells": cells,
    }


def judge(current=None, candidate=None):
    return compare_selector.judge(
        [current or result()], [candidate or result("candidate", size=GAIN)], check=lambda: None
    )


def change(load, policy=AUTO, **values):
    """An `edit` that sets these figures of one cell: a number, or one of each round."""

    def edit(_, found, name, rows, __):
        if (found, name) == (load, policy):
            for key, value in values.items():
                for at, row in enumerate(rows):
                    row[key] = value[at] if isinstance(value, list) else value

    return edit


class Verdict(unittest.TestCase):
    def of(self, candidate=None, current=None):
        return judge(current, candidate)["classes"]["json"]

    def candidate(self, load, policy=AUTO, **values):
        return self.of(result("candidate", size=GAIN, edit=change(load, policy, **values)))

    def lost(self, found, *words):
        self.assertEqual(found["verdict"], NO_GO, found)
        self.assertEqual(len(found["reasons"]), 1, found)
        for word in words:
            self.assertIn(word, found["reasons"][0])

    def test_win(self):
        found = judge()
        self.assertEqual(found["classes"]["json"]["verdict"], WIN, found)
        # A class that was not measured has no verdict.
        self.assertEqual(found["classes"]["html"]["verdict"], NONE)

    def test_no_gain(self):
        self.lost(self.of(result("candidate")), "nothing clearly better")
        self.lost(self.of(result("candidate", size=981)), "nothing clearly better")

    def test_bytes_gain_of_the_default_only(self):
        def smaller(_, __, policy, ___, sizes):
            if policy != AUTO:
                sizes[policy] = GAIN

        self.lost(self.of(result("candidate", edit=smaller)), "nothing clearly better")

    def test_cpu_gain(self):
        def cheaper(cpu, load=FULL):
            return self.of(result("candidate", edit=change(load, cpu=cpu)))

        self.assertEqual(cheaper(95.0)["verdict"], WIN)
        self.lost(cheaper(95.1), "nothing clearly better")
        self.lost(cheaper(50.0, QUIET), "nothing clearly better")
        # The gain is only clear if three quarters of the rounds are below the current.
        self.lost(cheaper([93.0, 93.0, 94.0, 101.0, 101.0]), "nothing clearly better")

    def test_limits(self):
        # load, the figure, the value at the limit, a value above it, the name in the reason
        cases = (
            (QUIET, "ttlb50", 0.0105, 0.01051, "latency_p50"),
            (QUIET, "ttlb95", 0.022, 0.02202, "latency_p95"),
            (QUIET, "ttlb99", 0.0345, 0.03453, "latency_p99"),
            (FULL, "ttlb99", 0.0345, 0.03453, "latency_p99"),
            (QUIET, "link", 0.0105, 0.01051, "link"),
            (FULL, "cpu", 105.0, 105.1, "cpu"),
            (FULL, "bytes", 1020.0, 1021.0, "bytes"),
            (FULL, "peak", 1050.0, 1051.0, "memory"),
            (FULL, "rps", 1000 / 1.05, 1000 / 1.051, "rps"),
            (MEM, "rps", 1000 / 1.05, 1000 / 1.051, "rps"),
            (FULL, "fallbacks", 0.01, 0.0101, "fallbacks"),
            (BURST, "fallbacks", 0.01, 0.0101, "fallbacks"),
            (MEM, "fallbacks", 0.01, 0.0101, "fallbacks"),
            (RECOVERY, "recovery_ms", 1200, 1201, "recovery"),
        )
        for load, key, at, above, metric in cases:
            with self.subTest(load=load, figure=key):
                found = self.candidate(load, **{key: at})
                self.assertEqual(found["verdict"], WIN, found)
                self.lost(self.candidate(load, **{key: above}), f"{load} {AUTO}: {metric} ")

    def test_limits_of_the_other_policies(self):
        for policy in POLICIES[1:]:
            self.lost(self.candidate(FULL, policy, cpu=106.0), f"{FULL} {policy}: cpu ")

    def test_sequence_size(self):
        def larger(bytes_):
            def edit(_, load, policy, __, sizes):
                if (load, policy) == (QUIET, "auto-faster"):
                    sizes[policy] = bytes_

            return self.of(result("candidate", size=GAIN, edit=edit))

        self.assertEqual(larger(1020)["verdict"], WIN)
        self.lost(larger(1021), "auto-faster: bytes of the sequence")

    def test_recovery(self):
        # For a long recovery the slack is a tenth of it.
        def late(ms):
            return self.of(
                result("candidate", size=GAIN, edit=change(RECOVERY, recovery_ms=ms)),
                result(edit=change(RECOVERY, recovery_ms=5000)),
            )

        self.assertEqual(late(5500)["verdict"], WIN)
        self.lost(late(5501), "recovery")
        self.lost(late(None), "no recovery of the candidate")
        # One round of five without a recovery is not a loss, three are.
        some = [1000, 1000, 1000, 1000, None]
        self.assertEqual(self.candidate(RECOVERY, recovery_ms=some)["verdict"], WIN)
        most = [1000, 1000, None, None, None]
        self.lost(self.candidate(RECOVERY, recovery_ms=most), "no recovery of the candidate")
        found = self.of(current=result(edit=change(RECOVERY, recovery_ms=None)))
        self.assertEqual(found["verdict"], NONE, found)
        self.assertIn("no recovery of the current", found["reasons"][0])

    def test_recovery_cell_has_to_be_quiet(self):
        """A recovery on a slow or noisy server gives no verdict, as a quiet one does."""
        spread = [0.004, 0.006, 0.01, 0.015, 0.02]
        for why, values in (("requests/s", {"rps": 10.0}), ("rounds spread", {"link": spread})):
            with self.subTest(why):
                edit = change(RECOVERY, **values)
                found = self.of(result("candidate", size=GAIN, edit=edit), result(edit=edit))
                self.assertEqual(found["verdict"], NONE, found)
                self.assertEqual(len(found["reasons"]), 1, found)
                self.assertIn(f"{RECOVERY} {AUTO}: ", found["reasons"][0])
                self.assertIn(why, found["reasons"][0])
        self.assertEqual(self.candidate(RECOVERY, rps=90.0)["verdict"], WIN)

    def test_noisy(self):
        found = self.candidate(FULL, cpu=[90.0, 95.0, 105.0, 115.0, 120.0])
        self.assertEqual(found["verdict"], NONE, found)
        self.assertEqual(found["reasons"], [f"{FULL} {AUTO}: cpu noisy around 1.05"])

    def test_skipped_cell_never_wins(self):
        """A cell that of_class cannot judge takes the win away, whatever else is gained."""

        def better(**inputs):
            return result("candidate", size=500, **inputs)

        spread = [700.0, 800.0, 1000.0, 1200.0, 1300.0]
        cases = {
            "busy": change(FULL, busy=0.89),
            "requests/s": change(QUIET, rps=89.0),
            "noise: the rounds spread": change(MEM, rps=spread),
            "not the same rounds": lambda _, load, p, rows, __: (
                rows.pop() if (load, p) == (BURST, AUTO) else None
            ),
        }
        for why, edit in cases.items():
            with self.subTest(why):
                found = self.of(better(edit=edit))
                self.assertEqual(found["verdict"], NONE, found)
                self.assertIn(why, found["reasons"][0])
                self.assertTrue(found["gains"])
        shared = judge(result(runner="shared"), better(runner="shared"))["classes"]["json"]
        self.assertEqual(shared["verdict"], NONE)
        few = judge(result(rounds=4), better(rounds=4))["classes"]["json"]
        self.assertEqual(few["verdict"], NONE)
        self.assertIn("too few rounds", few["reasons"][0])
        for gone in ("cell", "policy"):
            with self.subTest(gone):
                candidate = better()
                if gone == "cell":
                    del candidate["cells"][0]
                else:
                    del candidate["cells"][0]["policies"]["auto-smaller"]
                found = self.of(candidate)
                self.assertEqual(found["verdict"], NONE, found)
                self.assertIn("not measured", found["reasons"][0])

    def test_loss_beside_a_skipped_cell(self):
        def edit(*arguments):
            change(FULL, busy=0.5)(*arguments)
            change(QUIET, cpu=200.0)(*arguments)

        found = self.of(result("candidate", size=GAIN, edit=edit))
        self.assertEqual(found["verdict"], NO_GO, found)

    def test_rounds_are_joined(self):
        found = compare_selector.judge(
            [result(rounds=3), result(rounds=2)],
            [result("candidate", size=GAIN, rounds=3), result("candidate", size=GAIN, rounds=2)],
            check=lambda: None,
        )
        self.assertEqual(found["classes"]["json"]["verdict"], WIN, found)

    def test_runs_that_differ_in_size_give_no_verdict(self):
        # Whichever run comes last, its size must not stand for the other one.
        for side in ("current", "candidate"):
            for sizes in ((1000, GAIN), (GAIN, 1000)):
                with self.subTest(side=side, sizes=sizes):
                    runs = {
                        "current": [result(rounds=5)],
                        "candidate": [result("candidate", size=GAIN, rounds=5)],
                    }
                    module = "current" if side == "current" else "candidate"
                    runs[side] = [
                        result(module, size=sizes[0], rounds=3),
                        result(module, size=sizes[1], rounds=2),
                    ]
                    other = "candidate" if side == "current" else "current"
                    runs[other] = [result(other, size=GAIN if other == "candidate" else 1000)]
                    found = compare_selector.judge(
                        runs["current"], runs["candidate"], check=lambda: None
                    )["classes"]["json"]
                    self.assertEqual(found["verdict"], NONE, found)
                    self.assertIn("differ in bytes of the sequence", found["reasons"][0])


class Refusals(unittest.TestCase):
    def refused(self, words, current, candidate):
        with self.assertRaisesRegex(compare_selector.Refused, words):
            compare_selector.judge(current, candidate, check=lambda: None)

    def test_refused(self):
        good, other = result(), result("candidate")
        self.refused("same module", [good], [result()])
        self.refused("no current run", [], [other])
        self.refused("of changed files", [good], [result("candidate", dirty=True)])
        self.refused("of changed files", [result(dirty=None)], [other])
        self.refused("sides differ in kernel", [good], [result("candidate", kernel="new")])
        self.refused("runs differ in seconds", [good, result(seconds=1)], [other])
        self.refused("runs differ in module_sha256", [good, result("third")], [other])
        self.refused("runs differ in commit", [good, result(commit="other")], [other])
        # The same result again, as the same object or as a second reading of its file.
        again = json.loads(json.dumps(good))
        self.refused("current run is given more than once", [good, good], [other])
        self.refused("current run is given more than once", [good, again], [other])
        self.refused("candidate run is given more than once", [good], [other, other])
        self.refused("not valid", [{**good, "status": "failed"}], [other])
        self.refused("not valid", [{**good, "schema": "other"}], [other])
        explore = result()
        explore["cells"][0]["split"] = "explore"
        self.refused("held-out", [explore], [other])
        self.refused("a figure of cpu is 0", [result(edit=change(FULL, cpu=0))], [other])

    def test_overlapping_documents(self):
        def made(split, name):
            return b"x" * 200 + f"{split}/{name}".encode()

        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            manifest.write_text(json.dumps(adaptive_corpus.hashes(made)), encoding="ascii")
            check = functools.partial(adaptive_corpus.check, made, manifest)
            with self.assertRaisesRegex(ValueError, "overlap"):
                compare_selector.judge([result()], [result("candidate")], check=check)
            manifest.write_text("{}", encoding="ascii")
            with self.assertRaisesRegex(ValueError, "not the documents"):
                check()


class Hosts(unittest.TestCase):
    def host(self, cpu, candidate_size=GAIN, modules=("current", "candidate"), **inputs):
        """The verdict of one host, both sides run by one checkout of the harness."""
        current, candidate = modules
        inputs.update(cpu_model=cpu, commit="harness")
        sides = [result(current), result(candidate, size=candidate_size)]
        # Not as arguments of result(): "rounds" there is how many rounds the cells have.
        for side in sides:
            side["inputs"].update(inputs)
        return judge(*sides)

    def test_other_modules(self):
        win = self.host("one")
        for key, modules in (
            ("candidate", ("current", "third")),
            ("current", ("third", "candidate")),
            ("current", ("candidate", "current")),
        ):
            with self.subTest(modules=modules):
                other = self.host("two", modules=modules)
                with self.assertRaisesRegex(compare_selector.Refused, f"differ in {key}"):
                    compare_selector.join([win, other])

    def test_other_inputs(self):
        win = self.host("one")
        of_host = compare_selector.OF_HOST
        for key in compare_selector.SAME:
            # "runner" and "rate" decide the verdict of a host, but still have to be equal.
            other = self.host("two", **{key: "shared" if key == "runner" else 90})
            with self.subTest(key):
                if key in of_host:
                    self.assertEqual(compare_selector.join([win, other])["classes"]["json"], WIN)
                else:
                    with self.assertRaisesRegex(compare_selector.Refused, f"differ in {key}$"):
                        compare_selector.join([win, other])
        self.assertEqual(
            set(of_host),
            {"cpu_model", "cpu_quota", "cpus", "governor", "kernel", "rustc", "worker_cpu"},
        )

    def test_join(self):
        win, other = self.host("one"), self.host("two")
        self.assertEqual(compare_selector.join([win, other])["classes"]["json"], WIN)
        self.assertEqual(compare_selector.join([win, other])["classes"]["html"], NONE)
        lost = self.host("two", 1000)
        self.assertEqual(compare_selector.join([win, lost])["classes"]["json"], NO_GO)
        unsure = json.loads(json.dumps(other))
        unsure["classes"]["json"]["verdict"] = NONE
        self.assertEqual(compare_selector.join([win, unsure])["classes"]["json"], NONE)
        unsure["cpu_model"] = "one"
        self.assertEqual(compare_selector.join([lost, unsure])["classes"]["json"], NO_GO)

    def test_refused(self):
        win, other = self.host("one"), self.host("two")
        for hosts in ([win], [win, win], [win, other, self.host("three")]):
            with self.assertRaisesRegex(compare_selector.Refused, "two different"):
                compare_selector.join(hosts)
        for key, value in (
            ("limits", {}),
            ("current", {"commit": "x", "module_sha256": "x"}),
            ("candidate", {"commit": "x", "module_sha256": "x"}),
        ):
            with self.assertRaisesRegex(compare_selector.Refused, f"differ in {key}"):
                compare_selector.join([win, {**other, key: value}])
        with self.assertRaisesRegex(compare_selector.Refused, "not the verdict"):
            compare_selector.join([win, {**other, "schema": "other"}])


class Matrix(unittest.TestCase):
    def test_dimensions(self):
        sizes = compare_matrix.DIMENSIONS["sizes"]["workloads"]
        self.assertFalse(set(sizes) & set(compare_matrix.ADAPTIVE))
        adaptive = compare_matrix.DIMENSIONS["adaptive"]
        self.assertEqual(adaptive["splits"], ["holdout"])
        self.assertEqual(adaptive["policies"], list(POLICIES))
        self.assertEqual(adaptive["workloads"], [f"adaptive-{n}" for n in compare_selector.CLASSES])
        loads = [load for unit in adaptive["loads"].values() for load in unit]
        self.assertEqual(sorted(loads), sorted(compare_selector.LOADS))

    def test_fixed_documents(self):
        for kind, names in compare_matrix.DOCUMENTS.items():
            body = compare_matrix.sliced(kind, 4096, random.Random(1))
            self.assertEqual(len(body), 4096)
            self.assertTrue(
                any(body in adaptive_corpus.document("holdout", name) for name in names)
            )

    def test_corpus_takes_them(self):
        def made(*_):
            raise AssertionError("not the fixed documents")

        with tempfile.TemporaryDirectory() as directory:
            compare_matrix.corpus(Path(directory), "adaptive-jscss", "holdout", made)
            bodies = [path.read_bytes() for path in Path(directory).glob("*.css")]
        self.assertEqual(len(bodies), len(compare_matrix.SIZES))
        for body in bodies:
            self.assertIn(body, adaptive_corpus.document("holdout", "site.css"))


class CostTable(unittest.TestCase):
    HEAD = "# date: today\n# cpu: some CPU\n"

    def show(self, columns, kinds, arguments=()):
        rows = [f"{columns}coding,level,size,known,file,us,out\n"]
        for at, kind in enumerate(kinds):
            for size, known in cost_table["CLASSES"]:
                prefix = f"{kind}," if columns else ""
                rows.append(f"{prefix}gzip,1,{size},{known},a,{at + 1},{100 + at}\n")
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "costs.csv"
            data.write_text(self.HEAD + "".join(rows), encoding="ascii")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cost_table["main"](["--data", str(data), *arguments])
        return out.getvalue()

    def test_without_classes(self):
        found = self.show("", [None])
        self.assertIn("cost(Gzip, 1, [1000, ", found)
        self.assertIn("cost(Deflate, 1, [1000, ", found)
        self.assertNotIn("// class", found)
        with self.assertRaisesRegex(SystemExit, "no measurement of class json"):
            self.show("", [None], ("--class", "json"))

    def test_with_classes(self):
        found = self.show("class,", ["json", "html"])
        self.assertLess(found.index("// class html"), found.index("// class json"))
        self.assertIn("cost(Gzip, 1, [2000, ", found)
        one = self.show("class,", ["json", "html"], ("--class", "html"))
        self.assertNotIn("class json", one)
        self.assertNotIn("[1000, ", one)
        with self.assertRaisesRegex(SystemExit, "no measurement of class jscss"):
            self.show("class,", ["json"], ("--class", "jscss"))

    def test_held_out(self):
        with mock.patch.object(self, "HEAD", self.HEAD + "# split: train\n"):
            self.assertIn("cost(Gzip, 1, ", self.show("", [None]))
        with mock.patch.object(self, "HEAD", self.HEAD + "# split: holdout\n"):
            for columns, kinds in (("", [None]), ("class,", ["json"])):
                with self.assertRaisesRegex(SystemExit, "no table from the split holdout"):
                    self.show(columns, kinds)

    def test_trial_and_usage(self):
        self.assertNotIn("TRIAL", self.show("", [None]))
        with mock.patch.object(self, "HEAD", self.HEAD + "# trial: yes\n"):
            self.assertIn("TRIAL", self.show("", [None]))
        with self.assertRaises(SystemExit):
            self.show("", [None], ("--kind", "json"))


class MeasureCosts(unittest.TestCase):
    """The command line of measure-costs.py; nothing is built or measured."""

    def refused(self, *arguments):
        def build():
            raise AssertionError("built before the arguments were checked")

        main = measure_costs["main"]
        argv = ["measure-costs.py", "--out", "unused", *arguments]
        errors = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.dict(main.__globals__, build=build),
            contextlib.redirect_stderr(errors),
            self.assertRaises(SystemExit) as exit_,
        ):
            main()
        self.assertEqual(exit_.exception.code, 2)
        return errors.getvalue()

    def test_no_held_out_measurement(self):
        self.assertIn("--split", self.refused("--split", "holdout"))
        found = measure_costs["header"](
            0, False, dict.fromkeys(("date", "model", "libraries", "commit", "kernel", "rustc"), "")
        )
        self.assertIn("\n# split: train\n", found)

    def test_cpu(self):
        cpu = max(os.sched_getaffinity(0)) + 1
        self.assertIn(f"--cpu {cpu}: not a CPU", self.refused("--cpu", str(cpu)))

    def test_local_changes(self):
        """The commit alone would not say what was measured."""
        checkout = measure_costs["checkout"]
        # Not those of a git hook that runs this test, nor the settings of the user.
        clean = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        clean |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.dict(os.environ, clean, clear=True),
        ):
            root = Path(directory)

            def git(*arguments):
                command = ["git", "-C", root, "-c", "user.name=t", "-c", "user.email=t@example.com"]
                return subprocess.run(
                    [*command, *arguments], check=True, capture_output=True, text=True
                ).stdout.strip()

            git("init", "--quiet")
            (root / "tracked").write_text("1", encoding="ascii")
            git("add", "tracked")
            git("commit", "--quiet", "--message", "first")
            commit = git("rev-parse", "HEAD")
            (root / "untracked").write_text("1", encoding="ascii")
            self.assertEqual(checkout(root), commit)
            with mock.patch.dict(os.environ, {"GIT_INDEX_FILE": str(root / "other-index")}):
                self.assertEqual(checkout(root), commit, "the index of a git hook")
            (root / "tracked").write_text("2", encoding="ascii")
            self.assertEqual(checkout(root), f"{commit}, with local changes")
            git("add", "tracked")
            self.assertEqual(checkout(root), f"{commit}, with local changes")

    def test_failure_of_a_process(self):
        """For example of preexec_fn: an error message and no traceback."""
        argv = ["measure-costs.py", "--out", "unused"]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch("subprocess.run", side_effect=subprocess.SubprocessError("preexec")),
            self.assertRaisesRegex(SystemExit, "error: preexec"),
        ):
            runpy.run_path(str(TOOLS / "measure-costs.py"), run_name="__main__")

    def test_failure_of_the_table(self):
        """The message says why cost-table.py refused the measurements, here none at all."""
        main = measure_costs["main"]
        known = dict.fromkeys(("date", "model", "libraries", "commit", "kernel", "rustc"), "")
        with tempfile.TemporaryDirectory() as out:
            argv = ["measure-costs.py", "--out", out, "--cpu", str(min(os.sched_getaffinity(0)))]
            with (
                mock.patch.object(sys, "argv", argv),
                mock.patch.dict(main.__globals__, build=lambda: "true", facts=lambda: known),
                self.assertRaisesRegex(ValueError, "costs.csv: error: no measurement of class"),
            ):
                main()


if __name__ == "__main__":
    unittest.main()
