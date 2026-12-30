#!/usr/bin/env python3
"""Whether a new table of src/choose.rs beats the current one, on the held-out documents.

    ci/t/compare_selector.py --current A.json... --candidate B.json... [--out VERDICT.json]
    ci/t/compare_selector.py --hosts HOST1.json HOST2.json [--out VERDICT.json]

A.json and B.json are result.json files of "compare-modes.py --matrix full --dimension
adaptive" on one host, with the current module and with the candidate, given in the order
in which they ran, alternating. Their rounds are paired in that order. --hosts joins the
verdicts of the two CPU types, which have to be of the same two module files. No server is
needed.

For each class of body the verdict is "win", "no-go" or "no verdict". "no-go" means that
one limit is clearly passed, or that nothing is clearly better. "no verdict" means that
the figures cannot tell: an ineligible run, or noise that reaches across a limit. A class
enters the selector only with a win on both CPU types.
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import adaptive_corpus
import compare_verdict
from compare_verdict import BURST, FULL, QUIET, RECOVERY, median, quartiles, saturated, spread

SCHEMA = "autocompress-selector/1"
WIN, NO_GO, NONE = "win", "no-go", "no verdict"
MEM = "full-c16-mem1m"
CLASSES = ("json", "html", "jscss")
LOADS = (QUIET, FULL, BURST, RECOVERY, MEM)
# The policy that has to gain, and those that have to keep to the limits as well. The
# table serves all three settings of autocompress_prefer.
DEFAULT = "auto-balanced"
POLICIES = (DEFAULT, "auto-smaller", "auto-faster")

# Written down before any measurement. A ratio is candidate over current, above 1 worse.
# Changing one after a run has been seen makes that run no evidence: run again.
LIMITS = {
    # Median time to the last byte of a quiet server, and the modeled time over the link:
    # 5% is the margin that AC-54 and this matrix already accept as no change.
    "latency_p50": 1.05,
    "link": 1.05,
    # The tail has few responses in a run (1 in 20, 1 in 100), so it varies more; a loss
    # that a user would notice is larger than that variation.
    "latency_p95": 1.10,
    "latency_p99": 1.15,
    # Throughput of the full server, current over candidate: as for latency.
    "rps": 1.05,
    # CPU time of the worker for a response: as for latency.
    "cpu": 1.05,
    # Bytes sent: they do not depend on the machine, so less room than for times. 2% is
    # what compare_verdict already calls no difference in size.
    "bytes": 1.02,
    # Peak memory of the worker. A table change moves memory only through levels, and
    # 5% of a worker's peak is within what a level costs.
    "memory": 1.05,
    # Under a memory budget: the share of responses sent plain, as a difference, not a
    # ratio. Another 1% of responses without compression is a loss of its own.
    "fallbacks": 0.01,
    # Recovery after a burst: how much later the candidate is at its quiet figures, as a
    # difference. 10% of the current time, but at least 200 ms, which is two requests of
    # the probe at 100 requests/s plus the 20 responses that the measure is taken over.
    "recovery_share": 0.10,
    "recovery_ms": 200,
    # What counts as a gain: less output for the same requests, or less CPU time under
    # full load. At least one, or there is nothing to change the table for.
    "bytes_gain": 0.02,
    "cpu_gain": 0.05,
}
# What has to be the same on both sides, or they did not do the same work on the same host.
SAME = (
    "arch",
    "clients",
    "corpus_version",
    "cpu_model",
    "cpu_quota",
    "cpus",
    "dimension",
    "governor",
    "kernel",
    "link",
    "loads",
    "policies",
    "protocol",
    "rate",
    "rounds",
    "runner",
    "rustc",
    "seconds",
    "server",
    "shaping",
    "tolerances",
    "warm",
    "worker_cpu",
    "workloads",
)
# Those of SAME that belong to the host, so the two CPU types may differ in them. The
# module files are built once and copied, so the compiler of a host does not count.
OF_HOST = ("cpu_model", "cpu_quota", "cpus", "governor", "kernel", "rustc", "worker_cpu")


class Refused(ValueError):
    """The figures are not those of a comparison."""


def side(results, name):
    """The inputs of one side's runs and the rounds of its cells, in run order."""
    if not results:
        raise Refused(f"no {name} run")
    # A result that is given twice would count as more rounds than were run.
    if any(result in results[:at] for at, result in enumerate(results)):
        raise Refused(f"a {name} run is given more than once")
    first = results[0]["inputs"]
    cells = {}
    for result in results:
        inputs = result["inputs"]
        if result["schema"] != compare_verdict.SCHEMA or result["status"] != "ok":
            raise Refused(f"a {name} run is not valid: {result.get('error')}")
        if inputs["dirty"] is not False:
            raise Refused(f"a {name} run is of changed files")
        for key in (*SAME, "module_sha256", "commit"):
            if inputs.get(key) != first.get(key):
                raise Refused(f"the {name} runs differ in {key}")
        for cell in result["cells"]:
            joined = cells.setdefault(
                (cell["workload"], cell["load"]), {"size": {}, "policies": {}}
            )
            if cell["split"] != "holdout":
                raise Refused(f"a {name} run is not on the held-out documents")
            for policy, rows in cell["policies"].items():
                joined["policies"].setdefault(policy, []).extend(rows)
                joined["size"].setdefault(policy, []).append(cell["size"][policy])
    return first, cells


def judged(ratios, limit):
    """ "ok", "loss" or "noisy" for figures of which each pair has to be at most `limit`.
    The quartiles of the pairs may not reach across the limit."""
    low, middle, high = quartiles(ratios)
    # Rounding, or a figure of exactly the limit could be above it.
    middle, width = round(middle, 9), round(high - low, 9)
    if width > round(abs(middle - limit), 9):
        return "noisy", middle
    return ("ok" if middle <= limit else "loss"), middle


def figures(load, current, candidate):
    """For one cell and policy: (metric, limit, values that have to be at most the limit)."""

    def ratios(key, *, invert=False):
        pairs = zip(current, candidate, strict=True)
        try:
            return [a[key] / b[key] if invert else b[key] / a[key] for a, b in pairs]
        except ZeroDivisionError:
            raise Refused(f"a figure of {key} is 0") from None

    found = [("cpu", LIMITS["cpu"], ratios("cpu")), ("bytes", LIMITS["bytes"], ratios("bytes"))]
    found.append(("memory", LIMITS["memory"], ratios("peak")))
    if load == QUIET:
        found += [
            ("latency_p50", LIMITS["latency_p50"], ratios("ttlb50")),
            ("latency_p95", LIMITS["latency_p95"], ratios("ttlb95")),
            ("latency_p99", LIMITS["latency_p99"], ratios("ttlb99")),
            ("link", LIMITS["link"], ratios("link")),
        ]
    elif saturated(load):
        found.append(("rps", LIMITS["rps"], ratios("rps", invert=True)))
        found.append(("latency_p99", LIMITS["latency_p99"], ratios("ttlb99")))
    if load in (MEM, BURST, FULL):
        more = [b["fallbacks"] - a["fallbacks"] for a, b in zip(current, candidate, strict=True)]
        found.append(("fallbacks", LIMITS["fallbacks"], more))
    if load == RECOVERY:
        if any(row["recovery_ms"] is None for row in current):
            found.append(("recovery", 0, None))
        else:
            late = [
                float("inf")
                if b["recovery_ms"] is None
                else b["recovery_ms"]
                - a["recovery_ms"]
                - max(LIMITS["recovery_ms"], LIMITS["recovery_share"] * a["recovery_ms"])
                for a, b in zip(current, candidate, strict=True)
            ]
            found.append(("recovery", 0, late))
    return found


def ineligible(load, current, candidate, runner, rate):
    """Why this cell cannot give any verdict."""
    tolerances = compare_verdict.TOLERANCES
    if runner != "dedicated":
        return "shared runner: measurements only"
    if len(current) != len(candidate):
        return "not the same rounds"
    if len(current) < tolerances["min_rounds"]:
        return f"too few rounds: {len(current)}"
    both = (current, candidate)
    if saturated(load):
        busy = min(median(rows, "busy") for rows in both)
        if busy < tolerances["min_busy"]:
            return f"throughput limit: the worker was only {busy:.0%} busy"
    else:
        found = min(median(rows, "rps") for rows in both)
        if found < tolerances["min_rate"] * rate:
            return f"throughput limit: only {found:.0f} requests/s of the requested rate"
    # The rounds of one side that differ this much say that the host was not quiet.
    key = "rps" if saturated(load) else "link"
    worst = max(spread([row[key] for row in rows]) for rows in both)
    if worst > tolerances["max_spread"]:
        return f"noise: the rounds spread {worst:.0%} of their median"
    return None


def of_cell(load, policy, before, after, sizes):
    """For one judged cell of a policy: its losses, what is unsure and its gains."""
    losses, unsure, gains = [], [], []
    where = f"{load} {policy}"
    # The same requests sent once to an idle server: there is no noise in it.
    if round(sizes, 9) > LIMITS["bytes"]:
        losses.append(f"{where}: bytes of the sequence {sizes:.3f}")
    elif policy == DEFAULT and round(sizes, 9) <= 1 - LIMITS["bytes_gain"]:
        gains.append(f"{where}: bytes of the sequence {sizes:.3f}")
    for metric, limit, values in figures(load, before, after):
        if values is None:
            unsure.append(f"{where}: no recovery of the current table in time")
            continue
        if float("inf") in values and values.count(float("inf")) > len(values) / 2:
            losses.append(f"{where}: no recovery of the candidate in time")
            continue
        values = [min(value, 1e12) for value in values]
        status, middle = judged(values, limit)
        if status == "loss":
            losses.append(f"{where}: {metric} {middle:.3f} above {limit}")
        elif status == "noisy":
            unsure.append(f"{where}: {metric} noisy around {limit}")
        elif metric == "cpu" and load == FULL and policy == DEFAULT:
            _, middle, high = quartiles(values)
            if round(middle, 9) <= 1 - LIMITS["cpu_gain"] and high < 1:
                gains.append(f"{where}: cpu {middle:.3f}")
    return losses, unsure, gains


def of_class(name, current, candidate, inputs):
    """The verdict of one class of body with its reasons."""
    workload = f"adaptive-{name}"
    losses, unsure, gains = [], [], []
    for load in LOADS:
        key = (workload, load)
        if key not in current or key not in candidate:
            unsure.append(f"{load}: not measured")
            continue
        for policy in POLICIES:
            try:
                before = current[key]["policies"][policy]
                after = candidate[key]["policies"][policy]
                measured = current[key]["size"][policy], candidate[key]["size"][policy]
            except KeyError:
                unsure.append(f"{load} {policy}: not measured")
                continue
            if why := ineligible(load, before, after, inputs["runner"], inputs["rate"]):
                unsure.append(f"{load} {policy}: {why}")
                continue
            # Each run sends the sequence once. Runs of one side that do not send the same
            # bytes leave no one size to compare: neither the last nor a mean stands for them.
            if any(len(set(sizes)) != 1 for sizes in measured):
                why = "the runs of one side differ in bytes of the sequence"
                unsure.append(f"{load} {policy}: {why}")
                sizes = 1.0
            else:
                sizes = measured[1][0] / measured[0][0]
            found = of_cell(load, policy, before, after, sizes)
            for all_, one in zip((losses, unsure, gains), found, strict=True):
                all_ += one
    # The CPU time of a run that could not be judged says nothing.
    if losses:
        return {"verdict": NO_GO, "reasons": losses, "gains": gains, "unsure": unsure}
    if unsure:
        return {"verdict": NONE, "reasons": unsure, "gains": gains, "unsure": unsure}
    if not gains:
        reason = "nothing clearly better: no bytes or CPU time gain"
        return {"verdict": NO_GO, "reasons": [reason], "gains": [], "unsure": []}
    return {"verdict": WIN, "reasons": gains, "gains": gains, "unsure": []}


def judge(current, candidate, check=adaptive_corpus.check):
    """The verdict of one host from the results of both sides."""
    # Refuses documents that are not the fixed ones or overlap, see adaptive_corpus.
    check()
    inputs, before = side(current, "current")
    other, after = side(candidate, "candidate")
    for key in SAME:
        if inputs.get(key) != other.get(key):
            raise Refused(f"the sides differ in {key}")
    if inputs["module_sha256"] == other["module_sha256"]:
        raise Refused("both sides ran the same module")
    return {
        "schema": SCHEMA,
        "cpu_model": inputs["cpu_model"],
        "runner": inputs["runner"],
        "current": {"commit": inputs["commit"], "module_sha256": inputs["module_sha256"]},
        "candidate": {"commit": other["commit"], "module_sha256": other["module_sha256"]},
        "limits": LIMITS,
        "inputs": {key: inputs.get(key) for key in SAME if key not in OF_HOST},
        "classes": {name: of_class(name, before, after, inputs) for name in CLASSES},
    }


def join(verdicts):
    """The verdict of both CPU types for each class."""
    if any(verdict["schema"] != SCHEMA for verdict in verdicts):
        raise Refused("not the verdict of a host")
    if len(verdicts) != 2 or len({verdict["cpu_model"] for verdict in verdicts}) != 2:
        raise Refused("give the verdicts of two different CPU types")
    first, second = verdicts
    # Each side by both: "commit" is that of the harness, only module_sha256 is the module.
    for key in ("limits", "current", "candidate"):
        if first[key] != second[key]:
            raise Refused(f"the hosts differ in {key}")
    for key in SAME:
        if key not in OF_HOST and first["inputs"].get(key) != second["inputs"].get(key):
            raise Refused(f"the hosts differ in {key}")
    joined = {}
    for name in CLASSES:
        found = [verdict["classes"][name]["verdict"] for verdict in verdicts]
        joined[name] = NO_GO if NO_GO in found else NONE if NONE in found else WIN
    return {"schema": SCHEMA, "classes": joined}


def read(paths):
    return [json.loads(path.read_text(encoding="utf-8")) for path in paths]


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--current", nargs="+", type=Path)
    parser.add_argument("--candidate", nargs="+", type=Path)
    parser.add_argument("--hosts", nargs="+", type=Path)
    parser.add_argument("--out", type=Path)
    options = parser.parse_args()
    if bool(options.hosts) == bool(options.current or options.candidate):
        parser.error("give --current and --candidate, or --hosts")
    if options.hosts:
        result = join(read(options.hosts))
    else:
        result = judge(read(options.current or []), read(options.candidate or []))
    text = json.dumps(result, indent=1) + "\n"
    if options.out:
        options.out.write_text(text, encoding="utf-8")
    print(text, end="")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        # Not 1 or 2: no verdict was made.
        print(f"error: {error!r}", file=sys.stderr)
        sys.exit(3)
