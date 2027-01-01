"""tools/offline-replay.py with the selector of this checkout. Needs rustc, no nginx."""

import contextlib
import importlib.util
import io
import json
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import compare_matrix
import compare_verdict

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools" / "offline-replay.py"

spec = importlib.util.spec_from_file_location("offline_replay", TOOL)
assert spec and spec.loader
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)

ALL = ["zstd", "br", "gzip", "deflate"]
SECRET = "https://secret.example/private?user=1"


def bucket(mime="html", size=64000, codings=ALL, step=1, count=10):
    return {"mime": mime, "size": size, "codings": codings, "step": step, "count": count}


def buckets(*rows):
    return {"schema": replay.BUCKET_SCHEMA, "buckets": list(rows)}


def config(baseline=None, **canaries):
    return {"schema": replay.CONFIG_SCHEMA, "baseline": baseline or {}, "canaries": canaries}


# The choices of the table in docs/README.md, "The automatic choice".
KNOWN = [
    bucket(step=0, count=1),
    bucket(step=1, count=10),
    bucket(step=5, count=100),
    bucket(size=1000, step=0, count=1000),
    bucket(codings=["gzip"], step=3, count=1),
]
PICKS = ["zstd 6", "zstd 4", "zstd 1", "br 5", "gzip 2"]
GZIP_ONLY = ["gzip 6", "gzip 4", "gzip 1", "gzip 6", "gzip 2"]


class Replay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix="offline-replay-test-")
        cls.addClassCleanup(cls.directory.cleanup)
        cls.root = Path(cls.directory.name)
        cls.helper = replay.build_helper(cls.root)

    def cli(self, configs, found, *more, helper=None):
        paths = []
        for name, value in (("config.json", configs), ("buckets.json", found)):
            path = self.root / name
            path.write_text(value if isinstance(value, str) else json.dumps(value))
            paths.append(path)
        command = [sys.executable, TOOL, *paths, "--helper", helper or self.helper, *more]
        return subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)

    def report(self, configs, found, *more, helper=None):
        done = self.cli(configs, found, "--json", *more, helper=helper)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def picks(self, rows, helper=None):
        """The choice of each bucket, read from a canary that offers no coding."""
        nothing = {"autocompress_codings": "all -zstd -br -gzip -deflate"}
        found = []
        for row in rows:
            report = self.report(config(none=nothing), buckets(row), helper=helper)
            changes = report["model_estimate"]["none"]["changes"]
            found.append(changes[0]["from"] if changes else "plain")
        return found

    def test_the_selector_gives_the_known_choices(self):
        self.assertEqual(self.picks(KNOWN), PICKS)

    def test_an_unchanged_configuration_has_no_difference(self):
        same = {"autocompress_codings": "zstd br gzip deflate", "gzip_min_length": 256}
        report = self.report(
            config(omitted={}, spelled=same | {"autocompress_prefer": "balanced"}),
            buckets(*KNOWN),
        )
        for found in report["model_estimate"].values():
            self.assertEqual((found["changes"], found["changed"]), ([], 0))
            self.assertEqual(found["responses"], 1112)
            self.assertEqual(found["baseline"], found["canary"])
        text = self.cli(config(omitted={}), buckets(*KNOWN)).stdout
        self.assertIn("no difference over 1112 responses", text)
        self.assertNotIn("->", text)

    def test_a_changed_configuration_reports_the_switches(self):
        report = self.report(
            config(gzip={"autocompress_codings": "gzip"}, same={}), buckets(*KNOWN)
        )
        found = report["model_estimate"]["gzip"]
        switches = [(c["from"], c["to"], c["count"]) for c in found["changes"]]
        # The last bucket takes gzip only, so it does not change.
        expected = zip(PICKS[:4], GZIP_ONLY[:4], (1, 10, 100, 1000), strict=True)
        self.assertEqual(switches, list(expected))
        self.assertEqual((found["changed"], found["responses"]), (1111, 1112))
        self.assertEqual(report["model_estimate"]["same"]["changes"], [])

    def test_the_estimate_is_the_cost_table_scaled_to_the_bucket(self):
        # zstd 4 and gzip 4 of the 64 KiB class in src/choose.rs: 98001 ns and 10833 bytes,
        # 275050 ns and 10291 bytes.
        report = self.report(
            config(gzip={"autocompress_codings": "gzip"}), buckets(bucket(size=32769))
        )
        found = report["model_estimate"]["gzip"]
        scale = 32769 / 65536 * 10
        self.assertAlmostEqual(found["baseline"]["cpu_ms"], 98001 * scale / 1e6)
        self.assertAlmostEqual(found["canary"]["cpu_ms"], 275050 * scale / 1e6)
        self.assertAlmostEqual(found["baseline"]["bytes"], 10833 * scale)
        self.assertAlmostEqual(found["changes"][0]["bytes_delta"], (10291 - 10833) * scale)

    def test_a_body_of_unknown_length_and_the_reasons_for_a_plain_one(self):
        rows = [
            bucket(size="unknown", count=1),
            bucket(size=255, count=1),
            bucket(size=256, count=1),
            bucket(mime="image", count=1),
            bucket(codings=[], count=1),
        ]
        unknown, short, long, image, none = self.picks(rows)
        self.assertEqual((short, image, none), ("plain", "plain", "plain"))
        self.assertNotIn("plain", (unknown, long))
        report = self.report(config(low={"gzip_min_length": 0}), buckets(rows[1]))
        self.assertEqual(report["model_estimate"]["low"]["changes"][0]["from"], "plain")

    def test_a_changed_table_changes_the_answer(self):
        """The negative control: the same replay with another cost table picks otherwise."""
        tree = self.root / "tree"
        for part in ("src/accept.rs", "src/choose.rs", "src/types.rs"):
            (tree / part).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / part, tree / part)
        source = "ci/unit/examples/replay-choose.rs"
        (tree / source).parent.mkdir(parents=True)
        shutil.copy(ROOT / source, tree / source)
        table = (tree / "src/choose.rs").read_text()
        # zstd 4 now takes a thousand times the CPU time.
        changed, count = re.subn(
            r"(cost\(Zstd, 4, \[)([^\]]*)",
            lambda row: row[1] + ", ".join(f"{int(n)}000" for n in row[2].split(",")),
            table,
        )
        self.assertEqual(count, 1)
        (tree / "src/choose.rs").write_text(changed)
        helper = self.root / "changed"
        command = ["rustc", "--edition", "2024", "-o", helper, tree / source]
        subprocess.run(command, check=True, timeout=600)
        picks = self.picks(KNOWN, helper=helper)
        self.assertNotEqual(picks, PICKS)
        self.assertNotIn("zstd 4", picks)

    def measurement(self, **more):
        names = ("auto-balanced", "auto-gzip", "gzip1")
        row = {"auto-balanced": (100, 1000), "auto-gzip": (200, 900), "gzip1": (1, 1)}
        cells = [
            {
                "workload": workload,
                "split": "explore",
                "load": "quiet",
                "policies": {
                    name: [{"cpu": row[name][0] + n, "bytes": row[name][1]} for n in (0, 4, 1)]
                    for name in names
                },
            }
            for workload in ("html", "json")
        ]
        policies = {name: {"directives": compare_matrix.POLICIES[name]} for name in names}
        return {
            "schema": compare_verdict.SCHEMA,
            "status": "ok",
            "inputs": {"policies": policies},
            "cells": cells,
        } | more

    def test_measured_figures_have_their_own_label(self):
        path = self.root / "result.json"
        path.write_text(json.dumps(self.measurement()))
        configs = config(
            gzip={"autocompress_codings": "gzip"}, small={"autocompress_prefer": "smaller"}
        )
        report = self.report(configs, buckets(bucket()), "--measured", path)
        found = report["measured"]["gzip"]
        self.assertEqual(found["policies"], ["auto-balanced", "auto-gzip"])
        cells = [(c["workload"], c["baseline"], c["canary"]) for c in found["cells"]]
        cpu = statistics.median((100, 104, 101))
        self.assertEqual(
            cells, [("html", {"cpu": cpu, "bytes": 1000}, {"cpu": cpu + 100, "bytes": 900})]
        )
        self.assertIn("missing", report["measured"]["small"])
        self.assertNotIn("cells", report["model_estimate"]["gzip"])
        text = self.cli(configs, buckets(bucket()), "--measured", path).stdout
        gzip, small = text.split("canary small")
        self.assertIn("MODEL ESTIMATE", gzip.split("MEASURED")[0])
        self.assertIn("CPU 101.0 -> 201.0 us, bytes 1000 -> 900", gzip.split("MEASURED")[1])
        self.assertIn("MEASURED: none", small)
        # Without a measurement nothing is called measured.
        self.assertNotIn("MEASURED", self.cli(configs, buckets(bucket())).stdout)
        for wrong in ({"status": "invalid"}, {"schema": "other"}, {"cells": [{}]}):
            path.write_text(json.dumps(self.measurement(**wrong)))
            done = self.cli(configs, buckets(bucket()), "--measured", path)
            self.assertEqual((done.returncode, done.stdout), (2, ""), wrong)

    def test_the_workloads_of_the_adaptive_dimension_count(self):
        found = self.measurement()
        for cell in found["cells"]:
            cell["workload"] = f"adaptive-{cell['workload']}"
        done = self.measured_from(
            json.dumps(found), config(gzip={"autocompress_codings": "gzip"}), "--json"
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        measured = json.loads(done.stdout)["measured"]["gzip"]
        cells = [cell["workload"] for cell in measured.get("cells", [])]
        self.assertEqual(cells, ["adaptive-html"], measured)
        for name, (types, _, _) in compare_matrix.ADAPTIVE.items():
            self.assertEqual(set(replay.WORKLOADS.get(name, ())), set(types), name)

    def test_every_workload_of_the_matrix_counts(self):
        stands_for = {"png": "image", "txt": "text"}
        for name, (types, _, _) in compare_matrix.WORKLOADS.items():
            expected = {stands_for.get(kind, kind) for kind in types}
            self.assertEqual(set(replay.WORKLOADS.get(name, ())), expected, name)

    def test_a_workload_that_is_left_out_is_named(self):
        configs = config(gzip={"autocompress_codings": "gzip"})
        found = self.measurement()
        done = self.measured_from(json.dumps(found), configs)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("left out", done.stdout)
        found["cells"][0]["workload"] = "xml-new"
        found["cells"][1]["workload"] = "json-gzip"
        done = self.measured_from(json.dumps(found), configs)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("are left out: xml-new\n", done.stdout)
        # A workload of the table for another MIME class is not one of them.
        self.assertNotIn("json-gzip", done.stdout)

    def test_the_coding_specific_workloads_count_as_json(self):
        configs = config(gzip={"autocompress_codings": "gzip"})
        for name in ("json-gzip", "json-br-gzip", "json-zstd-gzip", "json-dcz"):
            with self.subTest(name):
                found = self.measurement()
                found["cells"][1]["workload"] = name
                path = self.root / "result.json"
                path.write_text(json.dumps(found))
                done = self.cli(configs, buckets(bucket("json")), "--measured", path, "--json")
                self.assertEqual(done.returncode, 0, done.stderr)
                measured = json.loads(done.stdout)["measured"]["gzip"]
                cells = [cell["workload"] for cell in measured.get("cells", [])]
                self.assertEqual(cells, [name], measured)

    def measured_from(self, text, configs, *more):
        path = self.root / "result.json"
        path.write_text(text)
        return self.cli(configs, buckets(bucket()), "--measured", path, *more)

    def refused_result(self, text, words):
        configs = config(gzip={"autocompress_codings": "gzip"})
        for more in ((), ("--json",)):
            done = self.measured_from(text, configs, *more)
            self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)
            self.assertIn(words, done.stderr)
            self.assertNotIn("Traceback", done.stderr)
            self.assertNotIn("\x1b", done.stderr)
            self.assertNotIn("secret.example", done.stderr)

    def test_measured_figures_that_are_not_numbers_are_refused(self):
        for key in ("cpu", "bytes"):
            for wrong in (f'"{SECRET}"', "null", "true", "1e999", "-1", "1" + "0" * 400):
                with self.subTest(key=key, wrong=wrong[:40]):
                    found = self.measurement()
                    found["cells"][0]["policies"]["auto-gzip"][1][key] = "WRONG"
                    text = json.dumps(found).replace('"WRONG"', wrong)
                    self.refused_result(text, "figure is not a number")
        found = self.measurement()
        for row in found["cells"][0]["policies"]["auto-gzip"]:
            row.update(cpu=0, bytes=0.5)
        done = self.measured_from(json.dumps(found), config(gzip={"autocompress_codings": "gzip"}))
        self.assertIn("CPU 101.0 -> 0.0 us, bytes 1000 -> 0", done.stdout, done.stderr)

    def test_names_of_a_result_cannot_write_lines_of_their_own(self):
        forged = "x\n  MODEL ESTIMATE: 0 of 0\x1b[31m"
        for key in ("split", "load"):
            for wrong in (forged, "", "x" * 65, "x\n"):
                with self.subTest(key=key, wrong=wrong):
                    found = self.measurement()
                    found["cells"][0][key] = wrong
                    self.refused_result(json.dumps(found), "a name in the result")
        for policy in ("auto-balanced", "auto-gzip"):
            with self.subTest(policy=policy):
                text = json.dumps(self.measurement()).replace(f'"{policy}"', json.dumps(forged))
                self.refused_result(text, "a name in the result")

    def test_the_names_of_the_comparison_matrix_are_accepted(self):
        loads = [compare_matrix.LOADS]
        loads += [d["loads"] for d in compare_matrix.DIMENSIONS.values() if "loads" in d]
        for names in (
            compare_matrix.POLICIES,
            compare_matrix.WORKLOADS,
            compare_matrix.SPLITS,
            [name for units in loads for produced in units.values() for name in produced],
        ):
            for name in names:
                self.assertEqual(replay.label(name), name)

    def test_a_length_that_is_not_ascii_digits_makes_a_policy_incomparable(self):
        for length in ("\u00b2", "\u0663", "9" * 5000):
            with self.subTest(length=length[:10]):
                found = self.measurement()
                odd = f"autocompress on; gzip_min_length {length};"
                policies = found["inputs"]["policies"]
                found["inputs"]["policies"] = {"odd": {"directives": odd}} | policies
                configs = config(gzip={"autocompress_codings": "gzip"})
                done = self.measured_from(json.dumps(found), configs)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("policies auto-balanced -> auto-gzip", done.stdout)

    def test_all_and_its_list_are_the_same_settings(self):
        names = tuple(ALL)
        for text, listed in (
            ("all", "zstd br gzip deflate"),
            ("all -br", "zstd gzip deflate"),
            ("all -zstd -dcz", "br gzip deflate"),
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    replay.parse_codings(text, names), replay.parse_codings(listed, names)
                )
        every = "autocompress on; autocompress_codings zstd br gzip deflate;"
        for spelled, directives in (
            ({"autocompress_codings": "zstd br gzip deflate"}, "autocompress on;"),
            ({}, every),
        ):
            with self.subTest(directives=directives):
                found = self.measurement()
                found["inputs"]["policies"]["auto-balanced"]["directives"] = directives
                configs = config(spelled, gzip={"autocompress_codings": "gzip"})
                done = self.measured_from(json.dumps(found), configs, "--json")
                self.assertEqual(done.returncode, 0, done.stderr)
                measured = json.loads(done.stdout)["measured"]["gzip"]
                self.assertEqual(measured.get("policies"), ["auto-balanced", "auto-gzip"])
        # Another order wins another near-tie, so it is another configuration.
        other = config({"autocompress_codings": "br zstd gzip deflate"}, gzip={})
        done = self.measured_from(json.dumps(self.measurement()), other)
        self.assertIn("MEASURED: none", done.stdout, done.stderr)

    def script(self, name, body):
        path = self.root / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return path

    def test_a_helper_without_a_heading_is_an_error_of_the_selector(self):
        for number, body in enumerate(
            ("true", "echo steps", "echo a 6; echo b c", "printf '\\377'")
        ):
            with self.subTest(body=body):
                helper = self.script(f"bad-{number}", body)
                done = self.cli(config(a={}), buckets(bucket()), helper=helper)
                self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
                self.assertIn("error: the selector:", done.stderr)
                self.assertNotIn("Traceback", done.stderr)

    def test_a_helper_that_hangs_at_the_heading_is_stopped(self):
        helper = self.script("hangs", "exec sleep 20")
        errors = io.StringIO()
        with mock.patch.object(replay, "HEADING_SECONDS", 1), contextlib.redirect_stderr(errors):
            status = replay.main(["unused", "unused", "--helper", str(helper)])
        self.assertEqual(status, 1, errors.getvalue())
        self.assertIn("timed out after 1 seconds", errors.getvalue())

    def refused(self, configs, found, words):
        done = self.cli(configs, found)
        self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)
        self.assertIn(words, done.stderr)
        self.assertNotIn("secret.example", done.stderr)

    def test_buckets_outside_the_format_are_refused(self):
        good = config(same={})
        cases = [
            (bucket() | {"url": SECRET}, "unknown field"),
            (bucket() | {SECRET: 1}, "unknown field"),
            ({k: v for k, v in bucket().items() if k != "count"}, "lacks count"),
            (bucket(mime=SECRET), "unknown MIME class"),
            (bucket(mime=""), "unknown MIME class"),
            (bucket(mime=["json"]), "unknown MIME class"),
            (bucket(codings=[SECRET]), "unknown codec"),
            (bucket(codings=["dcz"]), "unknown codec"),
            (bucket(codings="gzip"), "unknown codec"),
            (bucket(codings=["gzip", "gzip"]), "twice"),
            (bucket(step=6), "step"),
            (bucket(step=-1), "step"),
            (bucket(step="1"), "step"),
            (bucket(size=0), "size"),
            (bucket(size=-1), "size"),
            (bucket(size=1.5), "size"),
            (bucket(size=True), "size"),
            (bucket(size=SECRET), "size"),
            (bucket(size=2**53 + 1), "size"),
            (bucket(count=0), "count"),
            (bucket(count=-3), "count"),
        ]
        for row, words in cases:
            with self.subTest(row=row):
                self.refused(good, buckets(row), words)
        text = json.dumps(buckets(bucket()))
        for number in ("NaN", "Infinity", "-Infinity"):
            self.refused(good, text.replace("64000", number), "not numbers")
        self.refused(good, text.replace('"step": 1', '"step": 1, "step": 2'), "twice")
        self.refused(good, "", "not JSON")
        self.refused(good, "[]", "not an object")
        self.refused(good, buckets(), "at least one")
        self.refused(good, buckets(bucket()) | {"host": SECRET}, "unknown field")
        self.refused(good, buckets(bucket()) | {"schema": "other"}, "schema")

    def test_configurations_outside_the_format_are_refused(self):
        found = buckets(bucket())
        self.refused(config(), found, "at least one")
        self.refused(config(**{SECRET: {}}), found, "canary name")
        self.refused(config(a={"autocompress_level": 9}), found, "unknown field")
        self.refused(config(a={"autocompress_prefer": "fast"}), found, "autocompress_prefer")
        self.refused(config(a={"gzip_min_length": -1}), found, "gzip_min_length")
        refused = ("", "lz4", "all gzip", "-br", "br br", "all all", "br -dcz", 5)
        for codings in (*refused, "all dcb", "br -dcb", "br dcb dcb", "all -dcb -dcb"):
            with self.subTest(codings=codings):
                value = {"autocompress_codings": codings}
                self.refused(config(a=value), found, "autocompress_codings")

    def test_a_change_of_dcz_is_said_to_be_left_out(self):
        report = self.report(config(a={"autocompress_codings": "all -dcz"}), buckets(bucket()))
        self.assertIn("dcz", report["notes"][0])
        self.assertEqual(self.report(config(a={}), buckets(bucket()))["notes"], [])

    def test_a_change_of_dcb_is_said_to_be_left_out(self):
        listed = "zstd br gzip deflate"
        for today, canary, said in (
            ("all", "all -dcb", True),
            (listed, f"{listed} dcb", True),
            ("all", f"{listed} dcb", False),
            (listed, "all -dcb", False),
            ("all -br", "all -br -dcb", False),
            # The order decides between the two for a client that likes both as much.
            ("dcz dcb br", "dcb dcz br", True),
            ("zstd dcb", "dcb zstd", True),
            ("br dcz dcb", "dcz br dcb", False),
            ("br dcb", "dcb br", False),
            ("dcb zstd -dcz", "zstd -dcz dcb", False),
        ):
            with self.subTest(today=today, canary=canary):
                configs = config(
                    {"autocompress_codings": today}, a={"autocompress_codings": canary}
                )
                notes = self.report(configs, buckets(bucket()))["notes"]
                self.assertEqual(any("dcb" in note for note in notes), said, notes)

    def test_a_list_of_only_dcb_gives_no_coding_without_a_dictionary(self):
        names = tuple(ALL)
        self.assertEqual(replay.parse_codings("dcb", names), ((), False))
        self.assertEqual(replay.parse_codings("br dcb", names), (("br",), False))
        self.report(config(a={"autocompress_codings": "dcb"}), buckets(bucket()))

    def test_the_log_format_of_the_readme_has_only_variables_that_exist(self):
        guide = (ROOT / "docs" / "README.md").read_text()
        recipe = re.search(r"# Autocompress replay log format\n.*?```", guide, re.S)[0]
        wanted = set(re.findall(r"\$(autocompress_\w+)", recipe)) - {"autocompress_mime"}
        known = set(
            re.findall(
                r'ngx_string!\("(autocompress_\w+)"\), Variable::',
                (ROOT / "src" / "filter.rs").read_text(),
            )
        )
        self.assertEqual(wanted - known, set())
        self.assertEqual(wanted, {f"autocompress_{n}" for n in ("bytes_in", "accept", "step")})
        classes = set(re.findall(r"^    ~\S+ (\w+);$", recipe, re.M))
        self.assertEqual(classes, set(replay.TYPES))

    def buckets_of_log(self, log, configs):
        """What the snippet of the README makes of a log for this configuration."""
        guide = (ROOT / "docs" / "README.md").read_text()
        snippet = re.search(r"```python\n(# Buckets from the replay log.*?)```", guide, re.S)[1]
        path = self.root / "snippet-config.json"
        path.write_text(json.dumps(configs))
        done = subprocess.run(
            [sys.executable, "-c", snippet, path],
            input="".join(f"{json.dumps(line)}\n" for line in log),
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return json.loads(done.stdout)

    def test_the_snippet_of_the_readme_makes_buckets_that_the_tool_takes(self):
        entry = {
            "status": "200",
            "mime": "json",
            "bytes_in": "5000",
            "sent": "700",
            "codings": "zstd,gzip",
            "step": "2",
        }
        plain = entry | {"bytes_in": "", "sent": "100", "codings": "", "step": ""}
        log = [entry, entry, plain, entry | {"status": "304"}, entry | {"mime": ""}]
        made = self.buckets_of_log(log, config(a={}))
        self.assertEqual(
            made["buckets"],
            [bucket("json", 100, [], 0, 1), bucket("json", 8192, ["zstd", "gzip"], 2, 2)],
        )
        self.assertEqual(self.report(config(a={}), made)["model_estimate"]["a"]["responses"], 3)

    def test_the_snippet_of_the_readme_keeps_sizes_below_a_minimum_length(self):
        entry = {"status": "200", "mime": "json", "sent": "9", "codings": "gzip", "step": "0"}
        configs = config({"gzip_min_length": 3000}, a={"gzip_min_length": 4096}, b={})
        cases = {
            1024: 1024,
            2048: 2048,
            2500: 2999,
            2999: 2999,
            3000: 4095,
            4095: 4095,
            4096: 4096,
            5000: 8192,
        }
        for size, wanted in cases.items():
            with self.subTest(size=size):
                made = self.buckets_of_log([entry | {"bytes_in": str(size)}], configs)
                self.assertEqual([row["size"] for row in made["buckets"]], [wanted])
                # Each configuration compresses it exactly if it would the logged size.
                exact = buckets(made["buckets"][0] | {"size": size})
                found, right = (self.report(configs, rows) for rows in (made, exact))
                for name in ("a", "b"):
                    ways = [
                        [(c["from"] == "plain", c["to"] == "plain") for c in changes]
                        for changes in (
                            report["model_estimate"][name]["changes"] for report in (found, right)
                        )
                    ]
                    self.assertEqual(*ways, name)


if __name__ == "__main__":
    unittest.main()
