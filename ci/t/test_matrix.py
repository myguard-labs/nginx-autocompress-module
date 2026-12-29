"""The required correctness matrix of the settings: each scenario, and the cases that show it.

A case is a test, named as unittest names it: of this file, or of the test file that has it
already. Each prints its settings, what is expected and what came out. Those of this file run
in every profile. With TEST_PROFILE=quick, the named tests of other files only have to load,
and the part of ci/run.sh that runs them is printed. The full profile runs them here too.

It fails when a scenario has no case, a named test does not load or is marked to skip, and
when a case or a scenario did not run where it should have. No case depends on how fast the machine is.
"""

import os
import re
import sys
import unittest
from pathlib import Path

from codings import unpack
from harness import Nginx, Upstream, fetch, wait_for, web_root
from test_dictionaries import DICTIONARY, MAGIC, CodingVhosts, named, unzstd
from test_header import VERSION

ROOT = Path(__file__).resolve().parents[2]
PROFILE = os.environ.get("TEST_PROFILE", "full")
SERVER = VERSION.split(b"\n")[0].decode().rpartition(": ")[2]
PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))
CODINGS = ("gzip", "deflate", "br", "zstd")
# What the cases of this file saw, by test name.
ACTUAL: dict[str, list[str]] = {}

SCENARIOS = (
    "config",
    "inheritance",
    "negotiation",
    "boundaries",
    "types",
    "protocol-cache",
    "dictionary",
    "guard",
    "pressure",
    "activation",
    "logging",
    "coding-switches",
)
# Their only test files are left out of TEST_PROFILE=quick, see ci/run.sh.
FULL_ONLY = {"activation", "logging"}


def cases(scenario, settings, expected, *tests):
    return [(scenario, test, settings, expected) for test in tests]


CASES = [
    *cases(
        "config",
        "autocompress, _codings, _prefer, _memory, _bypass with valid and invalid values",
        "valid values load and take effect, invalid ones fail nginx -t",
        "test_autocompress.Refused.test_accepted",
        "test_autocompress.Refused.test_refused",
        "test_autocompress.Refused.test_coding_switch_errors",
        "test_autocompress.Offer.test_prefer",
        "test_autocompress.Offer.test_same_weight",
        "test_autocompress.Offer.test_site_does_not_offer_it",
        "test_autocompress.Directives.test_bypass",
        "test_autocompress.Directives.test_off",
    ),
    *cases(
        "inheritance",
        "http defaults, two vhosts, gzip off, brotli off, zstd off, nested autocompress on",
        "each location answers in exactly the codings of its own settings",
        "test_matrix.Inheritance.test_two_vhosts",
    ),
    *cases(
        "inheritance",
        "every directive at http, server, location and nested location",
        "the nearest setting wins",
        "test_autocompress.Directives.test_inheritance",
    ),
    *cases(
        "negotiation",
        "each coding alone, unequal and tied weights, q=0, wildcard, no header, identity",
        "the documented coding, the exact body, Content-Encoding and Vary",
        "test_autocompress.Accept.test_weights",
        "test_autocompress.Offer.test_weights_go_first",
        "test_autocompress.Offer.test_refused_by_the_client",
        "test_automatic.SetAndForget.test_every_size",
        "test_automatic.Http2.test_every_client",
    ),
    *cases(
        "boundaries",
        "default minimum length, gzip_min_length 20 and 1000, empty and unknown length",
        "plain below the minimum, compressed at and above it",
        "test_matrix.Boundaries.test_minimum_length",
    ),
    *cases(
        "boundaries",
        "bodies of 2, 8, 32 and 128 KiB and one byte more",
        "a size class ends after its limit, not at it",
        "test_matrix.Boundaries.test_size_classes",
    ),
    *cases(
        "types",
        "built-in types, +json, +xml, event-stream, gzip_types, brotli_types, zstd_types",
        "text-like types are compressed, event-stream only when it is named",
        "test_matrix.Types.test_eligibility",
    ),
    *cases(
        "types",
        "compressed formats, legacy type lists, a response that has a coding",
        "they stay as they are",
        "test_automatic.SetAndForget.test_every_type",
        "test_legacy.Together.test_types_and_lengths",
        "test_header.Declined.test_existing_encoding",
    ),
    *cases(
        "protocol-cache",
        "HEAD, 304, If-Range, no-transform, digest headers, proxy cache, sidecar files, HTTP/2",
        "validators, cache keys and bytes fit the representation",
        "test_protocol.Head.test_as_get_and_as_nginx",
        "test_protocol.NotModified.test_page_that_is_compressed",
        "test_protocol.NotModified.test_if_range",
        "test_protocol.NotModified.test_status_dependent_digest_keeps_its_validator",
        "test_protocol.NotModified.test_revalidated_cache",
        "test_header.Unchanged.test_upstream",
        "test_proxy_cache.ProxyCache.test_gzip_client_first",
        "test_proxy_cache.ProxyCache.test_plain_client_first",
        "test_static.Choice.test_weights",
        "test_http2.Http2.test_not_modified",
    ),
    *cases(
        "dictionary",
        "matching, missing and stale ID, TLS, reload, sidecar bypass, proxy cache",
        "dcz only for the client with that dictionary, else the fallback",
        "test_dictionaries.Dcz.test_the_right_hash",
        "test_dictionaries.Dcz.test_any_other_header_gives_the_ordinary_answer",
        "test_dictionaries.Dcz.test_who_may_not_have_it",
        "test_dictionaries.Tls.test_dcz_over_tls_only",
        "test_dictionaries.Reload.test_a_changed_file",
        "test_dictionaries.ProxyCache.test_the_client_with_the_dictionary_first",
        "test_dictionaries.StaticDictionaryBypass.test_dictionary_switch_controls_static_bypass",
    ),
    *cases(
        "guard",
        "autocompress_bypass and the breach guard, every coding offer, dcz included",
        "the protected response stays plain whatever is offered, the companion compresses",
        "test_matrix.Guard.test_no_offer_lifts_an_exclusion",
    ),
    *cases(
        "guard",
        "cookie, authorization and other credentials",
        "a protected response stays plain",
        "test_autocompress.Directives.test_breach_guard",
        "test_breach_guard.Guard.test_credentials",
    ),
    *cases(
        "pressure",
        "memory budgets, forced steps, load and recovery, concurrent and aborted streams",
        "the documented level or fallback, and the budget comes back",
        "test_autocompress.Memory.test_plain_while_others_hold_it",
        "test_autocompress.Memory.test_client_that_leaves_gives_it_back",
        "test_http2.Http2.test_streams_stay_apart",
        "test_http2.Http2.test_reset_stream_gives_the_compressor_back",
        "test_cache.Cache.test_client_abort_returns_the_compressor",
        "test_automatic.EveryStep.test_every_client_and_size",
        "test_automatic.Load.test_the_steps_follow_the_load_and_come_back",
    ),
    *cases(
        "activation",
        "stock gzip and the Brotli and zstd filters, both load orders, reload",
        "one owner per response, a notice, the old owner after a rejected reload",
        "test_coexist.CompressionOwnership.test_dynamic_filter_ownership",
        "test_coexist.CompressionOwnership.test_suppression_notices_and_ownership_on_reload",
        "test_coexist.CompressionOwnership.test_rejected_reload_keeps_legacy_owner",
    ),
    *cases(
        "logging",
        "the JSON access log recipe of the documentation",
        "valid JSON with the coding and counters, or without them",
        "test_readme.AccessLog.test_json_recipe",
    ),
    *cases(
        "coding-switches",
        "all, all -coding, an allowlist, dcz with and without zstd, two vhosts, filters",
        "each list gives its codings in its order, a bad switch fails nginx -t",
        "test_autocompress.Offer.test_all_and_each_exclusion",
        "test_autocompress.Refused.test_coding_switch_errors",
        "test_dictionaries.CodingSwitches.test_inheritance_reset_and_legacy",
        "test_dictionaries.CodingSwitches.test_dcz_without_plain_zstd",
        "test_dictionaries.CodingSwitches.test_dcz_competes_with_enabled_weights",
        "test_coexist.CompressionOwnership.test_coding_switches_suppress_competing_filters",
    ),
]


class Case(unittest.TestCase):
    def note(self, text):
        ACTUAL.setdefault(self.id().partition(".")[2], []).append(text)

    def coding(self, port, path, accept, body, headers=()):
        """The coding of a whole and correct answer, None without one."""
        pairs = [("Accept-Encoding", accept)] if accept else []
        response = fetch(port, path, [*pairs, *headers])
        self.assertEqual(response.status, 200, path)
        coding = response.headers.get("content-encoding")
        data = response.body
        if coding == "dcz":
            self.assertEqual(data[:8], MAGIC, path)
            plain = unzstd(data, DICTIONARY)
        else:
            plain = unpack(data, coding)
        self.assertTrue(plain == body, f"{path} with {accept}: another body")
        return coding

    def takes(self, port, path, offered, body):
        """Whether a client that offers this one coding gets it, and never another."""
        got = self.coding(port, path, offered, body)
        self.assertIn(got, (offered, None), f"{path}: a coding that was not offered")
        return got == offered


class Inheritance(Case):
    def test_two_vhosts(self):
        root = web_root({"page.html": PAGE}, self.addCleanup)
        legacy = ("gzip", "brotli", "zstd")
        locations = "".join(
            f"location /{name}-off/ {{ alias {root}/; {name} off;"
            f" location /{name}-off/on/ {{ alias {root}/; autocompress on; }} }}"
            for name in legacy
        )
        plain = f"location /plain/ {{ alias {root}/; }}"
        nginx = CodingVhosts(
            f"{plain} {locations}",
            root,
            self.addCleanup,
            outer=f"""
            autocompress on;
            server {{
                listen 127.0.0.1:SECOND_PORT;
                autocompress_codings br gzip;
                {plain} {locations}
                location /all/ {{ alias {root}/; autocompress_codings all; }}
                location /off/ {{ alias {root}/; autocompress off;
                    location /off/on/ {{ alias {root}/; autocompress on; }} }}
            }}
            """,
        )
        every = set(CODINGS)
        two = {"br", "gzip"}
        expected = [
            (nginx.port, "plain", every),
            (nginx.port, "gzip-off", set()),
            (nginx.port, "gzip-off/on", every),
            (nginx.port, "brotli-off", every - {"br"}),
            (nginx.port, "brotli-off/on", every),
            (nginx.port, "zstd-off", every - {"zstd"}),
            (nginx.port, "zstd-off/on", every),
            (nginx.second_port, "plain", two),
            (nginx.second_port, "gzip-off", set()),
            (nginx.second_port, "gzip-off/on", two),
            (nginx.second_port, "brotli-off", {"gzip"}),
            (nginx.second_port, "brotli-off/on", two),
            (nginx.second_port, "zstd-off", two),
            (nginx.second_port, "all", every),
            (nginx.second_port, "off", set()),
            (nginx.second_port, "off/on", two),
        ]
        for port, location, codings in expected:
            host = 1 if port == nginx.port else 2
            with self.subTest(vhost=host, location=location):
                got = {
                    coding
                    for coding in CODINGS
                    if self.takes(port, f"/{location}/page.html", coding, PAGE)
                }
                self.note(f"{host}:/{location}={'+'.join(sorted(got)) or 'plain'}")
                self.assertEqual(got, codings)


class Boundaries(Case):
    def test_minimum_length(self):
        root = web_root(
            {f"{n}.html": PAGE[:n] for n in (0, 19, 20, 255, 256, 999, 1000)}, self.addCleanup
        )
        upstream = Upstream(
            {
                "chunked": lambda request: request.chunks(
                    [PAGE[: int(request.argument)]] if int(request.argument) else []
                )
            },
            self.addCleanup,
        )
        proxy = f"proxy_pass http://127.0.0.1:{upstream.port}/chunked/;"
        nginx = Nginx(
            f"""
            autocompress on;
            location /default/ {{ alias {root}/; }}
            location /short/ {{ alias {root}/; gzip_min_length 20; }}
            location /long/ {{ alias {root}/; gzip_min_length 1000; }}
            location /stream/ {{ {proxy} }}
            """,
            root,
            self.addCleanup,
        )
        table = [
            ("default", 0, None),
            ("default", 255, None),
            ("default", 256, "gzip"),
            ("short", 0, None),
            ("short", 19, None),
            ("short", 20, "gzip"),
            ("long", 256, None),
            ("long", 999, None),
            ("long", 1000, "gzip"),
        ]
        for location, size, expected in table:
            with self.subTest(location=location, size=size):
                got = self.coding(nginx.port, f"/{location}/{size}.html", "gzip", PAGE[:size])
                self.note(f"{location}:{size}={got or 'plain'}")
                self.assertEqual(got, expected)
        # Of unknown length, no minimum applies.
        for size in (0, 19, 255, 1000):
            with self.subTest(streamed=size):
                got = self.coding(nginx.port, f"/stream/{size}", "gzip", PAGE[:size])
                self.note(f"stream:{size}={got or 'plain'}")
                self.assertEqual(got, "gzip")

    def test_size_classes(self):
        """The choice for a body of a limit's length is that of the middle of the class
        below it, and one byte more takes that of the class above. Each limit is tried
        where the two classes differ, or the case could not see the limit."""
        # limit: the middle of the classes on both sides, and settings where they differ.
        table = {
            2048: (600, 4196, "balanced", 2),
            8192: (4196, 16484, "faster", 4),
            32768: (16484, 65636, "balanced", 2),
            131072: (65636, 400_000, "balanced", 2),
        }
        body = b"<p>line of text that repeats</p>\n" * 12500
        sizes = {size for limit, row in table.items() for size in (*row[:2], limit, limit + 1)}
        root = web_root({f"{size}.html": body[:size] for size in sizes}, self.addCleanup)
        log = root / "access.log"
        locations = "".join(
            f"location /{limit}/ {{ alias {root}/; autocompress_prefer {prefer};"
            f" autocompress_test step={step}; }}"
            for limit, (_, _, prefer, step) in table.items()
        )
        nginx = Nginx(
            f"autocompress on; access_log {log} choice; {locations}",
            root,
            self.addCleanup,
            outer="log_format choice '$uri $autocompress_coding $autocompress_level';",
        )
        choices = {}

        def choice(limit, size):
            path = f"/{limit}/{size}.html"
            self.coding(nginx.port, path, "gzip, br, zstd", body[:size])

            def logged():
                lines = log.read_text().splitlines()
                choices.update((uri, rest) for uri, _, rest in (i.partition(" ") for i in lines))
                return path in choices

            wait_for(logged, "the log line")
            return choices.pop(path)

        for limit, (below, above, _, _) in table.items():
            with self.subTest(limit=limit):
                low, high = choice(limit, below), choice(limit, above)
                at, over = choice(limit, limit), choice(limit, limit + 1)
                self.note(f"{limit}: at={at} over={over} below={low} above={high}")
                self.assertNotEqual(low, high, "the limit cannot be seen with these settings")
                self.assertEqual((at, over), (low, high))


class Types(Case):
    def test_eligibility(self):
        types = {
            "html": "text/html",
            "ld": "application/ld+json",
            "api": "application/vnd.api+json",
            "atom": "application/atom+xml",
            "events": "text/event-stream",
            "png": "image/png",
            "custom": "application/x-matrix",
        }
        root = web_root({f"page.{suffix}": PAGE for suffix in types}, self.addCleanup)
        listed = " ".join(f"{type_} {suffix};" for suffix, type_ in types.items())
        nginx = Nginx(
            f"""
            types {{ {listed} }}
            autocompress on;
            location /default/ {{ alias {root}/; }}
            location /named/ {{ alias {root}/; gzip_types text/event-stream application/x-matrix; }}
            location /brotli/ {{ alias {root}/; brotli_types application/x-matrix; }}
            location /zstd/ {{ alias {root}/; zstd_types application/x-matrix; }}
            """,
            root,
            self.addCleanup,
        )
        built_in = {"html", "ld", "api", "atom"}
        expected = {
            "default": built_in,
            "named": built_in | {"events", "custom"},
            # A legacy list adds its types for every coding.
            "brotli": built_in | {"custom"},
            "zstd": built_in | {"custom"},
        }
        for location, eligible in expected.items():
            for coding in CODINGS:
                with self.subTest(location=location, coding=coding):
                    got = {
                        suffix
                        for suffix in types
                        if self.takes(nginx.port, f"/{location}/page.{suffix}", coding, PAGE)
                    }
                    self.note(f"{location}/{coding}={'+'.join(sorted(got))}")
                    self.assertEqual(got, eligible)


class Guard(Case):
    def test_no_offer_lifts_an_exclusion(self):
        root = web_root({"page.html": PAGE, "a.dict": DICTIONARY}, self.addCleanup)
        nginx = Nginx(
            f"""
            autocompress on;
            zstd_dcz_dict_file {root}/a.dict;
            zstd_dcz_assume_secure_transport on;
            location /page/ {{ alias {root}/; }}
            location /bypass/ {{ alias {root}/; autocompress_bypass $arg_x; }}
            """,
            root,
            self.addCleanup,
        )
        offers = {
            "gzip": {"gzip"},
            "deflate": {"deflate"},
            "br": {"br"},
            "zstd": {"zstd"},
            "dcz": {"dcz"},
            "br;q=1, gzip;q=0.1": {"br"},
            "*": set(CODINGS),
            "gzip, deflate, br, zstd": set(CODINGS),
            "gzip, br, zstd, dcz": {"gzip", "br", "zstd", "dcz"},
        }
        cookie = [("Cookie", "a=1")]
        excluded = {
            "cookie": ("/page/page.html", cookie),
            "authorization": ("/page/page.html", [("Authorization", "Basic YTpi")]),
            "bypass": ("/bypass/page.html?x=1", []),
        }
        companions = {"page": "/page/page.html", "bypass": "/bypass/page.html"}
        for accept, allowed in offers.items():
            has = [("Available-Dictionary", named(DICTIONARY))] if "dcz" in accept else []
            for name, (path, headers) in excluded.items():
                with self.subTest(excluded=name, accept=accept):
                    got = self.coding(nginx.port, path, accept, PAGE, [*headers, *has])
                    self.note(f"{name} [{accept}]={got or 'plain'}")
                    self.assertIsNone(got)
            for name, path in companions.items():
                with self.subTest(companion=name, accept=accept):
                    got = self.coding(nginx.port, path, accept, PAGE, has)
                    self.note(f"companion {name} [{accept}]={got or 'plain'}")
                    self.assertIn(got, allowed, "not one of the codings for this offer")


def parts():
    """The test files that ci/run.sh runs, and those of them that this profile leaves out."""
    text = (ROOT / "ci/run.sh").read_text()
    listed = re.search(r"^REQUEST_TESTS=\(([^)]*)\)", text, re.MULTILINE)
    quick = re.search(r"\$profile == quick && \$name =~ \^\(([a-z_0-9|]+)\)\$", text)
    if not listed or not quick:
        raise RuntimeError("ci/run.sh no longer has its test list in the known form")
    names = {f"test_{name}" for name in listed[1].split()} | {"test_matrix"}
    left_out = {f"test_{name}" for name in quick[1].split("|")} if PROFILE == "quick" else set()
    return names, left_out


class Result(unittest.TextTestResult):
    """Also keeps what became of each test."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.outcomes = {}

    def keep(self, test, outcome):
        if not self.outcomes.get(test.id(), "").startswith("FAIL"):
            self.outcomes[test.id()] = outcome

    def addSuccess(self, test):
        super().addSuccess(test)
        self.keep(test, "pass")

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.keep(test, f"skip: {reason}")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.keep(test, f"FAIL: {str(err[1]).splitlines()[:1]}")

    def addError(self, test, err):
        super().addError(test, err)
        self.keep(test, f"FAIL: {str(err[1]).splitlines()[:1]}")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err:
            self.keep(test, f"FAIL: {subtest._subDescription()}")


def main():
    if PROFILE not in ("full", "quick"):
        sys.exit("error: TEST_PROFILE must be full or quick")
    sys.modules["test_matrix"] = sys.modules[__name__]
    listed, left_out = parts()
    problems = [
        f"scenario {name}: no case"
        for name in SCENARIOS
        if not any(case[0] == name for case in CASES)
    ]
    problems += [
        f"{case[1]}: unknown scenario {case[0]}" for case in CASES if case[0] not in SCENARIOS
    ]
    selected, deferred = {}, {}
    for _, name, _, _ in CASES:
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromName(name)
        if loader.errors or name.count(".") != 2 or suite.countTestCases() != 1:
            problems.append(f"{name}: does not load as one test")
            continue
        module = name.partition(".")[0]
        if module == "test_matrix":
            selected[name] = next(iter(suite))
        elif module not in listed:
            problems.append(f"{name}: no part of ci/run.sh runs {module}.py")
        elif module in left_out:
            deferred[name] = f"left out of TEST_PROFILE=quick; CI Deep runs it in {module}.py"
        elif PROFILE == "quick":
            deferred[name] = f"loads; this profile runs it in {module}.py"
        else:
            selected[name] = next(iter(suite))

    # A skip decided at import shows without a run. It fails in every profile.
    for name in deferred:
        test = next(iter(unittest.TestLoader().loadTestsFromName(name)))
        for part in (test, getattr(test, name.rpartition(".")[2])):
            if getattr(part, "__unittest_skip__", False):
                problems.append(f"{name}: skip: {part.__unittest_skip_why__}")

    ordered = sorted(selected, key=lambda name: name.rpartition(".")[0])
    runner = unittest.TextTestRunner(resultclass=Result, verbosity=2)
    result = runner.run(unittest.TestSuite(selected[name] for name in ordered))

    # A skip is a case that did not run: it fails too, with its reason.
    for scenario, name, settings, expected in CASES:
        if name in selected:
            outcome = result.outcomes.get(selected[name].id(), "FAIL: did not run")
            if outcome != "pass":
                problems.append(f"{name}: {outcome}")
            seen = ACTUAL.get(name.partition(".")[2])
            actual = outcome if not seen else f"{outcome} ({', '.join(seen)})"
        elif name in deferred:
            actual = f"not run here: {deferred[name]}"
        else:
            actual = "FAIL: not run, see the problems"
        print(
            f"matrix {scenario}/{name} server={SERVER!r} profile={PROFILE} "
            f"settings={settings!r} expected={expected!r} actual={actual}"
        )

    for scenario in SCENARIOS:
        here = any(
            case[0] == scenario
            and (case[1] in selected or case[1] in deferred)
            and case[1].partition(".")[0] not in left_out
            for case in CASES
        )
        if not here and not (PROFILE == "quick" and scenario in FULL_ONLY):
            problems.append(f"scenario {scenario}: no part of this profile runs it")

    # ci/run.sh fails its test stage without this count, see stage_test there.
    if ran := os.environ.get("MATRIX_RAN"):
        passed = {
            scenario
            for scenario, name, _, _ in CASES
            if name in selected and result.outcomes.get(selected[name].id()) == "pass"
        }
        Path(ran).write_text(f"{len(passed)}\n")

    for problem in sorted(set(problems)):
        print(f"matrix problem: {problem}", file=sys.stderr)
    print(f"matrix: {len(SCENARIOS)} scenarios, {len(CASES)} cases, {len(selected)} run here")
    return 1 if problems or not result.wasSuccessful() else 0


if __name__ == "__main__":
    sys.exit(main())
