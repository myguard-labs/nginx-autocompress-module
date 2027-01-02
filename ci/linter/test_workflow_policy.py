#!/usr/bin/env python3
"""The checks of workflow_policy.py, each on short workflows that are wrong or right.

Every case is a tree of its own in a temporary directory, never in
.github/workflows/ of this repository. selftest.sh runs this file.
"""

import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

import yaml

SCRIPT = pathlib.Path(__file__).resolve().with_name("workflow_policy.py")


def workflow(on, jobs=None):
    """A workflow; `on` and `jobs` are YAML text."""
    jobs = jobs or "  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make\n"
    return f"name: x\non: {on}\njobs:\n{jobs}"


def job(name="a", runs_on="ubuntu-latest", run="make"):
    return f"  {name}:\n    runs-on: {runs_on}\n    steps:\n      - run: {run}\n"


def call(name, member, extra=""):
    return f"  {name}:\n    uses: ./.github/workflows/{member}\n{extra}"


ACTIONS = "https://github.com/myguard-labs/nginx-autocompress-module/actions/workflows"


def badge(name, target=None):
    image = f"![x]({ACTIONS}/{name}/badge.svg)"
    target = name if name == "ci.yml" and target is None else target
    return f"[{image}]({ACTIONS}/{target})\n" if target else f"{image}\n"


SELF_HOSTED = "[self-hosted, builder02]"
POOL = "${{ fromJSON(!github.event.pull_request.head.repo.fork && vars.POOL || '[\"ubuntu-latest\"]') }}"
SCHEDULE = "{schedule: [{cron: '0 4 * * 1'}]}"
MEMBER = workflow("{workflow_call: {}}")


class Case(unittest.TestCase):
    def policy(self, command, files):
        """Run one check on a tree; a name that ends in .yml or .yaml is a workflow."""
        with tempfile.TemporaryDirectory() as root:
            workflows = pathlib.Path(root, ".github/workflows")
            workflows.mkdir(parents=True)
            for name, text in files.items():
                flow = "/" not in name and name.endswith((".yml", ".yaml"))
                path = workflows / name if flow else pathlib.Path(root, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                if name == "README.md" and not re.match(r" {0,3}#\s", text):
                    text = f"# Example\n\n{text}"
                path.write_text(text, encoding="utf-8")
            done = subprocess.run(
                [sys.executable, str(SCRIPT), *command.split()],
                env={**os.environ, "WORKFLOW_POLICY_ROOT": root},
                capture_output=True,
                text=True,
                timeout=60,
            )
        return done.returncode, done.stdout + done.stderr

    def clean(self, command, files, text):
        status, out = self.policy(command, files)
        self.assertEqual((status, text in out), (0, True), out)

    def findings(self, command, files, *texts):
        """Exactly these findings, one line each."""
        status, out = self.policy(command, files)
        lines = out.splitlines()
        self.assertEqual(status, 1, out)
        self.assertTrue(lines[0].endswith(f": {len(texts)} finding(s)"), out)
        self.assertEqual(len(lines), len(texts) + 1, out)
        for text in texts:
            self.assertEqual(sum(text in line for line in lines[1:]), 1, f"{text}\n{out}")

    def broken(self, command, files, text):
        """Could not run: status 2, never clean."""
        status, out = self.policy(command, files)
        self.assertEqual((status, text in out), (2, True), out)
        self.assertNotIn("Traceback", out)
        self.assertNotIn("crashed", out)


class Runners(Case):
    def test_clean(self):
        jobs = job() + job("b", "ubuntu-24.04") + job("c", POOL) + call("d", "m.yml")
        files = {"ci.yml": workflow("{pull_request: }", jobs)}
        self.clean("runners", files, "every runs-on is hosted or the vars.POOL selector")

    def test_pool_without_the_fork_condition(self):
        runner = "${{ fromJSON(vars.POOL || '[\"ubuntu-latest\"]') }}"
        self.findings(
            "runners",
            {"x.yml": workflow("{pull_request: }", job("evil", runner))},
            "x.yml:evil has runs-on",
        )

    def test_every_spelling_of_on_reaches_the_pool(self):
        for on in (
            "pull_request",
            "[pull_request]",
            "{pull_request: }",
            "workflow_call",
        ):
            with self.subTest(on=on):
                self.findings(
                    "runners",
                    {"x.yml": workflow(on, job("evil", SELF_HOSTED))},
                    "x.yml:evil has runs-on: [self-hosted, builder02] -- must be",
                )

    def test_yaml_extension(self):
        self.findings(
            "runners",
            {"probe.yaml": workflow("{pull_request: }", job("evil", SELF_HOSTED))},
            "probe.yaml:evil has runs-on",
        )

    def test_pull_request_target(self):
        self.findings(
            "runners",
            {"x.yml": workflow("[pull_request_target]")},
            "x.yml: pull_request_target is forbidden",
        )

    def test_no_jobs(self):
        self.findings(
            "runners",
            {"x.yml": "on: pull_request\n"},
            "x.yml: PR-reachable workflow declares no jobs",
        )

    def test_no_runs_on(self):
        self.findings(
            "runners",
            {"x.yml": workflow("pull_request", "  a:\n    steps: []\n")},
            "x.yml:a is PR-reachable and declares no runs-on",
        )

    # actionlint does not read a selector that is an expression, so one that no fork
    # can reach is checked too: a mistyped label queues for ever.
    def test_schedule_only(self):
        typo = """${{ fromJSON('["self-hosted","buidler02"]') }}"""
        self.findings(
            "runners",
            {"nightly.yml": workflow(SCHEDULE, job("soak", typo))},
            'nightly.yml:soak has runs-on: ${{ fromJSON(\'["self-hosted","buidler02"]\') }}'
            " -- not the approved selector",
        )
        self.clean("runners", {"nightly.yml": workflow(SCHEDULE, job("soak", POOL))}, "hosted")


class Docs(Case):
    CI = workflow("{pull_request: }")

    def test_clean(self):
        files = {"ci.yml": self.CI, "README.md": badge("ci.yml")}
        self.clean("docs", files, "a visible check for each of the 1 with its own runs")

    def test_top_can_link_to_workflow_definitions(self):
        files = {
            "ci.yml": self.CI,
            "nightly.yml": workflow(SCHEDULE),
            "README.md": badge("ci.yml")
            + "\n- Check [(Nightly)](.github/workflows/nightly.yml).\n",
        }
        self.clean("docs", files, "a visible check for each of the 2")

    def test_top_accepts_comparisons_in_prose(self):
        link = "[Nightly](.github/workflows/nightly.yml)"
        for prose in (
            f"Expected duration < 10 minutes.\nCheck again if it takes > 20 minutes.\n{link}\n",
            f"{link} > 20 minutes.\n",
            f"- {link} > 20 minutes.\n",
            f"Expected duration < {link}\n",
        ):
            with self.subTest(prose=prose):
                files = {
                    "ci.yml": self.CI,
                    "nightly.yml": workflow(SCHEDULE),
                    "README.md": badge("ci.yml") + "\n" + prose,
                }
                self.clean("docs", files, "a visible check for each of the 2")

    def test_top_accepts_plain_alternate_spellings(self):
        for readme in (
            "   #\tExample ###\n\n[Nightly](.github/workflows/nightly.yml)\n",
            "- Check [Nightly](./.github/workflows/nightly.yml).\n",
            "Scheduled | [Nightly](.github/workflows/nightly.yml)\n",
            "Example `[Other](.github/workflows/gone.yml)`\n"
            "[Nightly](.github/workflows/nightly.yml)\n",
        ):
            with self.subTest(readme=readme):
                self.clean(
                    "docs",
                    {"nightly.yml": workflow(SCHEDULE), "README.md": readme},
                    "a visible check",
                )

    def test_ci_badge_click_opens_ci(self):
        for image, destination in (
            (badge("ci.yml", "nightly.yml"), "nightly.yml"),
            (f"![CI]({ACTIONS}/ci.yml/badge.svg)\n", "nothing"),
        ):
            with self.subTest(destination=destination):
                files = {
                    "ci.yml": self.CI,
                    "nightly.yml": workflow(SCHEDULE),
                    "README.md": image + "\n[Nightly](.github/workflows/nightly.yml)\n",
                }
                self.findings("docs", files, f"CI badge links to {destination}")

    def test_ci_requires_its_image_badge(self):
        for readme in (
            "[CI](.github/workflows/ci.yml)\n",
            f"[CI]({ACTIONS}/ci.yml/badge.svg)\n",
            "![CI](https://github.com/other/project/actions/workflows/ci.yml/badge.svg)\n",
        ):
            with self.subTest(readme=readme):
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "README.md": readme},
                    "ci.yml has runs of its own but no visible CI badge",
                )

    def test_no_badge(self):
        path = ".github/workflows/nightly.yml"
        for readme in (
            f"`{path}`\n",
            f"[Nightly]<!-- separator -->({path})\n",
            f"<!-- [Nightly]({path}) -->\n",
            f"## Usage\n\n[Nightly]({path})\n",
            f"   ## Usage ###\n\n[Nightly]({path})\n",
            f"##\tUsage\n\n[Nightly]({path})\n",
            f"##\n\n[Nightly]({path})\n",
            f"\\[Nightly]({path})\n",
            f"[Nightly\\]({path})\n",
            f"![Example [Nightly]({path})](example.svg)\n",
            f"| Check |\n| --- |\n| Label | [Nightly]({path}) |\n",
            f"<div>\n[Nightly]({path})\n</div>\n",
            f"> [Nightly]({path})\n",
            f"- > Check [Nightly]({path})\n",
            f"1. > Check [Nightly]({path})\n",
            f"- - > Check [Nightly]({path})\n",
            f"- 1. + > Check [Nightly]({path})\n",
        ):
            with self.subTest(readme=readme):
                self.findings(
                    "docs",
                    {"nightly.yml": workflow(SCHEDULE), "README.md": readme},
                    "nightly.yml has runs of its own but no visible check link or badge",
                )

    def test_yaml_extension(self):
        self.findings(
            "docs",
            {"probe.yaml": self.CI, "README.md": "nothing\n"},
            "probe.yaml has runs of its own but no visible check link or badge",
        )

    def test_stale_badge(self):
        for stale, errors in (
            (badge("gone.yml"), ()),
            ("[Gone](.github/workflows/gone.yml)\n", ()),
            ("[Gone](./.github/workflows/gone.yml)\n", ()),
            (badge("ci.yml", "gone.yml"), ("CI badge links to gone.yml",)),
        ):
            with self.subTest(stale=stale):
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "README.md": badge("ci.yml") + stale},
                    "links to the workflow gone.yml, which does not exist",
                    *errors,
                )

    def test_called_workflows_and_reactions_need_no_badge(self):
        files = {
            "ci.yml": self.CI,
            "member.yml": MEMBER,
            "note.yml": workflow("{workflow_run: {workflows: [x]}}"),
            "README.md": badge("ci.yml"),
        }
        self.clean("docs", files, "3 workflow(s), a visible check for each of the 1")

    def test_the_version_bump_needs_no_badge(self):
        files = {
            "ci.yml": self.CI,
            "bump.yml": workflow(SCHEDULE),
            "README.md": badge("ci.yml"),
        }
        self.clean("docs", files, "2 workflow(s), a visible check for each of the 1")

    def test_badges_below_the_next_heading_do_not_count(self):
        for heading in ("## Project checks", "### Checks", "# Second title"):
            with self.subTest(heading=heading):
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "README.md": f"Intro.\n\n{heading}\n\n{badge('ci.yml')}"},
                    "ci.yml has runs of its own but no visible CI badge at the top of README.md",
                )

    # "./README.md" is written as it is: no title is put in front of it.
    def test_badges_below_an_underlined_heading_do_not_count(self):
        ci = badge("ci.yml")
        for readme in (
            f"# Title\n\nIntro.\n\nChecks\n---\n\n{ci}",
            f"# Title\n\nChecks\n===\n\n{ci}",
            f"# Title\n\n  Two lines of\nheading\n  -  \n{ci}",
            f"Title\n===\n\nChecks\n---\n\n{ci}",
            # The badge line is itself the text of the heading.
            f"# Title\n\n{ci}---\n",
            # A heading of the second level is no title.
            f"Checks\n---\n\n{ci}",
            # Inline code is text, and a heading ends the paragraph that code began in.
            f"# Title\n\n`Checks`\n---\n\n{ci}",
            f"# Title\n\n`Checks\n---\nof` the code\n\n{ci}",
            # An indented line goes on with the paragraph above it.
            f"# Title\n\nChecks\n    of the code\n---\n\n{ci}",
            # An empty heading is no title, but it does end the top.
            f"#\n\n{ci}",
            f"# Title\n\n#\n\n{ci}",
        ):
            with self.subTest(readme=readme):
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "./README.md": readme},
                    "ci.yml has runs of its own but no visible CI badge at the top of README.md",
                )

    def test_empty_list_item_does_not_interrupt_setext_paragraph(self):
        for marker in ("+", "  * \t", "1.", "1) "):
            with self.subTest(marker=marker):
                readme = f"# Project\n\nChecks\n{marker}\n===\n\n{badge('ci.yml')}"
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "README.md": readme},
                    "ci.yml has runs of its own but no visible CI badge at the top of README.md",
                )

    def test_nbsp_does_not_end_setext_paragraph(self):
        readme = f"# Project\n\nChecks\n\u00a0\n===\n\n{badge('ci.yml')}"
        self.findings(
            "docs",
            {"ci.yml": self.CI, "README.md": readme},
            "ci.yml has runs of its own but no visible CI badge at the top of README.md",
        )

    def test_blank_line_and_list_items_keep_badge_section(self):
        for body in (
            "Checks\n\n===",
            "Checks\n \t\n===",
            "Checks\n+ details\n===",
            "Checks\n1) details\n===",
            "+\n===",
            "1.\n===",
        ):
            with self.subTest(body=body):
                readme = f"# Project\n\n{body}\n\n{badge('ci.yml')}"
                self.clean("docs", {"ci.yml": self.CI, "README.md": readme}, "a visible check")

    def test_inline_html_setext_heading_ends_badge_section(self):
        ci = badge("ci.yml")
        for heading in ("<span>Checks</span>", "<em>Checks</em>", "Checks"):
            with self.subTest(heading=heading):
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "./README.md": f"{heading}\n===\n\n# Later\n\n{ci}"},
                    "ci.yml has runs of its own but no visible CI badge at the top of README.md",
                )
        self.clean(
            "docs",
            {"ci.yml": self.CI, "./README.md": f"<div>Checks</div>\n===\n\n# Later\n\n{ci}"},
            "a visible check",
        )
        self.clean(
            "docs",
            {"ci.yml": self.CI, "./README.md": f"<span>Title</span>\n===\n\n{ci}\n# Later\n"},
            "a visible check",
        )

    def test_thematic_break_in_html_is_literal_before_title(self):
        readme = f"<div>\n***\nExample\n===\n</div>\n\n# Project\n\n{badge('ci.yml')}"
        self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_slash_after_block_tag_requires_a_closing_angle_bracket(self):
        body = f"# Project\n\n{badge('ci.yml')}"
        self.clean(
            "docs",
            {"ci.yml": self.CI, "./README.md": f"<div/example>\n{body}"},
            "1 workflow(s), a visible check for each of the 1",
        )
        for opening in ("<div/>", "<div>", '<div class="example">', "</div>", "<div"):
            with self.subTest(opening=opening):
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "./README.md": f"{opening}\n{body}"},
                    "ci.yml has runs of its own but no visible CI badge at the top of README.md",
                )

    def test_html_block_tag_separators(self):
        body = f"# Project\n\n{badge('ci.yml')}"
        missing_badge = "ci.yml has runs of its own but no visible CI badge at the top of README.md"
        # Java CommonMark 0.22.0 shows the H1 after NBSP. MarkdownIt 4.2.0 hides it.
        for tag in ("div", "pre"):
            with self.subTest(tag=tag, separator="NBSP"):
                readme = f'<{tag}\u00a0class="example">\n{body}'
                self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")
            for separator in (" ", "\t"):
                with self.subTest(tag=tag, separator=separator):
                    readme = f'<{tag}{separator}class="example">\n{body}'
                    self.findings("docs", {"ci.yml": self.CI, "./README.md": readme}, missing_badge)

    def test_complete_html_tag_separators(self):
        body = f"# Project\n\n{badge('ci.yml')}\n"
        for markup in ('<span\u00a0class="example">', "</span\u00a0>"):
            with self.subTest(markup=markup):
                readme = f"{body}{markup}\n===\n"
                self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")
        for markup in ('<span class="example">', '<span\tclass="example">', "</span\t>"):
            with self.subTest(markup=markup):
                readme = f"{body}{markup}\n===\n"
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "./README.md": readme},
                    "ci.yml has runs of its own but no visible CI badge at the top of README.md",
                )

    def test_leading_pipe_setext_heading_ends_badge_section(self):
        readme = f"# Project\n\n| Title\n===\n\n{badge('ci.yml')}"
        self.findings(
            "docs",
            {"ci.yml": self.CI, "./README.md": readme},
            "ci.yml has runs of its own but no visible CI badge at the top of README.md",
        )

    def test_leading_pipe_paragraph_without_underline_keeps_badge_section(self):
        readme = f"# Project\n\n| Text\n\n{badge('ci.yml')}"
        self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_leading_pipe_table_is_not_a_setext_title(self):
        table = "| Name | Status |\n| --- | --- |\n| Build | Ready |\n===\n"
        readme = f"{table}\n# Project\n\n{badge('ci.yml')}"
        self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_table_without_leading_pipes_is_not_a_setext_title(self):
        table = "Name | Status\n--- | ---\nBuild | Ready\n===\n"
        readme = f"{table}\n# Project\n\n{badge('ci.yml')}"
        self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_table_with_escaped_pipe_or_one_column_is_not_a_setext_title(self):
        for table in (
            "Build \\| Test | Status\n:--- | ---: |\nBuild | Ready\n===\n",
            "| Name |\n---\nBuild\n===\n",
        ):
            with self.subTest(table=table):
                readme = f"{table}\n# Project\n\n{badge('ci.yml')}"
                self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_mismatched_table_columns_preserve_setext_title(self):
        paragraph = "Name | Status\n--- | --- | ---\nBuild | Ready\n===\n"
        readme = f"{paragraph}\n# Project\n\n{badge('ci.yml')}"
        self.findings(
            "docs",
            {"ci.yml": self.CI, "./README.md": readme},
            "ci.yml has runs of its own but no visible CI badge at the top of README.md",
        )

    def test_raw_pre_blank_line_does_not_create_title(self):
        ci = badge("ci.yml")
        self.clean(
            "docs",
            {"ci.yml": self.CI, "./README.md": f"<pre>\n\nExample\n===\n</pre>\n# Project\n\n{ci}"},
            "a visible check",
        )

    def test_pre_inside_div_ends_at_blank_line(self):
        ci = badge("ci.yml")
        for html in ("<div>\n<pre>", "<div>"):
            with self.subTest(html=html):
                readme = f"{html}\n\n# Project\n\n{ci}"
                self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_comment_opener_inside_raw_block_does_not_hide_close(self):
        readme = f"<style>\n<!--\n</style>\n-->\n\n# Project\n\n{badge('ci.yml')}"
        self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_delimited_html_does_not_create_title(self):
        for opening, closing in (("<![CDATA[", "]]>"), ("<?fixture", "?>"), ("<!DOCTYPE", ">")):
            with self.subTest(opening=opening):
                readme = (
                    f"{opening}\n\nExample\n=======\n{closing}\n\n# Project\n\n{badge('ci.yml')}"
                )
                self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_raw_type_one_terminators(self):
        ci = badge("ci.yml")
        for opening in ("pre", "script", "style", "textarea"):
            for closing in ("pre", "script", "style", "textarea", "div"):
                for suffix in (">", " >"):
                    with self.subTest(opening=opening, closing=closing, suffix=suffix):
                        readme = (
                            f"<{opening}>\n</{closing.upper()}{suffix}\n\n"
                            f"Literal\n===\n</{opening}>\n# Project\n\n{ci}"
                        )
                        files = {"ci.yml": self.CI, "./README.md": readme}
                        if closing != "div" and suffix == ">":
                            self.findings(
                                "docs",
                                files,
                                "ci.yml has runs of its own but no visible CI badge at the top of README.md",
                            )
                        else:
                            self.clean("docs", files, "a visible check")

    def test_ordered_continuation_setext_heading_ends_badge_section(self):
        ci = badge("ci.yml")
        self.findings(
            "docs",
            {"ci.yml": self.CI, "./README.md": f"# Project\n\nChecks\n2. Integration\n---\n\n{ci}"},
            "ci.yml has runs of its own but no visible CI badge at the top of README.md",
        )

    def test_underlined_title_has_a_top(self):
        ci = badge("ci.yml")
        for readme in (
            f"Title\n===\n\n{ci}",
            f"A title of\ntwo lines\n=\n{ci}\nChecks\n---\n",
            f"`title`\n===\n\n{ci}",
            # The last mark closes the heading, the one before it is the title.
            f"# # #\n\n{ci}",
        ):
            with self.subTest(readme=readme):
                self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_an_empty_heading_is_no_title(self):
        ci = badge("ci.yml")
        for empty in ("#", "# ", "# #", "# <!-- note -->"):
            readme = f"{empty}\n\n# `title`\n\n{ci}"
            with self.subTest(readme=readme):
                self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_text_between_two_rules_is_no_front_matter(self):
        ci = badge("ci.yml")
        for readme in (
            f"---\nWelcome.\n\n# Title\n\n{ci}\n---\n",
            f"---\n# Title\n\n{ci}\n---\n",
            f"---\nNote: this is no YAML: at all\n\n# Title\n\n{ci}\n---\n",
        ):
            with self.subTest(readme=readme):
                self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_rules_and_front_matter_are_no_headings(self):
        ci = badge("ci.yml")
        for before in (
            "Intro.\n\n---\n",
            "Intro.\n\n- - -\n",
            "***\n---\n",
            "- item\n---\n",
            "- item\ncontinued\n---\n",
            "```\ncode\n```\n---\n",
            "    code\n---\n",
            # Only a line feed ends a line, not one of the other separators of Unicode.
            "Intro.\u2028# no heading\n",
            "Intro.\f# no heading\n",
        ):
            readmes = (
                f"# Title\n\n{before}\n{ci}",
                f"---\ntitle: x\n# note\n---\n\n# Title\n\n{ci}",
            )
            for readme in readmes:
                with self.subTest(readme=readme):
                    self.clean(
                        "docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check"
                    )

    def test_front_matter_unicode_escape(self):
        ci = badge("ci.yml")
        for escape in (r"\U00110000", r"\U00010000"):
            with self.subTest(escape=escape):
                readme = f'---\ntitle: "{escape}"\n---\n\n# Project\n\n{ci}'
                self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_deeply_nested_front_matter(self):
        nested = "[" * 2000 + "]" * 2000
        readme = f"---\na: {nested}\n# note\n---\n\n# Title\n\n{badge('ci.yml')}"
        self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_a_rule_does_not_hide_a_link_definition(self):
        for text in ("[ci]: .github/workflows/ci.yml\n", "Text.\n\n[ci]: x\n[b]: y\n"):
            readme = f"# Title\n\n{badge('ci.yml')}\n{text}---\n"
            with self.subTest(readme=readme):
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "./README.md": readme},
                    "ci.yml has runs of its own but no visible CI badge at the top of README.md",
                )
        # Below text it is no definition, so the rule makes a heading of both lines.
        readme = f"# Title\n\n{badge('ci.yml')}\nText\n[ci]: x\n---\n"
        self.clean("docs", {"ci.yml": self.CI, "./README.md": readme}, "a visible check")

    def test_badge_of_a_called_workflow(self):
        self.findings(
            "docs",
            {
                "ci.yml": self.CI,
                "member.yml": MEMBER,
                "README.md": badge("ci.yml") + badge("member.yml"),
            },
            "badge for member.yml, which only others call",
        )

    def test_badge_that_is_only_text(self):
        url = f"{ACTIONS}/ci.yml/badge.svg"
        for where, text in (
            ("span", f"Write `![CI]({url})` for the badge.\n"),
            ("block", f"```text\n{url}\n```\n"),
            # Only a fence at least as long closes the block.
            ("fence", f"~~~~text\n~~~\n![CI]({url})\n~~~~\n"),
            ("comment", f"<!--\n![CI]({url})\n-->\n"),
        ):
            with self.subTest(where=where):
                self.findings(
                    "docs",
                    {"ci.yml": self.CI, "README.md": text},
                    "ci.yml has runs of its own but no visible CI badge",
                )

    def test_no_readme(self):
        self.broken("docs", {"ci.yml": self.CI}, "no README.md")


class Cadence(Case):
    def test_second_trigger(self):
        for trigger in ("push", "pull_request"):
            with self.subTest(trigger=trigger):
                self.findings(
                    "cadence",
                    {"b.yml": workflow(f"{{workflow_call: {{}}, {trigger}: }}")},
                    f"b.yml is a workflow_call member and also carries `{trigger}:`",
                )

    def test_schedule_is_allowed(self):
        files = {"b.yml": workflow("{workflow_call: {}, schedule: [{cron: '0 3 * * 1'}]}")}
        self.clean("cadence", files, "every workflow_call member")


class Deep(Case):
    """A tree with one stage, one server and one workflow that ci.yml calls."""

    def tree(self, **change):
        def start(name, run=None):
            return job(name, run=run or f"exec ci/tools/dispatch-run.sh {name}.yml")

        needs = "  complete:\n    needs: [ci, build]\n    runs-on: ubuntu-latest\n"
        files = {
            "ci/run.sh": "stage_build() {\n    true\n}\n",
            "ci/tools/env.sh": "    mainline) NGINX_RELEASE=1 ;;\n",
            "ci.yml": workflow("{pull_request: , workflow_dispatch: }", call("build", "build.yml")),
            "build.yml": workflow(
                "{workflow_call: , workflow_dispatch: }", job(run="ci/run.sh build")
            ),
            "ci-deep.yml": workflow(
                SCHEDULE, start("ci") + "    needs: [build]\n" + start("build") + needs
            ),
        }
        for name, (old, new) in change.items():
            name = {"run": "ci/run.sh", "env": "ci/tools/env.sh"}.get(name, f"{name}.yml")
            name = name.replace("_", "-")
            self.assertIn(old, files[name])
            files[name] = files[name].replace(old, new, 1)
        return files

    def test_clean(self):
        self.clean("deep", self.tree(), "CI Deep has 1 stages, on 1 servers")

    def test_no_exec(self):
        self.findings(
            "deep",
            self.tree(
                ci_deep=(
                    "exec ci/tools/dispatch-run.sh build",
                    "ci/tools/dispatch-run.sh build",
                )
            ),
            "job build of ci-deep.yml starts a run without exec",
        )

    def test_cannot_be_started(self):
        self.findings(
            "deep",
            self.tree(build=(", workflow_dispatch: ", "")),
            "starts build.yml, which cannot be started",
            "stage build of ci/run.sh is not in CI Deep",
        )
        self.findings(
            "deep",
            self.tree(
                ci_deep=(
                    "needs: [ci, build]",
                    "needs: [ci, build, gone]\n  gone:\n"
                    "    runs-on: x\n    steps:\n      - run: exec ci/tools/dispatch-run.sh gone.yml",
                )
            ),
            "starts gone.yml, which cannot be started",
            "job ci of ci-deep.yml does not need gone",
        )

    def handover(
        self, needs="[build, make]", uploads="part-${{ matrix.n }}", takes=None, gate="", **steps
    ):
        """CI Deep with a job that uploads an artifact per matrix leg, and one that takes them.

        steps has the conditions of the two steps, by the names upload and download.
        """
        takes = takes or "pattern: part-*"
        given = {name: f"        if: {value}\n" for name, value in steps.items()}
        extra = (
            "  make:\n    runs-on: ubuntu-latest\n    if: always()\n"
            "    strategy:\n      matrix:\n        n: [a, b]\n"
            "    steps:\n      - uses: actions/upload-artifact@v1\n"
            f"{given.get('upload', '')}        with:\n          name: {uploads}\n"
            f"  take:\n    runs-on: ubuntu-latest\n    if: always(){gate}\n    needs: {needs}\n"
            "    steps:\n      - uses: actions/download-artifact@v1\n"
            f"{given.get('download', '')}        with:\n          {takes}\n"
        )
        tree = self.tree()
        deep = tree["ci-deep.yml"].replace("needs: [build]", "needs: [build, make, take]")
        deep = deep.replace("needs: [ci, build]", "needs: [ci, build, make, take]")
        tree["ci-deep.yml"] = deep + extra
        return tree

    def test_artifact_handover(self):
        self.clean("deep", self.handover(), "CI Deep has 1 stages")
        self.clean("deep", self.handover(takes="name: part-b"), "CI Deep has 1 stages")

    def test_artifact_taken_without_need(self):
        self.findings(
            "deep",
            self.handover(needs="[build]"),
            "job take of ci-deep.yml downloads part-* without needing make",
        )

    def test_artifact_maker_with_another_condition(self):
        self.findings(
            "deep",
            self.handover(gate=" && false"),
            "job make of ci-deep.yml does not have the condition of job take",
        )
        # The same text, but each job has its own list of needs.
        tree = self.handover()
        deep = tree["ci-deep.yml"]
        self.assertEqual(deep.count("    if: always()\n"), 2)
        tree["ci-deep.yml"] = deep.replace("if: always()", "if: needs.build.result != 'success'")
        self.findings(
            "deep", tree, "job make of ci-deep.yml does not have the condition of job take"
        )

    def test_artifact_step_that_can_be_skipped(self):
        for steps in (
            {"upload": "github.ref_name != 'x'"},
            {"upload": "github.ref_name != 'x'", "download": "always()"},
            # The same text, but each job has its own matrix.
            {"upload": "matrix.n == 'a'", "download": "matrix.n == 'a'"},
            # The same text, but each job has its own name. Case does not count.
            {"upload": "github.job == 'take'", "download": "github.job == 'take'"},
            {"upload": "GitHub['Job'] == 'take'", "download": "GitHub['Job'] == 'take'"},
            {"upload": "toJSON(matrix) == 'x'", "download": "toJSON(matrix) == 'x'"},
        ):
            with self.subTest(steps=steps):
                self.findings(
                    "deep",
                    self.handover(**steps),
                    "job make of ci-deep.yml can leave out part-a, which job take downloads",
                    "job make of ci-deep.yml can leave out part-b, which job take downloads",
                )

    def test_artifact_steps_that_run_together(self):
        for steps in (
            {"download": "github.ref_name != 'x'"},
            {"upload": "github.ref_name != 'x'", "download": "github.ref_name != 'x'"},
        ):
            with self.subTest(steps=steps):
                self.clean("deep", self.handover(**steps), "CI Deep has 1 stages")

    def test_artifact_name_is_not_a_pattern(self):
        self.findings(
            "deep",
            self.handover(uploads="reporta", takes="name: report[a]"),
            "job take of ci-deep.yml downloads report[a], which no job uploads",
        )
        for takes in ("name: report[a]", "pattern: report*"):
            with self.subTest(takes=takes):
                self.clean(
                    "deep", self.handover(uploads="report[a]", takes=takes), "CI Deep has 1 stages"
                )

    def test_artifact_uploaded_without_a_name(self):
        for takes, text in (("name: artifact", None), ("name: part-a", "downloads part-a, which")):
            with self.subTest(takes=takes):
                tree = self.handover(takes=takes)
                deep = tree["ci-deep.yml"]
                self.assertEqual(deep.count("name: part-${{ matrix.n }}"), 1)
                tree["ci-deep.yml"] = deep.replace("name: part-${{ matrix.n }}", "path: out")
                if text:
                    self.findings("deep", tree, text)
                else:
                    self.clean("deep", tree, "CI Deep has 1 stages")

    def test_single_need_without_a_list(self):
        self.clean(
            "deep", self.tree(ci_deep=("needs: [build]", "needs: build")), "CI Deep has 1 stages"
        )
        self.findings(
            "deep",
            self.tree(ci_deep=("needs: [ci, build]", "needs: build")),
            "job complete of ci-deep.yml does not need ci",
        )

    def test_artifact_nobody_uploads(self):
        self.findings(
            "deep",
            self.handover(takes="name: part-c"),
            "job take of ci-deep.yml downloads part-c, which no job uploads",
        )

    def test_artifact_without_a_name(self):
        self.findings(
            "deep",
            self.handover(takes="path: out"),
            "job take of ci-deep.yml downloads every artifact: name it",
        )

    def test_ci_not_last(self):
        self.findings(
            "deep",
            self.tree(ci_deep=("needs: [build]", "needs: []")),
            "job ci of ci-deep.yml does not need build",
        )

    def test_coverage_on_every_server(self):
        tree = self.tree(
            run=("stage_build", "stage_coverage() {\n    true\n}\nstage_build"),
            env=("NGINX_RELEASE=1 ;;", "NGINX_RELEASE=1 ;;\n    stable) NGINX_RELEASE=2 ;;"),
            build=("ci/run.sh build", "ci/run.sh build coverage"),
        )
        self.findings(
            "deep",
            tree,
            "stage build is not run on stable in CI Deep",
            "stage coverage is not run on stable in CI Deep",
        )

    def test_stage_not_run(self):
        self.findings(
            "deep",
            self.tree(run=("stage_build", "stage_new() {\n    true\n}\nstage_build")),
            "stage new of ci/run.sh is not in CI Deep",
        )

    def test_server_left_out(self):
        self.findings(
            "deep",
            self.tree(env=("mainline)", "beta) NGINX_RELEASE=2 ;;\n    mainline)")),
            "stage build is not run on beta",
        )

    def test_stage_that_is_only_printed(self):
        self.findings(
            "deep",
            self.tree(build=("run: ci/run.sh build", "run: echo ci/run.sh build")),
            "stage build of ci/run.sh is not in CI Deep",
        )

    def test_job_of_ci_not_started(self):
        self.findings(
            "deep",
            self.tree(ci=("jobs:\n", "jobs:\n" + call("extra", "extra.yml"))),
            "job extra of ci.yml is not started",
        )

    def test_ci_not_started(self):
        self.findings(
            "deep",
            self.tree(ci_deep=("dispatch-run.sh ci.yml", "dispatch-run.sh build.yml")),
            "ci.yml is not started by CI Deep",
        )

    def test_complete(self):
        self.findings(
            "deep",
            self.tree(ci_deep=("needs: [ci, build]", "needs: [ci]")),
            "job complete of ci-deep.yml does not need build",
        )
        self.findings(
            "deep",
            self.tree(ci_deep=("  complete:\n    needs: [ci, build]", "  complete-not:")),
            "does not need ci",
            "does not need build",
            "job complete of ci-deep.yml does not need complete-not",
            "job ci of ci-deep.yml does not need complete-not",
            "ci-deep.yml has no job complete",
        )

    def test_matrix_that_is_not_read(self):
        steps = "    steps:\n      - run: ci/run.sh build\n"
        for matrix, text in (
            ("{nginx: [a], exclude: [{nginx: a}]}", "matrix exclude is not supported"),
            (
                "{nginx: [a], include: [{nginx: b}]}",
                "matrix include next to other keys",
            ),
        ):
            with self.subTest(matrix=matrix):
                new = f"    strategy:\n      matrix: {matrix}\n{steps}"
                self.broken("deep", self.tree(build=(steps, new)), text)

    def test_server_of_a_whole_workflow(self):
        files = self.tree(build=("jobs:\n", "env:\n  NGINX: mainline\njobs:\n"))
        self.broken("deep", files, "a workflow-level env sets NGINX")

    def test_nothing_to_compare(self):
        self.broken("deep", self.tree(run=("stage_build", "build")), "no stages in ci/run.sh")


class Secrets(Case):
    def test_passed_to_a_call(self):
        for value in (" inherit", "\n      T: ${{ secrets.T }}", " false", " {}", ""):
            for member in (
                "./.github/workflows/m.yml",
                "o/r/.github/workflows/m.yml@v1",
            ):
                with self.subTest(value=value, member=member):
                    jobs = f"  release:\n    uses: {member}\n    secrets:{value}\n"
                    self.findings(
                        "secrets",
                        {"ci.yml": workflow("pull_request", jobs)},
                        "ci.yml job `release` passes `secrets:`",
                    )

    def test_declared(self):
        for value in (
            "{T: {required: true}}",
            "{T: {required: false}}",
            "{T: }",
            "{}",
            "",
            "x",
        ):
            with self.subTest(value=value):
                self.findings(
                    "secrets",
                    {"b.yml": workflow(f"{{workflow_call: {{secrets: {value}}}}}")},
                    "b.yml declares `secrets:` under workflow_call",
                )

    def test_read(self):
        jobs = job(run="make A='${{ format('{{0}}', secrets.API_TOKEN) }}'")
        jobs += "    env:\n      KEY: ${{ SECRETS['OTHER_KEY'] }}\n"
        for on in (
            "workflow_call",
            "[workflow_call, workflow_dispatch]",
            "{workflow_call: , schedule: []}",
        ):
            with self.subTest(on=on):
                self.findings(
                    "secrets",
                    {"b.yaml": workflow(on, jobs)},
                    "b.yaml is called and reads secret `API_TOKEN`",
                    "b.yaml is called and reads secret `OTHER_KEY`",
                )

    def test_clean(self):
        member = job(run="cat secrets.json")
        member += "    env:\n      A: ${{ secrets.GITHUB_TOKEN }}\n      B: ${{ format('secrets.LITERAL') }}\n"
        files = {
            "ci.yml": workflow("pull_request", call("m", "m.yml")),
            "m.yml": workflow("workflow_call", member),
            # Nobody calls this one.
            "bump.yml": workflow(SCHEDULE, job(run="make T='${{ secrets.T }}'")),
        }
        self.clean("secrets", files, "1 called workflow(s), none gets or reads a secret")

    def test_not_a_mapping(self):
        files = {"b.yml": workflow("{workflow_call: yes}")}
        self.broken("secrets", files, "workflow_call is not a mapping")


class Every(Case):
    """No name: every check runs, and one that fails does not hide the next."""

    CI = workflow("{pull_request: }", job(runs_on=SELF_HOSTED))

    def test_findings_of_two_checks(self):
        status, out = self.policy("", {"ci.yml": self.CI, "README.md": ""})
        self.assertEqual(status, 2, out)  # ci-deep has no ci/run.sh here
        for text in (
            "ci.yml:a has runs-on",
            "ci.yml has runs of its own",
            "ci-cadence: every",
            "workflow_policy: deep: crashed",
            "ci-secrets: 0 called",
        ):
            self.assertIn(text, out)

    def test_findings_alone_give_1(self):
        files = Deep.tree(self)
        files["README.md"] = ""
        status, out = self.policy("", files)
        self.assertEqual(status, 1, out)
        self.assertIn("docs-drift: 3 finding(s)", out)

    def test_clean(self):
        files = Deep.tree(self)
        files["README.md"] = badge("ci.yml") + badge("ci-deep.yml") + badge("build.yml")
        status, out = self.policy("", files)
        self.assertEqual((status, len(out.splitlines())), (0, 5), out)

    def test_one_unreadable_workflow(self):
        status, out = self.policy("", {"x.yml": "- a\n", "README.md": ""})
        self.assertEqual(status, 2, out)
        for name in ("runners", "docs", "cadence", "deep", "secrets"):
            self.assertIn(f"workflow_policy: {name}: ", out)


class Unreadable(Case):
    def test_workflow(self):
        for command in ("runners", "docs", "cadence", "deep", "secrets"):
            for text, message in (
                ("on: [pull_request\njobs: {\n", "unparsable YAML"),
                ("- a\n", "top level is not a mapping"),
            ):
                with self.subTest(command=command, message=message):
                    files = {"ci-deep.yml": text}
                    files["ci/run.sh"] = "stage_a() {\n"
                    files["ci/tools/env.sh"] = "  a) NGINX_RELEASE=a ;;\n"
                    files["README.md"] = ""
                    self.broken(command, files, message)

    def test_without_pyyaml(self):
        with tempfile.TemporaryDirectory() as stub:
            pathlib.Path(stub, "yaml.py").write_text("raise ModuleNotFoundError\n")
            flows = pathlib.Path(stub, ".github/workflows")
            flows.mkdir(parents=True)
            (flows / "x.yml").write_text(workflow("push"), encoding="utf-8")
            done = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "runners"],
                env={**os.environ, "PYTHONPATH": stub, "WORKFLOW_POLICY_ROOT": stub},
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertEqual(
            (done.returncode, "PyYAML not installed" in done.stderr),
            (2, True),
            done.stderr,
        )
        self.assertNotIn("Traceback", done.stderr)
        self.assertNotIn("crashed", done.stderr)

    def test_unknown_command(self):
        self.broken("nosuch", {}, "usage:")

    def test_no_workflows_directory(self):
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "runners"],
            env={**os.environ, "WORKFLOW_POLICY_ROOT": "/nonexistent"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual((done.returncode, "wrong tree?" in done.stderr), (2, True), done.stderr)


class DocsOnly(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = pathlib.Path(directory.name)
        # A pre-commit hook can export the caller's index and worktree.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.check_output(
            ["git", *args], cwd=self.root, env=self.env, text=True, timeout=60
        ).strip()

    def tree(self, *paths):
        self.git("read-tree", "--empty")
        for name in paths:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("same contents for rename detection\n")
        if paths:
            self.git("add", "--force", "--", *paths)
        return self.git("write-tree")

    def classify(self, base, head):
        return subprocess.run(
            [sys.executable, SCRIPT.parents[1] / "tools/docs_only.py"],
            cwd=self.root,
            env={**self.env, "BASE_SHA": base, "GITHUB_SHA": head},
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_only_a_nonempty_diff_of_documentation_skips_builds(self):
        empty = self.tree()
        docs = self.tree("docs/usage.md")
        code = self.tree("src/lib.rs")
        for name, base, head, expected in (
            ("Markdown", empty, docs, "true"),
            ("root README", empty, self.tree("README.md"), "false"),
            ("docs README", empty, self.tree("docs/README.md"), "false"),
            ("CHANGES", empty, self.tree("CHANGES"), "true"),
            ("mixed", empty, self.tree("README.md", "src/lib.rs"), "false"),
            ("renamed source", code, docs, "false"),
            ("deleted source", code, empty, "false"),
            ("deleted docs", docs, empty, "true"),
            ("unknown", empty, self.tree("docs/CHANGES"), "false"),
            ("empty", docs, docs, "false"),
        ):
            with self.subTest(change=name):
                result = self.classify(base, head)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout,
                    f"docs_only={expected}\nreadme_examples={str(name in ('root README', 'docs README', 'mixed')).lower()}\n",
                )

    def test_missing_base_fails_without_emitting_a_skip(self):
        result = self.classify("missing-base", self.tree("README.md"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")


class BuildGate(unittest.TestCase):
    """What a pull request may skip, and that CI Deep compares the coverage."""

    def setUp(self):
        self.workflows = SCRIPT.parents[2] / ".github/workflows"
        self.build = yaml.safe_load((self.workflows / "build-test.yml").read_text())
        self.jobs = self.build["jobs"]

    def test_only_a_positive_pr_classification_skips_the_build(self):
        lint = yaml.safe_load((self.workflows / "lint.yml").read_text())
        lint_job = lint["jobs"]["lint"]
        (changes,) = [step for step in lint_job["steps"] if step.get("id") == "changes"]
        self.assertEqual(changes["if"], "github.event_name == 'pull_request'")
        self.assertEqual(changes["env"]["BASE_SHA"], "${{ github.sha }}^1")
        self.assertEqual(
            changes["run"],
            "# A change to the classifier itself always requires the full build.\n"
            'if git diff --quiet --no-renames "$BASE_SHA" "$GITHUB_SHA" -- ci/tools/docs_only.py; then\n'
            '  python3 -I ci/tools/docs_only.py >> "$GITHUB_OUTPUT"\n'
            "fi\n",
        )
        self.assertEqual(lint_job["outputs"]["docs_only"], "${{ steps.changes.outputs.docs_only }}")
        # PyYAML reads an unquoted "on" key as True.
        outputs = lint.get("on", lint.get(True))["workflow_call"]["outputs"]
        self.assertEqual(outputs["docs_only"]["value"], "${{ jobs.lint.outputs.docs_only }}")
        self.assertEqual(
            lint_job["outputs"]["readme_examples"], "${{ steps.changes.outputs.readme_examples }}"
        )
        self.assertEqual(
            outputs["readme_examples"]["value"], "${{ jobs.lint.outputs.readme_examples }}"
        )
        ci = yaml.safe_load((self.workflows / "ci.yml").read_text())
        build = ci["jobs"]["build-test"]
        self.assertEqual(
            build["with"]["readme_examples"], "${{ needs.lint.outputs.readme_examples != 'false' }}"
        )
        self.assertEqual(build["needs"], "lint")
        self.assertEqual(build["if"], "${{ !cancelled() }}")
        self.assertEqual(
            build["with"]["docs_only"], "${{ needs.lint.outputs.docs_only == 'true' }}"
        )

    def test_manual_build_defaults_to_the_full_suite(self):
        triggers = self.build.get("on", self.build.get(True))
        self.assertEqual(triggers["workflow_dispatch"], {})
        inputs = triggers["workflow_call"]["inputs"]
        for name in ("quick", "docs_only", "readme_examples"):
            self.assertEqual(inputs[name], {"type": "boolean", "default": False})

    def test_required_name(self):
        self.assertEqual(list(self.jobs), ["test"])
        self.assertEqual(self.jobs["test"]["name"], "Build and test (mainline)")

    def test_ci_deep_compares_every_mainline_profile(self):
        root = SCRIPT.parents[2]
        flow = yaml.safe_load((root / ".github/workflows/ci-deep.yml").read_text())
        branch = "github.ref_name != github.event.repository.default_branch"
        base_steps = flow["jobs"]["coverage-base"]["steps"]
        self.assertEqual(base_steps[0]["with"]["fetch-depth"], 0)
        for step in base_steps:
            self.assertEqual(step["if"], branch)
            self.assertNotIn("continue-on-error", step)
        (collect,) = [s for s in base_steps if "coverage" in s.get("run", "") and "name" in s]
        self.assertEqual(collect["shell"], "bash")
        self.assertIn('base="$(python3 -B ci/tools/coverage_compare.py base)"', collect["run"])
        self.assertIn('git worktree add --force --detach "$tree" "$base"', collect["run"])
        self.assertIn('NGINX=mainline "$tree/ci/run.sh" coverage', collect["run"])
        self.assertIn('cp -r "$tree/target/coverage/mainline" target/coverage-base', collect["run"])

        steps = flow["jobs"]["coverage"]["steps"]
        self.assertEqual(steps[0]["with"]["fetch-depth"], 0)
        (compare,) = [s for s in steps if "coverage_compare.py compare" in s.get("run", "")]
        self.assertEqual(compare["if"], branch)
        self.assertEqual(compare["shell"], "bash")
        self.assertNotIn("continue-on-error", compare)
        self.assertNotIn("--suite", compare["run"])
        self.assertIn('base="$(python3 -B ci/tools/coverage_compare.py base)"', compare["run"])
        self.assertIn('--base target/coverage-base --base-sha "$base"', compare["run"])
        self.assertIn('--head target/coverage/mainline --head-sha "$head"', compare["run"])
        (taken,) = [
            s
            for s in steps
            if s.get("with", {}).get("name") == "coverage-base"
            and "download-artifact" in s.get("uses", "")
        ]
        self.assertEqual(taken["if"], branch)
        self.assertEqual(taken["with"]["path"], "target/coverage-base")
        self.assertLess(steps.index(taken), steps.index(compare))


if __name__ == "__main__":
    unittest.main()
