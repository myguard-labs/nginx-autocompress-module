"""Fail a change that loses source coverage, or adds production code that no test runs.

    coverage_compare.py base
        Print the commit that the checked out one is compared with: the first parent
        of a pull request's merge commit, else the merge base with the default branch.
    coverage_compare.py compare [--suite unit] --base DIR --base-sha SHA
                                --head DIR --head-sha SHA
        Compare the reports of the mainline profiles, as coverage.py collected them:
        all of them, or with --suite unit only those of the unit tests.
        Exit 0: nothing lost. 1: coverage lost or missing. 2: could not compare.

A line or branch outcome that a profile ran on the base must still run in that profile
on the head. Code that the base did not measure must run in at least one profile: a
profile builds or tests only a part of the module. Lines are followed through edits and
moves by their text; what cannot be followed counts as new, which is the stricter rule.
A line without text of its own, such as "}", is followed only along with its block. Where
that block was rewritten as a whole, such a line may have lost its coverage or may be a new
one: it is printed as undecided, and does not change the exit status.
Code that no profile compiles is not measured, and so not judged. The unit tests compile
only a part of the module: with --suite unit, a changed file that no profile measures on
either side is named and left to the comparison of all profiles.
"""

import argparse
import difflib
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

import coverage

CODECS = ("default", "brotli", "zstd", "minimal")
PROFILES = frozenset(
    {("unit", f"{codecs}/debug") for codecs in CODECS}
    | {
        ("real-server", f"mainline/{codecs}/{mode}")
        for codecs in CODECS
        for mode in ("release", "test-directive")
    }
)
SUITES = {"all": PROFILES, "unit": frozenset(p for p in PROFILES if p[0] == "unit")}
# What has to be the same on both sides for their counts to mean the same.
TOOLCHAIN = ("llvm_profdata", "llvm_cov", "gcov", "gcc")
VERSIONS = ".github/versions.env"
# One spelling for each number: two keys must not name the same line.
NUMBER = r"(0|[1-9][0-9]*)"
RUST_BRANCH = re.compile(rf"{NUMBER}:{NUMBER}-{NUMBER}:{NUMBER}:(true|false)")
C_BRANCH = re.compile(rf"{NUMBER}:([^:]+):.+:([0-9]+)")
# A function with a body, so something to run; a declaration ends in ";" first.
RUST_BODY = re.compile(r"\bfn\s+\w+[^;{]*\{")
C_BODY = re.compile(r"\)\s*\{")
# Brackets and signs, and "else": nothing that tells one block from another.
FILLER = re.compile(r"[\W_]*(else[\W_]*)?")
BRACKETS = {")": "(", "]": "[", "}": "{"}
NOT_CODE = re.compile(r"""//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\\n])'""", re.DOTALL)
# Block comments nest in Rust, not in C. Four levels are enough.
NESTED = r"/\*(?:(?!/\*|\*/).)*\*/"
for _ in range(3):
    NESTED = rf"/\*(?:(?!/\*|\*/).|{NESTED})*\*/"
# A raw string ends at a quote with as many "#" as it began with, and has no escapes.
RAW = r'\b[bc]?r(?P<signs>#*)".*?"(?P=signs)'
RUST_NOT_CODE = re.compile(rf"//[^\n]*|{NESTED}|{RAW}|{NOT_CODE.pattern}", re.DOTALL)


class Incomparable(ValueError):
    """The reports cannot be compared, so nothing is known about the change."""


def git(*args):
    return coverage.run("git", "-C", coverage.ROOT, *args)


def base_commit(environ):
    if environ.get("GITHUB_EVENT_NAME") == "pull_request":
        parents = git("rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
        if len(parents) != 2:
            raise Incomparable("a pull request is tested as a merge commit; HEAD is not one")
        return parents[0]
    branch = environ.get("DEFAULT_BRANCH")
    if not branch:
        raise Incomparable("DEFAULT_BRANCH is not set")
    return git("merge-base", f"refs/remotes/origin/{branch}", "HEAD").strip()


def sources(commit):
    """{path: text} of the production sources of a commit."""
    names = git("ls-tree", "-r", "-z", "--name-only", commit, "--", "src").split("\0")
    return {name: git("show", f"{commit}:{name}") for name in names if name.endswith((".rs", ".c"))}


def has_body(path, text):
    text = NOT_CODE.sub(" ", text)
    if path.endswith(".c"):
        return bool(C_BODY.search(text))
    # The ";" of an array type, such as [u8; 4], ends no signature.
    found = 1
    while found:
        text, found = re.subn(r"\[[^][]*\]", "", text)
    return bool(RUST_BODY.search(text))


def check_report(report, label, commit, hashes, lengths):
    if report["commit"] != commit:
        raise Incomparable(f"{label}: built from {report['commit']}, not {commit}")
    if report["source_sha256"] != hashes:
        raise Incomparable(f"{label}: measured sources differ from those of {commit}")
    inputs = report["build_inputs_sha256"]
    if not isinstance(inputs, dict):
        raise Incomparable(f"{label}: malformed build input hashes")
    if VERSIONS not in inputs:
        raise Incomparable(f"{label}: no {VERSIONS} among the build inputs")
    server = report["server"]
    rustc = report["rustc"]
    c_fixture = report["suite"] == coverage.C_REQUEST_PROFILE[0]
    if (c_fixture and rustc is not None) or (not c_fixture and not isinstance(rustc, str)):
        raise Incomparable(f"{label}: malformed compiler identity")
    if not isinstance(report["tools"], dict) or not (server is None or isinstance(server, dict)):
        raise Incomparable(f"{label}: malformed tools or server identity")
    for path, record in report["files"].items():
        if path not in hashes or set(record) != {"lines", "branches"}:
            raise Incomparable(f"{label}: unexpected record for {path}")
        pattern = RUST_BRANCH if path.endswith(".rs") else C_BRANCH
        for kind, values in record.items():
            for key, count in values.items():
                match = (re.compile(NUMBER) if kind == "lines" else pattern).fullmatch(key)
                if not match or not 0 < int(match[1]) <= lengths[path]:
                    raise Incomparable(f"{label}: bad {kind} location {path}:{key}")
                if pattern is RUST_BRANCH and kind == "branches":
                    if not int(match[1]) <= int(match[3]) <= lengths[path]:
                        raise Incomparable(f"{label}: bad {kind} location {path}:{key}")
                if type(count) is not int or count < 0:
                    raise Incomparable(f"{label}: bad count at {path}:{key}")
    if report["counts"] != coverage.counts(report["files"]):
        raise Incomparable(f"{label}: counts disagree with the measurements")
    coverage.require_measurements(report)


def profiles_for(commit, suite):
    profiles = SUITES[suite]
    # CI runs the base revision's own coverage script. Require its C report only
    # once that revision contains the collector call.
    path = "ci/tools/coverage.sh"
    if (
        suite == "all"
        and git("ls-tree", commit, "--", path)
        and "coverage.py collect-c-request" in git("show", f"{commit}:{path}")
    ):
        return profiles | {coverage.C_REQUEST_PROFILE}
    return profiles


def load(directory, commit, texts, profiles=PROFILES):
    """{(suite, profile): report} of one side, complete and from that commit."""
    hashes = {name: hashlib.sha256(text.encode()).hexdigest() for name, text in texts.items()}
    lengths = {name: len(split(text)) for name, text in texts.items()}
    reports = {}
    for path in sorted(directory.glob("*.json")):
        try:
            report = json.loads(path.read_text())
            identity = (report["suite"], report["profile"])
            if not all(isinstance(value, str) for value in identity):
                raise Incomparable(f"{path}: suite and profile must be strings")
            if identity in reports:
                raise Incomparable(f"duplicate coverage profile: {' '.join(identity)}")
            check_report(report, f"{path.name} ({commit[:12]})", commit, hashes, lengths)
        except (KeyError, TypeError, AttributeError, json.JSONDecodeError) as error:
            raise Incomparable(f"{path}: malformed coverage report: {error!r}") from error
        reports[identity] = report
    if reports.keys() != profiles:
        missing = sorted(" ".join(key) for key in profiles - reports.keys())
        extra = sorted(" ".join(key) for key in reports.keys() - profiles)
        raise Incomparable(
            f"wrong coverage profiles in {directory}: missing {missing}, unexpected {extra}"
        )
    inputs = [report["build_inputs_sha256"] for report in reports.values()]
    if any(item != inputs[0] for item in inputs):
        raise Incomparable(f"reports of {commit} were built from different build inputs")
    if coverage.C_REQUEST_PROFILE in reports:
        coverage.check_c_request(
            reports[coverage.C_REQUEST_PROFILE], reports[coverage.C_REQUEST_SERVER]
        )
    return reports


def check_environment(base, head):
    for identity in sorted(base):
        old, new = base[identity], head[identity]
        label = " ".join(identity)
        pairs = {"rustc": (old["rustc"], new["rustc"])}
        pairs.update((name, (old["tools"].get(name), new["tools"].get(name))) for name in TOOLCHAIN)
        pairs["server"] = tuple((report["server"] or {}).get("name") for report in (old, new))
        pairs[VERSIONS] = tuple(report["build_inputs_sha256"][VERSIONS] for report in (old, new))
        for name, (before, after) in pairs.items():
            if before != after:
                raise Incomparable(f"{label}: {name} differs: {before!r} and {after!r}")


def split(text):
    # Not splitlines(): that also splits where the compilers count no line.
    return text.removesuffix("\n").split("\n")


def significant(line):
    line = line.strip()
    return any(char.isalnum() for char in line) and not line.startswith("//")


def ignored(line):
    """Blank and comment lines: llvm-cov maps them along with the code around them."""
    line = line.strip()
    return not line or line.startswith("//")


def filler(line):
    return not ignored(line) and bool(FILLER.fullmatch(line))


class Blocks:
    """The bracketed blocks of one file, each named by (line, column) of its opening bracket."""

    def __init__(self, path, text):
        not_code = RUST_NOT_CODE if path.endswith(".rs") else NOT_CODE
        blank = not_code.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), text)
        # By line: the innermost block around it, the one that its first bracket closes, and
        # those that it leaves open. By block: the line that closes it.
        self.around, self.closes, self.opens, self.end = {}, {}, {}, {}
        stack = []
        for number, line in enumerate(split(blank), 1):
            leading = True
            for column, char in enumerate(line):
                if char in BRACKETS and stack and stack[-1][2] == BRACKETS[char]:
                    block = stack.pop()[:2]
                    self.end[block] = number
                    if leading:
                        self.closes.setdefault(number, block)
                elif not char.isspace():
                    if leading:
                        self.around[number] = stack[-1][:2] if stack else None
                    leading = False
                    if char in BRACKETS.values():
                        stack.append((number, column, char))
            self.around.setdefault(number, stack[-1][:2] if stack else None)
            self.opens[number] = [block[:2] for block in stack if block[0] == number]


def line_map(base, head):
    """{(path, line) on the base: (path, line) on the head}; lines count from 1."""
    return follow_blocks(match_text(base, head), base, head)[0]


def match_text(base, head):
    """The same map, by the text of the lines and their order alone."""
    old = {path: split(text) for path, text in base.items()}
    new = {path: split(text) for path, text in head.items()}
    matches = {}
    for path in old.keys() & new.keys():
        matcher = difflib.SequenceMatcher(None, old[path], new[path], autojunk=False)
        for start, target, size in matcher.get_matching_blocks():
            for offset in range(size):
                matches[path, start + offset + 1] = (path, target + offset + 1)

    # A renamed file, however short: the same text under one path less and one more.
    gone = {path: base[path] for path in old.keys() - new.keys()}
    came = {path: head[path] for path in new.keys() - old.keys()}
    for path, text in gone.items():
        targets = [target for target, other in came.items() if other == text]
        if len(targets) == 1 and list(gone.values()).count(text) == 1:
            for number in range(1, len(old[path]) + 1):
                matches[path, number] = (targets[0], number)

    # Moved code: a line that was removed once and added once, and its neighbours.
    taken = set(matches.values())

    def free(files, used):
        found = {}
        for path, lines in files.items():
            for number, line in enumerate(lines, 1):
                if (path, number) not in used and significant(line):
                    found.setdefault(line, []).append((path, number))
        return found

    removed, added = free(old, matches), free(new, taken)

    def block(source, target):
        pairs = [(source, target)]
        for step in (-1, 1):
            (path, number), (to_path, to_number) = source, target
            while True:
                number, to_number = number + step, to_number + step
                if not (0 < number <= len(old[path]) and 0 < to_number <= len(new[to_path])):
                    break
                if (path, number) in matches or (to_path, to_number) in taken:
                    break
                if old[path][number - 1] != new[to_path][to_number - 1]:
                    break
                pairs.append(((path, number), (to_path, to_number)))
        return pairs

    for line, origins in removed.items():
        targets = added.get(line, [])
        if len(origins) != 1 or len(targets) != 1:
            continue
        source, target = origins[0], targets[0]
        if source in matches or target in taken:
            continue
        pairs = block(source, target)
        # One line that looks alike in another file is no evidence of a move.
        size = sum(significant(old[path][number - 1]) for (path, number), _ in pairs)
        if source[0] != target[0] and size < 3:
            continue
        for before, after in pairs:
            matches[before] = after
            taken.add(after)
    return matches


def follow_blocks(matches, base, head):
    """The same map, but with each line without text of its own where its block went, and
    a second map: such lines of blocks that went nowhere known, to where their text matched,
    and block ends that contend for the same head end, to that end.

    Alone, such a line matches the end of any other block. Two blocks are the same one when
    the lines that open them are matched or, if both of those were edited, when a line
    directly inside the one is matched with a line directly inside the other.

    A block with neither has no known counterpart. An end of it whose text matched nothing
    either is in no map and counts as new, as any edited line does: if it still runs in
    another profile, its loss in one profile is not seen.
    """
    old = {path: split(text) for path, text in base.items()}
    new = {path: split(text) for path, text in head.items()}
    before = {path: Blocks(path, text) for path, text in base.items()}
    after = {path: Blocks(path, text) for path, text in head.items()}
    kept, shared = {}, {}
    for source, target in matches.items():
        line = old[source[0]][source[1] - 1]
        if filler(line):
            continue
        kept[source] = target
        outer, inner = before[source[0]].around[source[1]], after[target[0]].around[target[1]]
        if outer and inner and not ignored(line):
            shared.setdefault((source[0], outer), Counter())[target[0], inner] += 1
    taken = set(kept.values())

    def partner(path, block):
        """(path, block) on the head, or None."""
        opening = kept.get((path, block[0]))
        if opening:
            return opening[0], (opening[1], block[1])
        for (to_path, other), _ in shared.get((path, block), Counter()).most_common():
            if (to_path, other[0]) not in taken:
                return to_path, other
        return None

    def previous(lines, number):
        number -= 1
        while number and ignored(lines[number - 1]):
            number -= 1
        return number

    def follows(source, target):
        """Whether a line that closes no known block is still at the same place."""
        (path, number), (to_path, to_number) = source, target
        opened, other = before[path].opens[number], after[to_path].opens[to_number]
        pairs = zip(opened, other, strict=False)
        if any(partner(path, block) == (to_path, to) for block, to in pairs):
            return True
        if old[path][number - 1].strip()[0] in BRACKETS:
            # Only where the brackets do not balance is its text all there is to go by.
            return not (number in before[path].closes and to_number in after[to_path].closes)
        if old[path][number - 1].strip() == "{":
            # The statement that this bracket belongs to is on the line before it.
            line = (path, previous(old[path], number))
            return kept.get(line) == (to_path, previous(new[to_path], to_number))
        outer, inner = before[path].around[number], after[to_path].around[to_number]
        if outer and inner:
            return partner(path, outer) == (to_path, inner)
        return outer == inner

    unsure, collisions = {}, {}
    # Downwards, so that the line that opens a block is known before the one that closes it.
    for path in sorted(old):
        for number, line in enumerate(old[path], 1):
            if not filler(line):
                continue
            source, target = (path, number), matches.get((path, number))
            block = before[path].closes.get(number)
            same = partner(path, block) if block else None
            end = after[same[0]].end.get(same[1]) if same else None
            if end:
                target = (same[0], end)
                if new[target[0]][end - 1] != line:
                    continue
            elif not target or not follows(source, target):
                if target:
                    unsure[source] = target
                continue
            if target not in taken:
                kept[source] = target
                taken.add(target)
            elif end:
                collisions[source] = target
    return kept, {
        source: target for source, target in unsure.items() if target not in taken
    } | collisions


def locations(report):
    """{(path, line, last line, branch or None): count} of one report."""
    found = {}
    for path, record in report["files"].items():
        # A C branch needs its function's name only where one line has several: else a
        # rename would look like lost coverage.
        functions = {}
        if path.endswith(".c"):
            for key in record["branches"]:
                line, function, _ = C_BRANCH.fullmatch(key).groups()
                functions.setdefault(line, set()).add(function)
        for key, count in record["lines"].items():
            found[path, int(key), int(key), None] = count
        for key, count in record["branches"].items():
            if path.endswith(".rs"):
                line, column, last, end, outcome = RUST_BRANCH.fullmatch(key).groups()
                branch = f"columns {column}-{end} {outcome}"
            else:
                line, function, index = C_BRANCH.fullmatch(key).groups()
                last, branch = line, f"outcome {index}"
                if len(functions[line]) > 1:
                    branch = f"{function} {branch}"
            location = (path, int(line), int(last), branch)
            found[location] = max(found.get(location, 0), count)
    return found


def moved(location, matches):
    """Where a base location is on the head, or None when its lines are not all there."""
    path, first, last, branch = location
    start = matches.get((path, first))
    if not start:
        return None
    for offset in range(1, last - first + 1):
        if matches.get((path, first + offset)) != (start[0], start[1] + offset):
            return None
    return start[0], start[1], start[1] + last - first, branch


def compare(base, head, base_texts, head_texts, left=None, undecided=None):
    """Findings, each a dict; the two sides are what load() returned, with the same
    profiles except when the head adds C fixture coverage. Where the profiles are
    only a part of all, "left" gets the changed files that
    they cannot judge. "undecided" gets the lines, as findings are, that may have lost
    coverage: their text matches a line that ran, but whether the block is the same is
    not known. No finding, for a change that rewrites a tested block is a usual one."""
    by_text = match_text(base_texts, head_texts)
    matches, unsure = follow_blocks(by_text, base_texts, head_texts)
    lines = {path: split(text) for path, text in head_texts.items()}

    def skip(location):
        return location[3] is None and ignored(lines[location[0]][location[1] - 1])

    findings = []

    def finding(reason, profile, location, old=None):
        path, line, _, branch = location
        findings.append(
            {
                "reason": reason,
                "profile": profile,
                "path": path,
                "line": line,
                "branch": branch,
                "base": f"{old[0]}:{old[1]}" if old else None,
            }
        )

    known, hits, measured, doubts = set(), Counter(), {}, {}
    for identity in sorted(head):
        profile = " ".join(identity)
        after = locations(head[identity])
        for location, count in after.items():
            hits[location] += count
            measured.setdefault(location, []).append(profile)
        # A newly introduced suite can cover new code. Existing hits are checked
        # only against that suite's corresponding head profile.
        if identity not in base:
            continue
        for old, count in locations(base[identity]).items():
            maybe = unsure.get(old[:2]) if old[3] is None else None
            if maybe and count and not after.get((*maybe, maybe[1], None)):
                doubts.setdefault((maybe, old), []).append(profile)
            new = moved(old, matches)
            if not new or skip(new):
                continue
            known.add(new)
            if count and not after.get(new):
                reason = "lost coverage" if new in after else "no longer measured"
                finding(reason, profile, new, old)
    for location, profiles in measured.items():
        if location not in known and not hits[location] and not skip(location):
            finding("new and not covered", ", ".join(profiles), location)

    measured_paths = {location[0] for location in measured}
    for path, text in head_texts.items():
        if path in measured_paths or base_texts.get(path) == text:
            continue
        # A file of declarations only has nothing to run.
        if not has_body(path, text):
            continue
        if left is not None and not any(path in report["files"] for report in base.values()):
            left.append(path)
            continue
        finding("changed file is not measured", "all", (path, 0, 0, None))

    if undecided is not None:
        reported = {(item["path"], item["line"]) for item in findings}
        for (new, old), profiles in sorted(doubts.items(), key=lambda item: item[0][0]):
            if new not in reported:
                undecided.append(
                    {
                        "reason": "undecided, block rewritten: lost coverage or a new line",
                        "profile": ", ".join(profiles),
                        "path": new[0],
                        "line": new[1],
                        "branch": None,
                        "base": f"{old[0]}:{old[1]}",
                    }
                )
    return sorted(findings, key=lambda item: (item["path"], item["line"], item["profile"]))


def describe(item):
    branch = f" branch {item['branch']}" if item["branch"] else ""
    old = f" (base {item['base']})" if item["base"] else ""
    return f"{item['path']}:{item['line']}{branch}: {item['reason']}{old} [{item['profile']}]"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("base")
    comparison = commands.add_parser("compare")
    for side in ("base", "head"):
        comparison.add_argument(f"--{side}", type=Path, required=True)
        comparison.add_argument(f"--{side}-sha", required=True)
    comparison.add_argument("--output", type=Path)
    comparison.add_argument("--suite", choices=sorted(SUITES), default="all")
    args = parser.parse_args()
    result = {"error": None, "findings": [], "not_judged": [], "undecided": []}
    try:
        if args.command == "base":
            print(base_commit(os.environ))
            return 0
        result.update(base=args.base_sha, head=args.head_sha)
        base_texts, head_texts = sources(args.base_sha), sources(args.head_sha)
        base_profiles = profiles_for(args.base_sha, args.suite)
        head_profiles = profiles_for(args.head_sha, args.suite) | base_profiles
        base = load(args.base, args.base_sha, base_texts, base_profiles)
        head = load(args.head, args.head_sha, head_texts, head_profiles)
        check_environment(base, head)
        left = None if args.suite == "all" else result["not_judged"]
        result["findings"] = compare(base, head, base_texts, head_texts, left, result["undecided"])
    except (OSError, ValueError) as error:
        result["error"] = str(error)
    if args.command == "compare" and args.output:
        coverage.write(args.output, result)
    if result["error"]:
        print(f"coverage comparison: {result['error']}", file=sys.stderr)
        return 2
    for path in sorted(result["not_judged"]):
        print(f"{path}: changed, not measured by these profiles; CI Deep compares all of them")
    for item in result["undecided"] + result["findings"]:
        print(describe(item))
    print(
        f"coverage comparison: {len(result['findings'])} finding(s), "
        f"{len(result['undecided'])} undecided line(s)"
    )
    return 1 if result["findings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
