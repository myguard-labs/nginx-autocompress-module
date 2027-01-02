#!/usr/bin/env python3
# Copyright (C) 2026 Thijs Eilander
# SPDX-License-Identifier: BSD-2-Clause
"""Rules of this repository for .github/workflows/ that no off-the-shelf linter knows.

    ci/linter/workflow_policy.py runners     runner trust boundary + pool labels
    ci/linter/workflow_policy.py docs        README <-> workflows drift
    ci/linter/workflow_policy.py cadence     one PR entry point per member
    ci/linter/workflow_policy.py deep        CI Deep has every test
    ci/linter/workflow_policy.py secrets     a called workflow gets no secret

Without a name every check runs; lint-workflows.sh does that. Exit: 0 clean, 1 findings,
2 could not run.
"""

from __future__ import annotations

import fnmatch
import os
import pathlib
import re
import sys
import traceback

try:
    import yaml
except ModuleNotFoundError:  # pragma: no cover
    print(
        "workflow_policy: PyYAML not installed (apt-get install python3-yaml).\n"
        "  Refusing to run rather than degrading to a regex scan: every check\n"
        "  here was bypassable by VALID YAML while it parsed workflows by\n"
        "  regex, which is the vacuous-gate shape this file exists to prevent.",
        file=sys.stderr,
    )
    raise SystemExit(2) from None

# The tests point this at a tree of their own.
ROOT = pathlib.Path(
    os.environ.get("WORKFLOW_POLICY_ROOT") or pathlib.Path(__file__).resolve().parents[2]
)
WORKFLOWS = ROOT / ".github" / "workflows"


class PolicyError(Exception):
    """Could not run the check (exit 2) -- never confused with "clean"."""


# The one approved runner selector. With the repo variable POOL set, jobs run on the
# self-hosted runners, else on GitHub's. The value of POOL cannot be checked here.
# A pull request from a fork gets a hosted runner, as long as it leaves the workflows
# alone: GitHub runs its copy of them. So the approval setting for fork pull requests
# must be "all external contributors". That setting does not gate pull_request_target,
# which runs the fork's code with the secrets of this repository, so the ban in
# check_runners() is the only guard there.
APPROVED_SELECTOR = "${{ fromJSON(!github.event.pull_request.head.repo.fork && vars.POOL || '[\"ubuntu-latest\"]') }}"

HOSTED = re.compile(r"ubuntu-(?:latest|[0-9]+\.[0-9]+)")


def workflows() -> list[pathlib.Path]:
    """Every workflow file: GitHub reads .yml and .yaml alike."""
    return sorted(
        [*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")],
        key=lambda p: p.name,
    )


def load(path: pathlib.Path) -> dict:
    """Parse a workflow. A file that will not parse is exit 2, never clean."""
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise PolicyError(f"{path.name}: unparsable YAML: {exc}") from exc
    if not isinstance(doc, dict):
        raise PolicyError(f"{path.name}: top level is not a mapping")
    return doc


def events(doc: dict) -> set[str]:
    """The trigger names, from any of the three spellings of `on:`.

    PyYAML reads the bare key `on` as True (YAML 1.1).
    """
    node = doc.get("on", doc.get(True))
    if isinstance(node, str):
        return {node}
    if isinstance(node, list):
        return {str(e) for e in node}
    if isinstance(node, dict):
        return {str(k) for k in node}
    return set()


def jobs(doc: dict) -> list[tuple[str, dict]]:
    """(name, node) for every job. A non-mapping `jobs:` yields nothing."""
    node = doc.get("jobs")
    if not isinstance(node, dict):
        return []
    return [(str(k), v) for k, v in node.items() if isinstance(v, dict)]


def selector(node) -> str:
    """One string for a `runs-on:` node, so that a wrong list is one finding."""
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, list):
        return "[" + ", ".join(selector(v) for v in node) + "]"
    if isinstance(node, dict):
        return "{" + ", ".join(f"{k}: {selector(v)}" for k, v in node.items()) + "}"
    return str(node)


def report(name: str, errors: list[str], ok_msg: str) -> int:
    if errors:
        print(f"{name}: {len(errors)} finding(s)", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return 1
    print(f"{name}: {ok_msg}", flush=True)
    return 0


# --------------------------------------------------------------------------
# runners


def check_runners() -> int:
    errors: list[str] = []
    for path in workflows():
        doc = load(path)
        trigger = events(doc)

        # No use of it is safe here.
        if "pull_request_target" in trigger:
            errors.append(f"{path.name}: pull_request_target is forbidden")

        # Reachable from a pull request: a called workflow inherits the event of its caller.
        pr_reachable = bool(trigger & {"pull_request", "workflow_call"})

        wf_jobs = jobs(doc)
        if not wf_jobs:
            if pr_reachable:
                errors.append(f"{path.name}: PR-reachable workflow declares no jobs")
            continue
        for job, node in wf_jobs:
            # A call: the other file has its own runs-on.
            if "uses" in node:
                continue
            if "runs-on" not in node:
                # Only here is the runner a question of trust.
                if pr_reachable:
                    errors.append(f"{path.name}:{job} is PR-reachable and declares no runs-on")
                continue
            runner = selector(node["runs-on"])
            if runner == APPROVED_SELECTOR or HOSTED.fullmatch(runner):
                continue
            if pr_reachable:
                errors.append(
                    f"{path.name}:{job} has runs-on: {runner} -- must be "
                    "GitHub-hosted or the approved vars.POOL selector "
                    "(see APPROVED_SELECTOR in ci/linter/workflow_policy.py)"
                )
                continue
            # Not reachable from a pull request. Checked all the same: actionlint does not
            # read a selector that is an expression, and a wrong one is a job that never
            # starts, on a schedule that nobody watches.
            errors.append(
                f"{path.name}:{job} has runs-on: {runner} -- not the approved "
                "selector. This workflow is not PR-reachable, so the finding is "
                "about the SELECTOR SHAPE, not fork trust: nothing else "
                "validates it (actionlint skips non-literal runs-on) and a "
                "drifted selector is a job that never starts "
                "(see APPROVED_SELECTOR in ci/linter/workflow_policy.py)"
            )
    return report(
        "ci-runners",
        errors,
        "no pull_request_target; every runs-on is hosted or the vars.POOL selector",
    )


# --------------------------------------------------------------------------
# docs


# The start of the file, when it can be a block of settings.
FRONT_MATTER = re.compile(r"\A---[ \t]*\n(?![ \t]*\n)((?s:.*?))^(?:---|\.\.\.)[ \t]*$", re.M)
# Code and link definitions: they begin no paragraph.
NO_START = re.compile(r" {4}| {0,3}(?:\t|\[[^\]]+\]:)")
EMPTY_TITLE = re.compile(r"[ \t]*#(?:[ \t]+#*)?[ \t]*\n?")
ATX_HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]|$)")
UNDERLINE = re.compile(r" {0,3}(=+|-+)[ \t]*$")
THEMATIC_BREAK = re.compile(r" {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
RAW_TYPE_ONE_START = re.compile(r" {0,3}<(?:pre|script|style|textarea)(?=[ \t>]|$)", re.I)
# Block-level HTML runs through the next blank line, including any horizontal rule.
BLOCK_HTML = re.compile(
    r" {0,3}</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|col|"
    r"colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|"
    r"form|frame|frameset|h[1-6]|head|header|hr|html|iframe|legend|li|link|main|"
    r"menu|menuitem|nav|noframes|ol|optgroup|option|p|param|search|section|summary|"
    r"table|tbody|td|tfoot|th|thead|title|tr|track|ul|script|pre|style|textarea)"
    r"(?=[ \t]|/?>|$)",
    re.I,
)
# Code examples and comments are not prose.
NON_PROSE = re.compile(
    r"(?ms)^ {0,3}(([`~])\2{2,}).*?(?:^ {0,3}\1\2*[ \t]*$|\Z)"
    r"|(?<!`)(`+)(?!`).+?(?<!`)\3(?!`)"
    r"|<!--.*?(?:-->|\Z)"
    r"|^(?: {4}| {0,3}\t)[^\n]*"
    rf"|(?P<raw_type_one>(?i:^{RAW_TYPE_ONE_START.pattern}"
    r".*?(?:</(?:pre|script|style|textarea)>[^\n]*|\Z)))"
    r"|(?P<cdata>^ {0,3}<!\[CDATA\[.*?(?:\]\]>[^\n]*|\Z))"
    r"|(?P<processing>^ {0,3}<\?.*?(?:\?>[^\n]*|\Z))"
    r"|(?P<declaration>^ {0,3}<![A-Z].*?(?:>[^\n]*|\Z))"
    # Match the entire block so its literal tags cannot open another block.
    rf"|(?P<block_html>^(?i:{BLOCK_HTML.pattern})[^\n]*(?:\n(?![^\S\n]*$)[^\n]*)*)"
)
HTML_BLANK = re.compile(r"^\s*$")
NOT_PARAGRAPH = re.compile(
    r" {0,3}(?:>|(?P<marker>[-+*]|(?P<order>[0-9]{1,9})[.)])(?:[ \t]|$)"
    r"|<\?|<!|</?[A-Za-z][\w-]*(?:[ \t]+[^<>]*)?[ \t]*/?>[ \t]*$)",
    re.I,
)
# A dash followed by whitespace starts a list item, even in a table delimiter.
TABLE_DELIMITER = re.compile(r" {0,3}((?!-[ \t])[-:|][-:| \t]+)(?=\n|\Z)")
TABLE_ALIGNMENT = re.compile(r":?-+:?")
TABLE_PIPE = re.compile(r"(?<!\\)\|")
RAW_TYPE_ONE_END = re.compile(r"</(?:pre|script|style|textarea)>", re.I)
# These keep versions current and test nothing, so the README does not list them.
MAINTENANCE = {"bump.yml"}
FILENAME = r"[\w.-]+\.ya?ml"
ACTIONS = re.escape("https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows")
BADGE_LINE = re.compile(
    rf"(?m)^(?P<wrap>\[)?!\[[^\]\n]*\]\({ACTIONS}/({FILENAME})/badge\.svg\)"
    rf"(?(wrap)\]\({ACTIONS}/({FILENAME})\))[ \t]*$"
)
SIMPLE_LINK = re.compile(r"(?<![\\!])\[([^\[\]\\<>\n]+)\]\(([^()\s<>]+)\)")
DEFINITION = re.compile(rf"(?:\./)?\.github/workflows/({FILENAME})")


def is_table_header(header: str, text: str, next_line: int) -> bool:
    if "|" not in header or NO_START.match(header):
        return False
    delimiter = TABLE_DELIMITER.match(text, next_line)
    if delimiter is None:
        return False
    cells = delimiter[1].strip().removeprefix("|").removesuffix("|").split("|")
    columns = TABLE_PIPE.split(header.strip())
    count = len(columns) - (columns[0] == "") - (columns[-1] == "")
    return count == len(cells) and all(TABLE_ALIGNMENT.fullmatch(cell.strip()) for cell in cells)


def headings(text: str):
    """Yield start, end and level of each heading, marked with "#" or underlined."""
    offset = 0
    start = None  # of the paragraph that an underline would turn into a heading
    container = False
    raw_end = None
    lines = iter(re.findall(r".*\n|.+", text))
    for line in lines:
        end = offset + len(line)
        bare = line.rstrip("\n")
        if raw_end is None and RAW_TYPE_ONE_START.match(bare):
            raw_end = RAW_TYPE_ONE_END
        if raw_end is not None:
            if raw_end.search(bare):
                raw_end = None
            start, container = None, False
        elif atx := ATX_HEADING.match(bare):
            yield offset, end, len(atx[1])
            start, container = None, False
        elif start is not None and (under := UNDERLINE.match(bare)):
            yield start, end, 1 if under[1][0] == "=" else 2
            start = None
        elif not bare.strip(" \t") or THEMATIC_BREAK.match(bare):
            start, container = None, False
        elif BLOCK_HTML.match(bare):
            start, container, raw_end = None, False, HTML_BLANK
        elif (block := NOT_PARAGRAPH.match(bare)) and not (
            start is not None
            and block["marker"]
            and (
                not bare[block.end() :].strip(" \t")
                or (block["order"] is not None and int(block["order"]) != 1)
            )
        ):
            start, container = None, True
        elif is_table_header(bare, text, end):
            start, container = None, True
            end += len(next(lines, ""))  # Keep a single-column delimiter out of heading detection.
        elif start is None and not container and not NO_START.match(bare):
            start = offset
        offset = end


def top_section(text: str) -> slice:
    """Return where the text from the title to the next heading is; empty without a title."""
    found = headings(text)
    for start, body, level in found:
        # A heading without text shows nothing, so it is not the title.
        if level == 1 and not EMPTY_TITLE.fullmatch(text, start, body):
            return slice(body, next(found, (len(text),))[0])
    return slice(0)


def is_settings(text: str) -> bool:
    """Tell a block of YAML settings from ordinary text between two rules."""
    try:
        events = list(yaml.parse(text, Loader=yaml.SafeLoader))
    except (yaml.YAMLError, ValueError):
        # PyYAML raises ValueError when a Unicode escape is out of range.
        return False
    # The first two are the start of the stream and of the document.
    return len(events) > 2 and isinstance(events[2], yaml.MappingStartEvent)


def project_checks(text: str) -> tuple[set[str], list[tuple[str, str]]]:
    """Read the badge lines and simple inline links at the top of the README."""

    def blank(match: re.Match[str]) -> str:
        # Preserve these blocks for heading detection and the angle-bracket guard.
        if match.lastgroup == "block_html":
            return match[0]
        return re.sub(r"[^\n]", " ", match[0])

    def blank_blocks(match: re.Match[str]) -> str:
        # Inline code and indented lines can be part of a heading.
        return (
            blank(match) if match[1] or match[0].startswith("<!--") or match.lastgroup else match[0]
        )

    if (front := FRONT_MATTER.match(text)) and is_settings(front[1]):
        text = blank(front) + text[front.end() :]
    section = NON_PROSE.sub(blank, text)[top_section(NON_PROSE.sub(blank_blocks, text))]
    badges = BADGE_LINE.findall(section)
    prose = BADGE_LINE.sub("", section)
    if re.search(r"(?m)^ {0,3}(?:(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)+>", prose):
        return set(), []

    links: set[str] = set()

    def mask_link(link: re.Match[str]) -> str:
        label, url = link.groups()
        if (definition := DEFINITION.fullmatch(url)) and any(
            char.isprintable() and not char.isspace() for char in label
        ):
            links.add(definition[1])
            return "check"
        return ""

    remainder = SIMPLE_LINK.sub(mask_link, prose)
    # Spaced comparison operators inside a line are plain prose.
    remainder = re.sub(r"(?<=\S)[ \t]+[<>](?=[ \t]+\S)", "", remainder)
    # Other Markdown containers and complex links are outside this convention.
    if re.search(r"[\[\]<>`\\]|(?m:^[ \t:|-]*\|[ \t:|-]*$)", remainder):
        return set(), []
    return links, [(name, target) for _, name, target in badges]


def check_docs() -> int:
    """Check that the README exposes the CI status and every standalone check.

    Standard Markdown badge lines or README-relative workflow links count between the
    title and the next heading. Workflows with only `workflow_call` have no standalone
    status, and MAINTENANCE ones check nothing.
    """
    errors: list[str] = []
    readme = ROOT / "README.md"
    if not readme.is_file():
        print("docs-drift: no README.md", file=sys.stderr)
        return 2
    links, badge_routes = project_checks(readme.read_text(encoding="utf-8"))
    badges = {name for name, _ in badge_routes}
    destinations = {target for _, target in badge_routes if target}
    for name, target in badge_routes:
        if name == "ci.yml" and target != name:
            errors.append(f"README.md CI badge links to {target or 'nothing'}. Link it to ci.yml.")

    paths = workflows()
    names = {p.name for p in paths}
    triggers = {p.name: events(load(p)) for p in paths}
    own_runs = [
        name
        for name, trigger in triggers.items()
        if trigger not in ({"workflow_call"}, {"workflow_run"}) and name not in MAINTENANCE
    ]
    for name, trigger in triggers.items():
        if trigger == {"workflow_call"} and name in badges:
            errors.append(
                f"README.md has a badge for {name}, which only others call: it can "
                'only say "no status"'
            )
    for name in own_runs:
        if name == "ci.yml" and name not in badges:
            errors.append(
                f"{name} has runs of its own but no visible CI badge at the top of README.md"
            )
        elif name not in links and name not in badges:
            errors.append(
                f"{name} has runs of its own but no visible check link or badge "
                "at the top of README.md"
            )
    for ref in sorted((links | badges | destinations) - names):
        errors.append(
            f"README.md links to the workflow {ref}, which does not "
            "exist -- a dead link or a stale badge"
        )
    return report(
        "docs-drift",
        errors,
        f"{len(names)} workflow(s), a visible check for each of the {len(own_runs)} with its own runs",
    )


# --------------------------------------------------------------------------
# cadence


def check_cadence() -> int:
    """A `workflow_call` member carries no second entry point of its own.

    With `push:` or `pull_request:` it would run twice per change, under two concurrency
    keys that cannot cancel each other. `schedule:` is allowed.
    """
    errors: list[str] = []
    for path in workflows():
        trigger = events(load(path))
        if "workflow_call" not in trigger:
            continue
        for dupe in sorted(trigger & {"push", "pull_request"}):
            errors.append(
                f"{path.name} is a workflow_call member and also carries "
                f"`{dupe}:` -- it would run twice per change, on two "
                "concurrency keys that cannot cancel each other. Reach it "
                "from ci.yml only (schedule: is allowed)"
            )
    return report(
        "ci-cadence",
        errors,
        "every workflow_call member has ci.yml as its only PR entry point",
    )


# --------------------------------------------------------------------------
# deep

# Stages whose result depends on the server, so each must run on every one.
PER_SERVER = {"build", "test", "valgrind", "asan", "coverage"}
# Only a command at the start of a line: text in an echo does not run a stage.
RUN_STAGES_RE = re.compile(r"(?m)^[ \t]*(?:\./)?ci/run\.sh((?:[ \t]+[\w$-]+)*)")
DISPATCH_RE = re.compile(r"ci/tools/dispatch-run\.sh[ \t]+([\w.-]+\.ya?ml)")
# Not tests: CI Deep has no run of these to start.
NOT_TESTS = {"ci-deep.yml"} | MAINTENANCE


def _legs(node: dict) -> list[dict]:
    """The matrix values of each run of a job; one empty set without a matrix."""
    matrix = (node.get("strategy") or {}).get("matrix")
    if not isinstance(matrix, dict):
        return [{}]
    if "exclude" in matrix:
        raise PolicyError("matrix exclude is not supported here: leave the value out")
    if "include" in matrix and len(matrix) > 1:
        raise PolicyError("matrix include next to other keys is not supported here")
    legs = matrix.get("include")
    if isinstance(legs, list):
        return [leg for leg in legs if isinstance(leg, dict)]
    legs = [{}]
    for key, values in matrix.items():
        legs = [{**leg, key: value} for leg in legs for value in values]
    return legs


def _expand(value, leg: dict) -> str:
    """The text with the matrix values of one run of a job."""
    return re.sub(
        r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}",
        lambda m: str(leg.get(m.group(1), "")),
        str(value),
    )


def _runs(node: dict):
    """(server, run text) of every step of every run of a job, comments removed."""
    for leg in _legs(node):
        for step in node.get("steps") or []:
            if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                continue
            # The step's environment wins over that of its job.
            env = {**(node.get("env") or {}), **(step.get("env") or {})}
            env = {k: _expand(v, leg) for k, v in env.items()}
            run = re.sub(r"(?m)(^|[ \t])#.*", "", _expand(step["run"], leg))
            for key, value in env.items():
                run = re.sub(rf"\$(?:{key}\b|\{{{key}\}})", lambda _, v=value: v, run)
            yield env.get("NGINX", "mainline"), run


def _needs(node: dict) -> list[str]:
    """The jobs that a job waits for. A single one may be written without a list."""
    needs = node.get("needs") or []
    return [needs] if isinstance(needs, str) else needs


def _artifacts(node: dict, action: str):
    """(name, pattern, condition) of every upload or download step of every run of a job."""
    for leg in _legs(node):
        for step in node.get("steps") or []:
            if not isinstance(step, dict):
                continue
            if not str(step.get("uses", "")).startswith(f"actions/{action}-artifact@"):
                continue
            inputs = step.get("with") or {}
            name, pattern = (_expand(inputs.get(key) or "", leg) for key in ("name", "pattern"))
            if action == "upload" and not name:
                name = "artifact"  # what the action calls it
            yield name, pattern, step.get("if")


# Values that differ between jobs: a condition that reads one can have the same text in
# two jobs and still not be the same condition. The word is enough, so that github.job and
# toJSON(matrix) count too. One inside a string is a finding too many, not one too few.
JOB_VALUE_RE = re.compile(r"\b(?:env|job|matrix|needs|runner|steps|strategy)\b", re.IGNORECASE)


def _same(one, other) -> bool:
    """Whether two conditions, of jobs or of steps, surely give the same result."""
    return one == other and not JOB_VALUE_RE.search(str(one))


def _handover(deep: dict[str, dict]) -> list[str]:
    """A job that takes an artifact waits for the jobs that make it, and they make it then.

    A step that fails is not looked at: then the run is red with or without the artifact.
    """
    # The conditions of the steps that upload each artifact of each job.
    made: dict[str, dict[str, set]] = {}
    for job, node in deep.items():
        made[job] = {}
        for name, _, condition in _artifacts(node, "upload"):
            made[job].setdefault(name, set()).add(condition)
    errors: list[str] = []
    for job, node in deep.items():
        for name, pattern, condition in dict.fromkeys(_artifacts(node, "download")):
            # The action takes a name as it is, and reads a pattern only without a name.
            wanted = name or pattern
            if not wanted:
                errors.append(f"job {job} of ci-deep.yml downloads every artifact: name it")
                continue
            makers = {
                maker: [
                    n for n in names if (n == name if name else fnmatch.fnmatchcase(n, pattern))
                ]
                for maker, names in made.items()
            }
            if not any(makers.values()):
                errors.append(f"job {job} of ci-deep.yml downloads {wanted}, which no job uploads")
            for maker, found in makers.items():
                if not found:
                    continue
                if maker not in _needs(node):
                    errors.append(
                        f"job {job} of ci-deep.yml downloads {wanted} without needing {maker}"
                    )
                elif not _same(deep[maker].get("if"), node.get("if")):
                    errors.append(
                        f"job {maker} of ci-deep.yml does not have the condition of job {job}, "
                        f"which downloads {wanted}"
                    )
                errors += [
                    f"job {maker} of ci-deep.yml can leave out {artifact}, "
                    f"which job {job} downloads"
                    for artifact in found
                    # An upload without a condition is there for every download.
                    if not any(c is None or _same(c, condition) for c in made[maker][artifact])
                ]
    return errors


def _load_deep(path: pathlib.Path) -> dict:
    """A workflow of CI Deep. The server is read from jobs and steps only."""
    doc = load(path)
    env = doc.get("env") or {}
    if not isinstance(env, dict) or "NGINX" in env:
        raise PolicyError(f"{path.name}: a workflow-level env sets NGINX")
    return doc


def check_deep() -> int:
    """CI Deep, with the workflows that it starts, has every test: a release asks for it."""
    errors: list[str] = []
    stages = set(re.findall(r"(?m)^stage_(\w+)\(\)", (ROOT / "ci/run.sh").read_text()))
    servers = set(
        re.findall(r"(?m)^\s+(\w+)\) NGINX_RELEASE=", (ROOT / "ci/tools/env.sh").read_text())
    )
    if not stages or not servers:
        raise PolicyError("no stages in ci/run.sh, or no servers in ci/tools/env.sh")

    deep = dict(jobs(_load_deep(WORKFLOWS / "ci-deep.yml")))
    started: set[str] = set()
    all_jobs = list(deep.values())
    for job, node in deep.items():
        for _, run in _runs(node):
            names = DISPATCH_RE.findall(run)
            started |= set(names)
            # A cancel signals only the step's own process: see dispatch-run.sh.
            if names and not run.lstrip().startswith("exec ci/tools/dispatch-run.sh"):
                errors.append(f"job {job} of ci-deep.yml starts a run without exec")
    for name in sorted(started - NOT_TESTS):
        path = WORKFLOWS / name
        doc = _load_deep(path) if path.is_file() else {}
        if "workflow_dispatch" not in events(doc):
            errors.append(f"ci-deep.yml starts {name}, which cannot be started")
            continue
        # ci.yml is started for its badge. It does not stand in for the others.
        if name != "ci.yml":
            all_jobs += [node for _, node in jobs(doc)]

    found: dict[str, set[str]] = {}
    for node in all_jobs:
        for server, run in _runs(node):
            for words in RUN_STAGES_RE.findall(run):
                for stage in words.split():
                    found.setdefault(stage, set()).add(server)
    for stage in sorted(stages):
        if stage not in found:
            errors.append(f"stage {stage} of ci/run.sh is not in CI Deep")
        elif stage in PER_SERVER:
            for server in sorted(servers - found[stage]):
                errors.append(f"stage {stage} is not run on {server} in CI Deep")

    for job, node in jobs(load(WORKFLOWS / "ci.yml")):
        member = str(node.get("uses", "")).rpartition("/")[2]
        if member not in started:
            errors.append(f"job {job} of ci.yml is not started by CI Deep")

    if "ci.yml" not in started:
        errors.append("ci.yml is not started by CI Deep")

    # The job that says a run was complete must wait for every other job.
    needs = _needs(deep.get("complete") or {})
    for job in sorted(set(deep) - {"complete"} - set(needs)):
        errors.append(f"job complete of ci-deep.yml does not need {job}")
    if "complete" not in deep:
        errors.append("ci-deep.yml has no job complete")

    # CI runs last and alone, so it waits for every other job.
    needs = _needs(deep.get("ci") or {})
    for job in sorted(set(deep) - {"complete", "ci"} - set(needs)):
        errors.append(f"job ci of ci-deep.yml does not need {job}")
    errors += _handover(deep)

    return report(
        "ci-deep",
        errors,
        f"CI Deep has {len(stages)} stages, on {len(servers)} servers where it matters",
    )


# --------------------------------------------------------------------------
# secrets


# An expression, then inside it a named secret or a string literal to skip.
EXPRESSION_RE = re.compile(r"\$\{\{((?:'[^']*'|[^'}]|\}(?!\}))*)\}\}")
SECRET_REF_RE = re.compile(
    r"(?<![\w.-])secrets\s*(?:\.\s*([A-Za-z_]\w*)|\[\s*'([^']*)'\s*\])|'[^']*'",
    re.IGNORECASE,
)


def _strings(node):
    """Every string value in a YAML node. YAML comments are not values."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, (dict, list)):
        for value in node.values() if isinstance(node, dict) else node:
            yield from _strings(value)


def _secret_refs(doc: dict) -> set[str]:
    """Names read as `secrets.NAME` or `secrets['NAME']` in any expression."""
    names: set[str] = set()
    for text in _strings(doc):
        for expression in EXPRESSION_RE.findall(text):
            for match in SECRET_REF_RE.finditer(expression):
                name = match.group(1) or match.group(2)
                if name:
                    names.add(name)
    return names


def check_secrets() -> int:
    """A called workflow gets and reads no secret.

    No job here needs one. The first that does has to change this rule, where a
    reviewer sees it. GITHUB_TOKEN is always supplied and is not one of them.
    """
    errors: list[str] = []
    members = 0
    for path in workflows():
        doc = load(path)
        for job, node in jobs(doc):
            if "uses" in node and "secrets" in node:
                errors.append(f"{path.name} job `{job}` passes `secrets:` to what it calls")
        if "workflow_call" not in events(doc):
            continue
        members += 1
        trigger = doc.get("on", doc.get(True))
        call = trigger["workflow_call"] if isinstance(trigger, dict) else None
        if call is not None and not isinstance(call, dict):
            raise PolicyError(f"{path.name}: workflow_call is not a mapping")
        if call and "secrets" in call:
            errors.append(f"{path.name} declares `secrets:` under workflow_call")
        for name in sorted(_secret_refs(doc)):
            if name.upper() != "GITHUB_TOKEN":
                errors.append(f"{path.name} is called and reads secret `{name}`")
    return report(
        "ci-secrets",
        errors,
        f"{members} called workflow(s), none gets or reads a secret",
    )


COMMANDS = {
    "runners": check_runners,
    "docs": check_docs,
    "cadence": check_cadence,
    "deep": check_deep,
    "secrets": check_secrets,
}


def main(argv: list[str]) -> int:
    if len(argv) > 2 or (len(argv) == 2 and argv[1] not in COMMANDS):
        print(f"usage: {argv[0]} [{'|'.join(COMMANDS)}]", file=sys.stderr)
        return 2
    if not WORKFLOWS.is_dir():
        print(f"no {WORKFLOWS} -- wrong tree?", file=sys.stderr)
        return 2
    results = []
    for name in argv[1:] or COMMANDS:
        try:
            results.append(COMMANDS[name]())
        except PolicyError as exc:
            # 2, not 1: the check did not run, so it can claim nothing about the tree.
            print(f"workflow_policy: {name}: {exc}", file=sys.stderr, flush=True)
            results.append(2)
        except Exception:
            # A crash is no finding, and the other checks still run.
            traceback.print_exc()
            print(f"workflow_policy: {name}: crashed", file=sys.stderr, flush=True)
            results.append(2)
    return 2 if 2 in results else max(results)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
