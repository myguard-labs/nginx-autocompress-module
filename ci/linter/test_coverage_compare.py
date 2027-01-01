"""Check that the coverage comparison fails on lost and missing coverage, and only then."""

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ci/tools"))

import coverage  # noqa: E402
import coverage_compare  # noqa: E402

RUST = """fn choose(value: u32) -> u32 {
    if value > 1 {
        return value - 1;
    }
    value + 2
}
"""
# Line 2 has a branch; "true" is line 3, "false" is line 5.
RUST_LINES = {"1": 2, "2": 2, "3": 1, "5": 1, "6": 2}
RUST_BRANCHES = {"2:8-2:17:true": 1, "2:8-2:17:false": 1}
C = """int request(int value) {
    if (value) {
        return 1;
    }
    return 0;
}
"""
C_LINES = {"1": 2, "2": 2, "3": 1, "5": 1}
C_BRANCHES = {"2:request:15.1:0x1:0x2:0": 1, "2:request:15.1:0x1:0x2:1": 1}
FILES = {
    "src/lib.rs": {"lines": RUST_LINES, "branches": RUST_BRANCHES},
    "src/request.c": {"lines": C_LINES, "branches": C_BRANCHES},
}
RUST_PROFILE = "unit default/debug"
C_PROFILES = coverage_compare.PROFILES | {coverage.C_REQUEST_PROFILE}
MODULE = {"name": "module.so", "build_id": "aa", "sha256": "a" * 64}
C_TOOLS = {"gcov": "1", "gcc": "1", "gcno_sha256": "b" * 64, "request_object_sha256": "c" * 64}


def git(root, *args):
    identity = ("-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false")
    return subprocess.run(
        ["git", "-C", root, *identity, *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class Tree(unittest.TestCase):
    """A repository with a base commit, and reports of both sides made from dicts."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.root = self.work / "repo"
        (self.root / "src").mkdir(parents=True)
        git(self.root, "init", "-q", "-b", "main")
        self.addCleanup(setattr, coverage, "ROOT", coverage.ROOT)
        coverage.ROOT = self.root
        self.base = self.commit({"src/lib.rs": RUST, "src/request.c": C})

    def commit(self, texts):
        for name, text in texts.items():
            (self.root / name).write_text(text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "c")
        return git(self.root, "rev-parse", "HEAD")

    def reports(self, commit, files=None, change=None, profiles=coverage_compare.PROFILES):
        """Write the reports of the profiles; change(report) may alter or drop (False) one."""
        files = FILES if files is None else files
        directory = Path(tempfile.mkdtemp(dir=self.work))
        hashes = {
            name: hashlib.sha256(text.encode()).hexdigest()
            for name, text in coverage_compare.sources(commit).items()
        }
        for number, (suite, profile) in enumerate(sorted(profiles)):
            real = suite == "real-server"
            c_unit = suite == "c-unit"
            measured = json.loads(
                json.dumps(
                    {
                        path: record
                        for path, record in files.items()
                        if real or ((path == "src/request.c") if c_unit else path.endswith(".rs"))
                    }
                )
            )
            report = {
                "commit": commit,
                "source_sha256": hashes,
                "build_inputs_sha256": {".github/versions.env": "pins"},
                "suite": suite,
                "profile": profile,
                "rustc": None if c_unit else "rustc 1",
                "tools": {"llvm_profdata": "1", "llvm_cov": "1"} if not c_unit else {},
                "server": {"name": "nginx"} if real else None,
                "files": measured,
            }
            if real or c_unit:
                report["tools"].update(C_TOOLS)
                report["tools"]["gcda_sha256"] = ("d" if real else "e") * 64
                report["objects"] = (
                    [{"name": "request_test", "build_id": "bb", "sha256": "f" * 64}]
                    if c_unit
                    else [MODULE]
                )
            if c_unit:
                report["module"] = MODULE.copy()
            report["counts"] = coverage.counts(measured)
            if change and change(report) is False:
                continue
            (directory / f"{number}.json").write_text(json.dumps(report))
        return directory

    def run_compare(self, head, base_dir, head_dir, base_sha=None, suite=None):
        output = self.work / "comparison.json"
        # The module reads coverage.ROOT, so the command runs from a copy of the tools.
        tools = self.root / "ci/tools"
        tools.mkdir(parents=True, exist_ok=True)
        for name in ("coverage.py", "coverage_compare.py"):
            (tools / name).write_bytes((ROOT / "ci/tools" / name).read_bytes())
        done = subprocess.run(
            [sys.executable, "-B", tools / "coverage_compare.py", "compare",
             "--base", base_dir, "--base-sha", base_sha or self.base,
             "--head", head_dir, "--head-sha", head, "--output", output,
             *(["--suite", suite] if suite else [])],
            capture_output=True, text=True, check=False, timeout=60,
        )  # fmt: skip
        return done.returncode, done.stdout + done.stderr, json.loads(output.read_text())

    def findings(self, texts=None, head_files=None, base_files=None):
        head = self.commit(texts or {})
        status, out, result = self.run_compare(
            head, self.reports(self.base, base_files), self.reports(head, head_files)
        )
        self.assertIsNone(result["error"], out)
        self.assertEqual(status, 1 if result["findings"] else 0, out)
        return result["findings"], out


def edit(path, kind, **counts):
    files = json.loads(json.dumps(FILES))
    for key, value in counts.items():
        if value is None:
            del files[path][kind][key]
        else:
            files[path][kind][key] = value
    return files


class CFixtureCoverage(Tree):
    def setUp(self):
        super().setUp()
        (self.root / "ci/tools").mkdir(parents=True)
        self.script = "ci/tools/coverage.sh"

    def supported_head(self, **texts):
        return self.commit(
            {self.script: "python3 ci/tools/coverage.py collect-c-request \\n", **texts}
        )

    def head_reports(self, head, *, fixture_hits=True, mutate=None):
        def change(report):
            if report["suite"] == "real-server" or (
                report["suite"] == "c-unit" and not fixture_hits
            ):
                report["files"]["src/request.c"]["branches"]["2:request:15.1:0x1:0x2:1"] = 0
            if (report["suite"], report["profile"]) == coverage.C_REQUEST_PROFILE and mutate:
                mutate(report)
            report["counts"] = coverage.counts(report["files"])

        return self.reports(head, profiles=C_PROFILES, change=change)

    def test_c_fixture_covers_new_branch_with_old_base(self):
        head = self.supported_head(**{"src/request.c": C.replace("if (value)", "if (value > 0)")})
        base_dir = self.reports(self.base)
        status, out, result = self.run_compare(head, base_dir, self.head_reports(head))
        self.assertEqual(status, 0, out)
        self.assertEqual(result["findings"], [])
        status, out, result = self.run_compare(
            head, base_dir, self.head_reports(head, fixture_hits=False)
        )
        self.assertEqual(status, 1, out)
        self.assertEqual([item["reason"] for item in result["findings"]], ["new and not covered"])
        self.assertIn("src/request.c:2 branch outcome 1", out)

    def test_missing_modern_fixture_is_rejected_on_either_side(self):
        head = self.supported_head()
        status, out, _ = self.run_compare(head, self.reports(self.base), self.reports(head))
        self.assertEqual(status, 2, out)
        self.assertIn("missing ['c-unit mainline/default/release']", out)
        newer = self.commit({})
        status, out, _ = self.run_compare(
            newer, self.reports(head), self.reports(newer, profiles=C_PROFILES), base_sha=head
        )
        self.assertEqual(status, 2, out)
        self.assertIn("missing ['c-unit mainline/default/release']", out)
        # Once present on the base, removing its suite from the head does not drop retention.
        removed = self.commit({self.script: "# fixture removed\n"})
        status, out, _ = self.run_compare(
            removed, self.reports(head, profiles=C_PROFILES), self.reports(removed), base_sha=head
        )
        self.assertEqual(status, 2, out)
        self.assertIn("missing ['c-unit mainline/default/release']", out)

    def test_fixture_cannot_hide_a_lost_real_server_hit(self):
        head = self.supported_head()
        status, out, result = self.run_compare(
            head, self.reports(self.base), self.head_reports(head)
        )
        self.assertEqual(status, 1, out)
        self.assertEqual(len(result["findings"]), 8)
        self.assertEqual({item["reason"] for item in result["findings"]}, {"lost coverage"})
        self.assertTrue(
            all(item["profile"].startswith("real-server ") for item in result["findings"])
        )

    def test_fixture_retains_its_own_previous_hits(self):
        base = self.supported_head()
        head = self.commit({})

        def lose_fixture_hit(report):
            if report["suite"] == "c-unit":
                report["files"]["src/request.c"]["branches"]["2:request:15.1:0x1:0x2:1"] = 0
                report["counts"] = coverage.counts(report["files"])

        status, out, result = self.run_compare(
            head,
            self.reports(base, profiles=C_PROFILES),
            self.reports(head, change=lose_fixture_hit, profiles=C_PROFILES),
            base_sha=base,
        )
        self.assertEqual(status, 1, out)
        self.assertEqual(
            [item["profile"] for item in result["findings"]], ["c-unit mainline/default/release"]
        )

    def test_union_requires_the_independent_c_fixture_and_checks_its_map(self):
        head = self.supported_head()
        all_profiles = C_PROFILES | {
            ("real-server", f"{server}/default/{mode}")
            for server in ("stable", "oldest", "angie")
            for mode in ("release", "test-directive")
        }

        def change(report):
            report["build_inputs_sha256"].update(dict.fromkeys(coverage.BUILD_INPUTS, "input"))
            if report["suite"] == "real-server":
                report["files"]["src/request.c"]["branches"]["2:request:15.1:0x1:0x2:1"] = 0

        root = self.work / "all"
        root.mkdir()
        directory = self.reports(head, profiles=all_profiles, change=change)
        directory.rename(root / "reports")
        args = argparse.Namespace(reports=root)
        coverage.union(args)
        result = json.loads((root / "union.json").read_text())
        self.assertIn(list(coverage.C_REQUEST_PROFILE), result["profiles"])
        self.assertEqual(
            result["files"]["src/request.c"]["branches"]["2:request:15.1:0x1:0x2:1"], 1
        )

        for path in (root / "reports").glob("*.json"):
            report = json.loads(path.read_text())
            if report["suite"] == "c-unit":
                break
        report["tools"]["gcno_sha256"] = "0" * 64
        path.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "different gcno_sha256"):
            coverage.union(args)
        path.unlink()
        with self.assertRaisesRegex(ValueError, "disagree with CI profiles"):
            coverage.union(args)

    def test_mismatched_c_fixture_cannot_contribute(self):
        head = self.supported_head(**{"src/request.c": C.replace("if (value)", "if (value > 0)")})
        base_dir = self.reports(self.base)
        changes = (
            ("different gcc", lambda report: report["tools"].update(gcc="other")),
            ("different gcov", lambda report: report["tools"].update(gcov="other")),
            ("different gcno_sha256", lambda report: report["tools"].update(gcno_sha256="0" * 64)),
            (
                "different request_object_sha256",
                lambda report: report["tools"].update(request_object_sha256="0" * 64),
            ),
            ("independent gcda", lambda report: report["tools"].update(gcda_sha256="d" * 64)),
            ("module identity", lambda report: report.update(module={"name": "other.so"})),
            (
                "independent executable",
                lambda report: report.update(objects=[{**MODULE, "name": "request_test"}]),
            ),
            (
                "different measured branches",
                lambda report: report["files"]["src/request.c"]["branches"].update(
                    {"2:request:15.1:0x1:0x4:1": 1}
                ),
            ),
            (
                "different measured lines",
                lambda report: report["files"]["src/request.c"]["lines"].pop("3"),
            ),
            (
                "measured sources differ",
                lambda report: report["source_sha256"].update({"src/request.c": "0" * 64}),
            ),
        )
        for expected, mutate in changes:
            with self.subTest(expected=expected):
                status, out, result = self.run_compare(
                    head, base_dir, self.head_reports(head, mutate=mutate)
                )
                self.assertEqual(status, 2, out)
                self.assertIn(expected, result["error"])
                self.assertEqual(result["findings"], [])


class Coverage(Tree):
    def test_unchanged_and_improved_pass(self):
        self.assertEqual(self.findings()[0], [])
        more = edit("src/lib.rs", "lines", **{"3": 9})
        self.assertEqual(self.findings(head_files=more)[0], [])

    def test_removed_test_loses_line_and_branch(self):
        files = edit("src/lib.rs", "lines", **{"3": 0})
        files["src/lib.rs"]["branches"]["2:8-2:17:true"] = 0
        found, out = self.findings(head_files=files)
        self.assertEqual({item["reason"] for item in found}, {"lost coverage"})
        self.assertEqual(len(found), 2 * len(coverage_compare.PROFILES), out)
        self.assertIn(f"src/lib.rs:3: lost coverage (base src/lib.rs:3) [{RUST_PROFILE}]", out)
        self.assertIn("src/lib.rs:2 branch columns 8-17 true: lost coverage", out)

    def test_loss_in_one_profile_is_not_hidden_by_the_others(self):
        head = self.commit({})

        def weaken(report):
            if report["suite"] == "unit" and report["profile"] == "zstd/debug":
                report["files"]["src/lib.rs"]["lines"]["3"] = 0
                report["counts"] = coverage.counts(report["files"])

        status, out, result = self.run_compare(
            head, self.reports(self.base), self.reports(head, change=weaken)
        )
        self.assertEqual((status, len(result["findings"])), (1, 1), out)
        self.assertIn("[unit zstd/debug]", out)

    def test_line_no_longer_measured(self):
        found, out = self.findings(head_files=edit("src/lib.rs", "lines", **{"3": None}))
        self.assertEqual({item["reason"] for item in found}, {"no longer measured"}, out)

    def test_new_uncovered_branch(self):
        text = RUST.replace("    value + 2\n", "    if value == 0 {\n    }\n    value + 2\n")
        files = edit("src/lib.rs", "lines", **{"5": 2, "6": 2, "7": 1, "8": 2})
        files["src/lib.rs"]["branches"].update({"5:8-5:18:true": 0, "5:8-5:18:false": 2})
        found, out = self.findings({"src/lib.rs": text}, files)
        self.assertEqual(len(found), 1, out)
        self.assertIn("src/lib.rs:5 branch columns 8-18 true: new and not covered", out)

    def test_new_code_covered_by_one_profile_passes(self):
        head = self.commit({"src/lib.rs": RUST + "fn zstd_only() {}\n"})

        def only_zstd(report):
            report["files"]["src/lib.rs"]["lines"]["7"] = int(report["profile"] == "zstd/debug")
            report["counts"] = coverage.counts(report["files"])

        status, out, _ = self.run_compare(
            head, self.reports(self.base), self.reports(head, change=only_zstd)
        )
        self.assertEqual(status, 0, out)

    def test_edited_uncovered_line_is_new(self):
        files = edit("src/lib.rs", "lines", **{"5": 0})
        found, out = self.findings(
            {"src/lib.rs": RUST.replace("value + 2", "value + 3")}, files, files
        )
        self.assertEqual([(item["line"], item["reason"]) for item in found],
                         [(5, "new and not covered")], out)  # fmt: skip

    def test_old_gap_and_added_comment_pass(self):
        files = edit("src/lib.rs", "lines", **{"5": 0})
        self.assertEqual(self.findings(head_files=files, base_files=files)[0], [])
        text = RUST.replace("    value + 2\n", "    // why\n    value + 2\n")
        shifted = edit("src/lib.rs", "lines", **{"5": 0, "6": 0, "7": 2})
        self.assertEqual(self.findings({"src/lib.rs": text}, shifted, files)[0], [])

    def shifted(self, **counts):
        """The reports of the base after two lines were added at the top."""
        lines = {str(int(key) + 2): value for key, value in RUST_LINES.items()} | counts
        branches = {"4:8-4:17:true": 1, "4:8-4:17:false": 1}
        return FILES | {"src/lib.rs": {"lines": {"1": 1} | lines, "branches": branches}}

    def test_line_move_passes_and_moved_loss_fails(self):
        text = "const A: u32 = 1;\n\n" + RUST
        self.assertEqual(self.findings({"src/lib.rs": text}, self.shifted())[0], [])
        found, out = self.findings({"src/lib.rs": text}, self.shifted(**{"5": 0}))
        self.assertEqual({item["base"] for item in found}, {"src/lib.rs:3"}, out)
        self.assertEqual({item["line"] for item in found}, {5}, out)

    def test_code_moved_to_another_file_keeps_its_history(self):
        files = {"src/lib.rs": {"lines": {"1": 1}, "branches": {}}} | {
            "src/moved.rs": FILES["src/lib.rs"],
            "src/request.c": FILES["src/request.c"],
        }
        texts = {"src/lib.rs": "mod moved;\n", "src/moved.rs": RUST}
        found, out = self.findings(texts, files)
        self.assertEqual(found, [], out)
        files["src/moved.rs"] = edit("src/lib.rs", "lines", **{"3": 0})["src/lib.rs"]
        found, out = self.findings(texts, files)
        self.assertEqual({item["reason"] for item in found}, {"lost coverage"}, out)

    def test_renamed_short_file_keeps_its_history_in_each_profile(self):
        # Two significant lines are too few to be recognized as moved code.
        short = "fn one() -> u32 {\n    1\n}\n"
        self.base = self.commit({"src/short.rs": short})
        files = FILES | {"src/short.rs": {"lines": {"2": 1}, "branches": {}}}
        (self.root / "src/short.rs").unlink()
        head = self.commit({"src/renamed.rs": short})
        renamed = FILES | {"src/renamed.rs": {"lines": {"2": 1}, "branches": {}}}

        def weaken(report):
            if report["suite"] == "unit" and report["profile"] == "default/debug":
                report["files"]["src/renamed.rs"]["lines"]["2"] = 0
                report["counts"] = coverage.counts(report["files"])

        status, out, result = self.run_compare(
            head, self.reports(self.base, files), self.reports(head, renamed, weaken)
        )
        self.assertEqual(status, 1, out)
        self.assertEqual({item["base"] for item in result["findings"]}, {"src/short.rs:2"}, out)

    def test_c_branch_survives_new_checksums(self):
        files = edit("src/request.c", "branches")
        files["src/request.c"]["branches"] = {
            "2:request:15.1:0x9:0x9:0": 1,
            "2:request:15.1:0x9:0x9:1": 0,
        }
        found, out = self.findings(head_files=files)
        self.assertEqual({item["branch"] for item in found}, {"outcome 1"}, out)
        self.assertEqual({item["reason"] for item in found}, {"lost coverage"}, out)

    def test_renamed_c_function_keeps_its_branches(self):
        head_files = edit("src/request.c", "branches")
        head_files["src/request.c"]["branches"] = {
            key.replace("request", "handle"): count for key, count in C_BRANCHES.items()
        }
        found, out = self.findings(
            texts={"src/request.c": C.replace("int request(", "int handle(")},
            head_files=head_files,
        )
        self.assertEqual(found, [], out)

    def test_two_functions_on_a_line_are_not_merged(self):
        branches = {"2:request:15.1:0x1:0x2:0": 1, "2:other:15.1:0x3:0x4:0": 1}
        base_files = edit("src/request.c", "branches")
        base_files["src/request.c"]["branches"] = branches
        head_files = edit("src/request.c", "branches")
        head_files["src/request.c"]["branches"] = {**branches, "2:other:15.1:0x3:0x4:0": 0}
        found, out = self.findings(base_files=base_files, head_files=head_files)
        self.assertEqual({item["branch"] for item in found}, {"other outcome 0"}, out)

    def test_changed_file_that_nothing_measures(self):
        found, out = self.findings({"src/new.rs": "pub fn unbuilt() {}\n"})
        self.assertEqual([item["reason"] for item in found], ["changed file is not measured"], out)
        for name, text, count in (
            ("src/new.rs", "pub const A: u32 = 1;\n", 0),
            ("src/new.rs", 'extern "C" {\n    pub fn one(a: [u8; 4]);\n}\nstruct B {}\n', 0),
            ("src/new.rs", "fn two(\n    a: [[u8; 2]; 2],\n) -> [u8; 2] {\n    a[0]\n}\n", 1),
            ("src/new.rs", "fn deep(a: [[[u8; 2]; 2]; 2]) {}\n", 1),
            ("src/new.c", "/* call(one) { } */\nint two(void);\n", 0),
            ("src/new.c", "int three(int value);\nstruct b { int a; };\n", 0),
            ("src/new.c", "int four(void)\n{\n    return 4;\n}\n", 1),
        ):
            with self.subTest(text=text):
                (self.root / "src/new.rs").unlink(missing_ok=True)
                self.assertEqual(len(self.findings({name: text})[0]), count)
                (self.root / name).unlink()


class Blocks(Tree):
    """A line without text of its own, such as "}", is compared with the end of its own block."""

    IF = "fn run(a: bool) {\n    if a {\n        one();\n    }\n    two();\n}\n"
    IF_LINES = {"1": 4, "2": 4, "3": 1, "4": 3, "5": 4, "6": 4}
    # The "if" is now inside a loop, whose end looks as that of the "if" did.
    LOOP = (
        "fn run(a: bool) {\n    for b in [a, !a] {\n        if b {\n            one();\n"
        "        }\n    }\n    two();\n}\n"
    )

    def rust(self, before, lines, text, head_lines, weaken=None):
        """Compare two versions of a file; weaken: lines without a hit in one profile."""
        self.base = self.commit({"src/run.rs": before})
        head = self.commit({"src/run.rs": text})

        def files(lines):
            return FILES | {"src/run.rs": {"lines": lines, "branches": {}}}

        def change(report):
            if weaken and (report["suite"], report["profile"]) == ("unit", "zstd/debug"):
                report["files"]["src/run.rs"]["lines"].update(weaken)
                report["counts"] = coverage.counts(report["files"])

        status, out, result = self.run_compare(
            head,
            self.reports(self.base, files(lines)),
            self.reports(head, files(head_lines), change),
        )
        self.assertIsNone(result["error"], out)
        self.assertEqual(status, 1 if result["findings"] else 0, out)
        self.undecided = [
            (item["line"], item["base"], item["profile"]) for item in result["undecided"]
        ]
        self.assertIn(f", {len(self.undecided)} undecided line(s)", out)
        self.assertEqual(out.count(": undecided, block rewritten"), len(self.undecided), out)
        return {(item["line"], item["reason"], item["base"]) for item in result["findings"]}

    def test_merged_blocks_preserve_covered_end_uncertainty(self):
        path = "src/run.rs"
        before = "fn first() {\n    one();\n}\nfn second() {\n    two();\n}\n"
        head = "fn merged() {\n    one();\n    two();\n}\n"

        def report(lines):
            return {("unit", "debug"): {"files": {path: {"lines": lines, "branches": {}}}}}

        base = report({"3": 0, "6": 1})
        undecided = []
        findings = coverage_compare.compare(
            base, report({"4": 0}), {path: before}, {path: head}, undecided=undecided
        )
        self.assertEqual(findings, [])
        self.assertEqual([(item["line"], item["base"]) for item in undecided], [(4, f"{path}:6")])
        undecided = []
        findings = coverage_compare.compare(
            base, report({"4": 1}), {path: before}, {path: head}, undecided=undecided
        )
        self.assertEqual((findings, undecided), ([], []))

    def test_end_of_another_block_is_no_lost_coverage(self):
        lines = {"1": 4, "2": 4, "3": 8, "4": 4, "5": 4, "7": 4, "8": 4}
        self.assertEqual(self.rust(self.IF, self.IF_LINES, self.LOOP, lines), set())
        # Each line of the "if" is edited or indented, so that it is the same one is not known.
        ((line, old, _),) = self.undecided
        self.assertEqual((line, old), (6, "src/run.rs:4"))

    def test_known_block_is_never_undecided(self):
        # The end of the "if" is edited; as text it is now that of the block after it.
        text = self.IF.replace("    }\n", "    };\n    {\n        more();\n    }\n")
        lines = {"1": 4, "2": 4, "3": 1, "4": 3, "5": 4, "6": 4, "8": 4, "9": 4}
        self.assertEqual(self.rust(self.IF, self.IF_LINES, text, lines), set())
        self.assertEqual(self.undecided, [])

    def test_end_of_a_new_block_must_still_be_covered(self):
        lines = {"1": 4, "2": 4, "3": 8, "4": 4, "5": 4, "6": 0, "7": 4, "8": 4}
        found = self.rust(self.IF, self.IF_LINES, self.LOOP, lines)
        self.assertEqual(found, {(6, "new and not covered", None)})

    def test_lost_end_of_the_same_block(self):
        lost = {(4, "lost coverage", "src/run.rs:4")}
        for text in (
            self.IF,
            # Edited: the line that opens the block, or the one inside it.
            self.IF.replace("if a", "if !a"),
            self.IF.replace("one", "three"),
        ):
            with self.subTest(text=text):
                found = self.rust(self.IF, self.IF_LINES, text, self.IF_LINES, {"4": 0})
                self.assertEqual(found, lost)
                self.assertEqual(self.undecided, [])
                gone = {key: count for key, count in self.IF_LINES.items() if key != "4"}
                found = self.rust(self.IF, self.IF_LINES, text, gone)
                self.assertEqual(found, {(4, "no longer measured", "src/run.rs:4")})

    def test_end_of_a_rewritten_block_is_undecided(self):
        # Name and body are new, so nothing tells whether this is the same function.
        before = "fn one() {\n    a();\n}\n\nfn last() {\n    z();\n}\n"
        text = before.replace("one", "two").replace("a()", "b(1)")
        lines = {"1": 1, "2": 1, "3": 1, "5": 1, "6": 1, "7": 1}
        self.assertEqual(self.rust(before, lines, text, lines), set())
        self.assertEqual(self.undecided, [])
        # It still runs in the other profiles, so it is no new line without a test.
        self.assertEqual(self.rust(before, lines, text, lines, {"3": 0}), set())
        self.assertEqual(self.undecided, [(3, "src/run.rs:3", "unit zstd/debug")])
        gone = {key: count for key, count in lines.items() if key != "3"}
        self.assertEqual(self.rust(before, lines, text, gone), set())
        ((line, old, profiles),) = self.undecided
        self.assertEqual((line, old), (3, "src/run.rs:3"))
        self.assertEqual(len(profiles.split(", ")), len(coverage_compare.PROFILES))
        # A finding stays one, and is not named twice.
        found = self.rust(before, lines, text, lines | {"3": 0})
        self.assertEqual(found, {(3, "new and not covered", None)})
        self.assertEqual(self.undecided, [])
        # An end that did not run on the base has nothing to lose.
        self.assertEqual(self.rust(before, lines | {"3": 0}, text, gone), set())
        self.assertEqual(self.undecided, [])

    def test_block_that_lost_its_test(self):
        # Another block with the same end comes before it.
        text = self.IF.replace("    if a {", "    if !a {\n        zero();\n    }\n    if a {")
        lines = {"1": 4, "2": 4, "3": 3, "4": 1, "5": 4, "6": 1, "7": 3, "8": 4, "9": 4}
        self.assertEqual(self.rust(self.IF, self.IF_LINES, text, lines), set())
        found = self.rust(self.IF, self.IF_LINES, text, lines, {"6": 0, "7": 0})
        self.assertEqual(
            found,
            {(6, "lost coverage", "src/run.rs:3"), (7, "lost coverage", "src/run.rs:4")},
        )

    def test_raw_strings_hold_no_brackets(self):
        # Rust ends one at a quote with as many "#" as it began with, and "\\" escapes nothing.
        before = "fn run() {\n    one();\n}\n"
        whole = {"1": 1, "2": 1, "3": 1}
        lines = {"1": 1, "2": 1, "3": 1, "4": 1}
        for raw in ('r#"quote " }"#', 'br##"a "# } "##', 'cr#" " { "#', r'(r"\", "}")', 'r#"a"#'):
            with self.subTest(raw=raw):
                text = before.replace("    one", f"    let _ = {raw};\n    one")
                self.assertEqual(self.rust(before, whole, text, lines), set())
                found = self.rust(before, whole, text, lines, {"4": 0})
                self.assertEqual(found, {(4, "lost coverage", "src/run.rs:3")})
                self.assertEqual(self.undecided, [])

    def test_end_of_a_function_whose_last_lines_moved_out(self):
        before = "fn run() {\n    one();\n    two();\n}\n"
        text = "fn run() {\n    one();\n}\n\nfn rest() {\n    two();\n}\n"
        lines = {"1": 1, "2": 1, "3": 1, "5": 1, "6": 1, "7": 1}
        whole = {"1": 1, "2": 1, "3": 1, "4": 1}
        self.assertEqual(self.rust(before, whole, text, lines), set())
        found = self.rust(before, whole, text, lines, {"3": 0})
        self.assertEqual(found, {(3, "lost coverage", "src/run.rs:4")})

    def test_lines_that_follow_their_block(self):
        for name, before, after, expected in (
            (
                "else",
                "if a {\n    x();\n} else {\n    y();\n}\n",
                "if b {\n    z();\n} else {\n    w();\n}\nif a {\n    x();\n} else {\n    y();\n}\n",
                {3: 8, 5: 10},
            ),
            (
                "else of another block",
                "if a {\n    x();\n} else {\n    y();\n}\n",
                "if b {\n    z();\n} else {\n    w();\n}\n",
                {3: None, 5: None},
            ),
            (
                "bracket on its own line",
                "int f(void)\n{\n    x();\n}\n",
                "int g(void)\n{\n    y();\n}\n\nint f(void)\n{\n    x();\n}\n",
                {2: 7, 4: 9},
            ),
            (
                "bracket on its own line, other function",
                "int f(void)\n{\n    x();\n}\n",
                "int g(void)\n{\n    y();\n}\n",
                {2: None, 4: None},
            ),
            (
                "last arm",
                "match a {\n    A => x(),\n    _ => {}\n}\n",
                "match b {\n    B => y(),\n    _ => {}\n}\n",
                {3: None, 4: None},
            ),
            (
                "brackets that are no code",
                "f(|| {\n    x('{', \"}\"); // }\n    /* } */ y();\n});\n",
                "g(|| {\n    z();\n});\nf(|| {\n    x('{', \"}\"); // }\n    /* } */ y();\n});\n",
                {4: 7},
            ),
            (
                "comment in a comment",
                "fn f() {\n    x();\n}\n",
                "fn f() {\n    /* { /* ( */ { */\n    x();\n}\n",
                {3: 4},
            ),
            (
                "end that is not known",
                "fn f() {\n    x();\n}\n",
                "fn f() {\n    m!(\n    x();\n}\n",
                {3: 4},
            ),
            ("no known block", "#if A\n}\n#endif\n", "x\n#if A\n}\n#endif\n", {2: 3}),
        ):
            with self.subTest(name=name):
                found = coverage_compare.line_map({"src/a.rs": before}, {"src/a.rs": after})
                self.assertEqual(
                    {line: found.get(("src/a.rs", line), (None, None))[1] for line in expected},
                    expected,
                )


class UnitSuite(Tree):
    """--suite unit: the four profiles of the unit tests, which measure no C here."""

    def unit(self, texts=None, head_files=None):
        head = self.commit(texts or {})
        profiles = coverage_compare.SUITES["unit"]
        status, out, result = self.run_compare(
            head,
            self.reports(self.base, profiles=profiles),
            self.reports(head, head_files, profiles=profiles),
            suite="unit",
        )
        self.assertIsNone(result["error"], out)
        self.assertEqual(status, 1 if result["findings"] else 0, out)
        return result, out

    def test_unit_profiles_only(self):
        self.assertEqual(len(coverage_compare.SUITES["unit"]), 4)
        self.assertEqual({suite for suite, _ in coverage_compare.SUITES["unit"]}, {"unit"})
        self.assertEqual(self.unit()[0]["findings"], [])

    def test_removed_test_is_a_finding(self):
        result, out = self.unit(head_files=edit("src/lib.rs", "lines", **{"3": 0}))
        self.assertEqual({item["line"] for item in result["findings"]}, {3}, out)
        self.assertIn("lost coverage", out)

    def test_new_uncovered_branch_is_a_finding(self):
        files = edit("src/lib.rs", "branches", **{"5:5-5:14:true": 0})
        result, out = self.unit(head_files=files)
        self.assertEqual(
            [item["reason"] for item in result["findings"]], ["new and not covered"], out
        )

    def test_dropped_measurement_is_a_finding(self):
        result, out = self.unit(head_files=edit("src/lib.rs", "lines", **{"3": None}))
        self.assertEqual(
            {item["reason"] for item in result["findings"]}, {"no longer measured"}, out
        )

    def test_file_that_the_unit_tests_do_not_compile_is_left_to_ci_deep(self):
        texts = {"src/request.c": C.replace("return 1", "return 2"), "src/new.rs": "fn a() {}\n"}
        result, out = self.unit(texts)
        self.assertEqual(result["findings"], [], out)
        self.assertEqual(sorted(result["not_judged"]), ["src/new.rs", "src/request.c"])
        self.assertIn("src/request.c: changed, not measured by these profiles", out)
        # With every profile the same files are findings.
        head = self.commit({})
        status, out, result = self.run_compare(head, self.reports(self.base), self.reports(head))
        self.assertEqual(status, 1, out)
        self.assertEqual(result["not_judged"], [])

    def test_file_that_the_head_stops_measuring_is_not_left(self):
        self.base = self.commit({"src/other.rs": RUST})
        head = self.commit({"src/other.rs": RUST.replace("value - 1", "value - 0")})
        profiles = coverage_compare.SUITES["unit"]
        both = FILES | {"src/other.rs": FILES["src/lib.rs"]}
        status, out, result = self.run_compare(
            head,
            self.reports(self.base, both, profiles=profiles),
            self.reports(head, profiles=profiles),
            suite="unit",
        )
        self.assertEqual(status, 1, out)
        self.assertEqual(result["not_judged"], [], out)
        self.assertEqual(
            {item["reason"] for item in result["findings"]},
            {"changed file is not measured", "no longer measured"},
            out,
        )

    def test_wrong_profiles_are_rejected(self):
        head = self.commit({})
        profiles = coverage_compare.SUITES["unit"]
        for base, after, suite, text in (
            (profiles, sorted(profiles)[1:], "unit", "missing ['unit brotli/debug']"),
            (profiles, coverage_compare.PROFILES, "unit", "unexpected ['real-server"),
            (profiles, profiles, None, "missing ['real-server"),
        ):
            with self.subTest(text=text):
                status, out, result = self.run_compare(
                    head,
                    self.reports(self.base, profiles=base),
                    self.reports(head, profiles=after),
                    suite=suite,
                )
                self.assertEqual(status, 2, out)
                self.assertIn(text, result["error"])


class FailClosed(Tree):
    def rejected(self, text, change=None, base_change=None, **kwargs):
        head = self.commit({})
        status, out, result = self.run_compare(
            head,
            self.reports(self.base, change=base_change),
            self.reports(head, change=change),
            **kwargs,
        )
        self.assertEqual(status, 2, out)
        self.assertIn(text, result["error"])

    def one(self, **values):
        def change(report):
            if report["suite"] == "real-server" and report["profile"] == "mainline/zstd/release":
                for key, value in values.items():
                    report[key] = value

        return change

    def test_missing_report(self):
        self.rejected("missing ['unit zstd/debug']",
                      lambda report: report["profile"] != "zstd/debug" or report["suite"] != "unit")  # fmt: skip

    def test_duplicate_report(self):
        self.rejected(
            "duplicate coverage profile", self.one(profile="mainline/zstd/test-directive")
        )

    def test_other_profile(self):
        self.rejected("unexpected ['real-server stable", self.one(profile="stable/default/release"))

    def test_malformed_report(self):
        for values in (
            {"files": []},
            {"files": {"src/lib.rs": {"lines": {"x": 1}, "branches": {}}}},
            {"files": {"src/lib.rs": {"lines": {"99": 1}, "branches": {}}}},
            {"files": {"src/lib.rs": {"lines": {"1": -1}, "branches": {}}}},
            {"files": {"src/lib.rs": {"lines": {}, "branches": {"2:8-99:17:true": 1}}}},
            {"files": {"src/lib.rs": {"lines": {}, "branches": {"2:8-1:17:true": 1}}}},
            {"counts": {}},
            {"tools": None},
            {"profile": 1},
            {"suite": ["unit"]},
        ):
            with self.subTest(values=values):
                head = self.commit({})
                status, out, _ = self.run_compare(
                    head, self.reports(self.base), self.reports(head, change=self.one(**values))
                )
                self.assertEqual(status, 2, out)
                self.assertNotIn("Traceback", out)

    def test_two_spellings_of_a_line(self):
        for kind, key in (("lines", "03"), ("branches", "02:8-2:17:true")):
            with self.subTest(key=key):

                def change(report, kind=kind, key=key):
                    report["files"]["src/lib.rs"][kind][key] = 1
                    report["counts"] = coverage.counts(report["files"])

                self.rejected(f"bad {kind} location", change)

    def test_build_inputs_that_are_no_mapping(self):
        def change(report):
            report["build_inputs_sha256"] = [".github/versions.env"]

        self.rejected("malformed build input hashes", change)

    def test_report_without_a_compiler(self):
        def change(report):
            del report["rustc"]

        self.rejected("malformed coverage report", change)

    def test_truncated_report(self):
        head = self.commit({})
        head_dir = self.reports(head)
        (head_dir / "0.json").write_text("{")
        status, out, _ = self.run_compare(head, self.reports(self.base), head_dir)
        self.assertEqual(status, 2, out)

    def test_wrong_commit(self):
        self.rejected("built from", self.one(commit="0" * 40))

    def test_wrong_sources(self):
        self.rejected("measured sources differ", self.one(source_sha256={}))

    def test_mixed_build_inputs(self):
        inputs = {".github/versions.env": "pins", "x": "y"}
        self.rejected("different build inputs", self.one(build_inputs_sha256=inputs))

    def test_environment_differs(self):
        for name, value in (
            ("rustc", "rustc 2"),
            ("gcc", "2"),
            (".github/versions.env", "other"),
        ):
            with self.subTest(name=name):

                def change(report, name=name, value=value):
                    if name == "rustc":
                        report["rustc"] = value
                    elif name == "gcc" and report["server"]:
                        report["tools"]["gcc"] = value
                    elif name.startswith(".github"):
                        report["build_inputs_sha256"] = {name: value}

                self.rejected(f"{name} differs", change)

    def test_other_server(self):
        def change(report):
            if report["server"]:
                report["server"] = {"name": "angie"}

        self.rejected("server differs", change)

    def test_no_c_measurements(self):
        def change(report):
            if report["suite"] == "real-server":
                del report["files"]["src/request.c"]
                report["counts"] = coverage.counts(report["files"])

        self.rejected("missing measured C", change)


class Base(Tree):
    def test_first_parent_of_a_merge_commit(self):
        git(self.root, "checkout", "-q", "-b", "topic")
        self.commit({"src/lib.rs": RUST + "\n"})
        git(self.root, "checkout", "-q", "main")
        main = self.commit({"src/request.c": C + "\n"})
        git(self.root, "merge", "-q", "--no-ff", "-m", "m", "topic")
        event = {"GITHUB_EVENT_NAME": "pull_request"}
        self.assertEqual(coverage_compare.base_commit(event), main)

    def test_pull_request_without_a_merge_commit(self):
        with self.assertRaises(coverage_compare.Incomparable):
            coverage_compare.base_commit({"GITHUB_EVENT_NAME": "pull_request"})

    def test_branch_that_was_started_by_hand(self):
        git(self.root, "update-ref", "refs/remotes/origin/main", self.base)
        self.commit({})
        # A tag of the same short name must not win over the branch.
        git(self.root, "update-ref", "refs/tags/origin/main", "HEAD")
        self.assertEqual(coverage_compare.base_commit({"DEFAULT_BRANCH": "main"}), self.base)
        with self.assertRaises(coverage_compare.Incomparable):
            coverage_compare.base_commit({})


if __name__ == "__main__":
    unittest.main()
