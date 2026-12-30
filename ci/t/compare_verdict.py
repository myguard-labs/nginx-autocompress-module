"""What the figures of "compare-modes.py --matrix" allow to say. No server is needed.

A run has cells: a workload under a load, with the rounds of each policy. A cell gets a
performance verdict only if the run is eligible: nothing failed to decode, the baseline
is the agreed one and did equal work, the server, not the clients, was the limit, the
runner is dedicated, and the rounds agree. Output sizes of the whole request sequence, sent once to
an idle server, do not depend on the machine.
"""

import statistics

SCHEMA = "autocompress-compare/1"
# The equal-work baseline of AC-54: zstd 3 with gzip 1 as the fallback. The hash is of
# the directives of that policy, so that a change of them shows as a mismatch.
BASELINE = "zstd3-gzip1"
BASELINE_SHA256 = "8ce8aaf757a155da1b2be0e78c22c47d8bd6f6097484173ec67cf9510510113b"
# The compression-free control, which gets no verdict and no recommendation.
CONTROL = "identity"
QUIET, FULL = "quiet", "full"
# The two loads of a burst: during it, and on the quiet server after it.
BURST, RECOVERY = "burst", "recovery"

# All fixed before a run, and recorded in the result.
TOLERANCES = {
    # A candidate may be worse than the baseline by this much.
    "margin": 1.05,
    # The interquartile range of a policy's own rounds, relative to their median.
    "max_spread": 0.10,
    "min_rounds": 5,
    # Share of the time that the worker of the full server wants its CPU.
    "min_busy": 0.9,
    # Share of the requested rate that a quiet server has to get.
    "min_rate": 0.9,
    # Smaller output by at least this share counts as smaller.
    "size_gain": 0.02,
    # CPU time lower by at least this share counts as cheaper.
    "cpu_gain": 0.05,
    # After a burst the server has recovered at a response that takes and weighs what the
    # same requests did before, within these, and so do this many from it: the median of
    # their times and the mean of their sizes, in which a few larger ones show.
    "recovery_window": 20,
    "recovery_margin": 1.10,
    # Under a memory budget, the share of plain responses may differ from the baseline's
    # by this much; more, and they did not do the same work.
    "fallback_gap": 0.01,
}


def saturated(load):
    """Whether the server was asked for all it can do."""
    return load == BURST or load.startswith(FULL)


def recovery_ms(before, after, ended):
    """The milliseconds from the end of a burst to the first window of responses that are
    as before it, or None. `before` and `after` are (start, request, seconds, bytes)."""
    known = {}
    for _, request, took, wire in before:
        known.setdefault(request, []).append((took, wire))
    known = {
        request: [statistics.median(column) for column in zip(*values, strict=True)]
        for request, values in known.items()
    }
    # A response to a request that was not sent before has nothing to be held against.
    ratios = [
        (start, took / known[request][0], wire / known[request][1])
        for start, request, took, wire in after
        if request in known
    ]
    size = TOLERANCES["recovery_window"]
    for at in range(len(ratios) - size + 1):
        starts, times, sizes = zip(*ratios[at : at + size], strict=True)
        # The first of the window too: half of it could otherwise still be the burst.
        if (
            times[0] <= TOLERANCES["recovery_margin"]
            and sizes[0] <= 1 + TOLERANCES["size_gain"]
            and statistics.median(times) <= TOLERANCES["recovery_margin"]
            and statistics.fmean(sizes) <= 1 + TOLERANCES["size_gain"]
        ):
            return max(0.0, (starts[0] - ended) * 1000)
    return None


def quartiles(values):
    return statistics.quantiles(values, n=4, method="inclusive")


def spread(values):
    low, middle, high = quartiles(values)
    return (high - low) / middle if middle else 0.0


def median(rows, key):
    return statistics.median(row[key] for row in rows)


def expected_codings(offers):
    """What the baseline has to send to clients with these Accept-Encoding values."""
    found = set()
    for accept in offers:
        names = {part.partition(";")[0].strip() for part in (accept or "").split(",")}
        found.update(["zstd"] if "zstd" in names else ["gzip"] if "gzip" in names else [])
    return found


def baseline_reason(cell, hashes):
    """Why the baseline of this cell is not the agreed one, or None."""
    rows = cell["policies"].get(BASELINE)
    if not rows:
        return f"baseline mismatch: there is no {BASELINE}"
    if hashes.get(BASELINE) != BASELINE_SHA256:
        return f"baseline mismatch: the directives of {BASELINE} are not the agreed ones"
    missing = expected_codings(cell["offers"]) - set(cell["codings"].get(BASELINE, []))
    if missing:
        return f"baseline mismatch: {BASELINE} sent no {', '.join(sorted(missing))}"
    return None


def cell_reasons(cell, name, context):
    """Why policy `name` gets no performance verdict against the baseline in this cell."""
    reasons = []
    base = baseline_reason(cell, context["hashes"])
    if base:
        return [base]
    rows, fixed = cell["policies"][name], cell["policies"][BASELINE]
    if len(rows) != len(fixed):
        return ["baseline mismatch: not the same rounds"]
    if not context["dedicated"]:
        reasons.append("shared runner: measurements only")
    if cell["load"] == RECOVERY and any(row["recovery_ms"] is None for row in rows + fixed):
        reasons.append("no recovery: not as before the burst within the time measured")
    if "-mem" in cell["load"]:
        gap = abs(median(rows, "fallbacks") - median(fixed, "fallbacks"))
        if gap > TOLERANCES["fallback_gap"]:
            reasons.append(f"baseline mismatch: plain responses differ by {gap:.0%}")
    if len(rows) < TOLERANCES["min_rounds"]:
        reasons.append(f"too few rounds: {len(rows)}")
        return reasons
    if saturated(cell["load"]):
        busy = min(median(rows, "busy"), median(fixed, "busy"))
        if busy < TOLERANCES["min_busy"]:
            reasons.append(f"throughput limit: the worker was only {busy:.0%} busy")
        key = "rps"
    else:
        rate = min(median(rows, "rps"), median(fixed, "rps"))
        if rate < TOLERANCES["min_rate"] * context["rate"]:
            reasons.append(f"throughput limit: only {rate:.0f} requests/s of the requested rate")
        key = "link"
    worst = max(spread([row[key] for row in group]) for group in (rows, fixed))
    if worst > TOLERANCES["max_spread"]:
        reasons.append(f"noise: the rounds spread {worst:.0%} of their median")
    return reasons


def verdict(cell, name, context):
    """ "holds", "does not hold" or "no verdict" with the reasons, against the baseline."""
    reasons = cell_reasons(cell, name, context)
    result = {key: cell[key] for key in ("workload", "split", "load")}
    result["policy"] = name
    if not reasons:
        higher = saturated(cell["load"])
        key = "rps" if higher else "link"
        pairs = zip(cell["policies"][name], cell["policies"][BASELINE], strict=True)
        # Above 1 is worse.
        ratios = [1 + (b[key] - a[key]) / b[key] if higher else a[key] / b[key] for a, b in pairs]
        low, middle, high = quartiles(ratios)
        result["worse_by"] = [low - 1, middle - 1, high - 1]
        if high - low > abs(middle - TOLERANCES["margin"]):
            reasons = [
                "noise: the differences within the rounds are wider than their distance to the margin"
            ]
        else:
            holds = middle <= TOLERANCES["margin"]
            result["verdict"] = "holds" if holds else "does not hold"
    if reasons:
        result["verdict"] = "no verdict"
    result["reasons"] = reasons
    return result


def claims(cells, split, context):
    """For each workload and policy of a split, its figures relative to the baseline: the
    size of the whole request sequence, and the worst CPU time and bytes under load.
    "sure" says that the CPU time of every load of it can be relied on."""
    found, unequal = {}, set()
    for cell in cells:
        if cell["split"] != split:
            continue
        if baseline_reason(cell, context["hashes"]):
            unequal.add(cell["workload"])
            continue
        fixed = cell["policies"][BASELINE]
        for name, rows in cell["policies"].items():
            if name in (BASELINE, CONTROL):
                continue
            noisy = max(spread([row["cpu"] for row in group]) for group in (rows, fixed))
            sure = not cell_reasons(cell, name, context) and noisy <= TOLERANCES["max_spread"]
            claim = found.setdefault(
                (cell["workload"], name),
                {
                    "size": cell["size"][name] / cell["size"][BASELINE],
                    "cpu": 0,
                    "loaded": 0,
                    "sure": True,
                },
            )
            claim["cpu"] = max(claim["cpu"], median(rows, "cpu") / median(fixed, "cpu"))
            claim["loaded"] = max(claim["loaded"], median(rows, "bytes") / median(fixed, "bytes"))
            claim["sure"] = claim["sure"] and sure
    # A load without the agreed baseline has no figures here, but it is one of the loads.
    for (workload, _), claim in found.items():
        claim["sure"] = claim["sure"] and workload not in unequal
    return found


SMALLER = "smaller output; CPU time not established"
SMALLER_AT_COST = "smaller output at comparable CPU time"
CHEAPER = "less CPU time at comparable output"


def claimed(claim):
    """What these figures allow to say for the policy, or None."""
    gain, cheap = TOLERANCES["size_gain"], TOLERANCES["cpu_gain"]
    # The idle size says nothing if the output under load is larger.
    if claim["size"] <= 1 - gain and claim["loaded"] <= 1 + gain:
        # Without a sure CPU time, only the size is claimed.
        if not claim["sure"]:
            return SMALLER
        if claim["cpu"] <= TOLERANCES["margin"]:
            return SMALLER_AT_COST
    elif (
        claim["sure"]
        and claim["cpu"] <= 1 - cheap
        and max(claim["size"], claim["loaded"]) <= 1 + gain
    ):
        return CHEAPER
    return None


def recommendations(cells, context):
    """Per workload, the policies that beat the baseline: smaller output at comparable CPU
    time, or less CPU time at comparable output. The held-out corpus confirms one only if
    its own figures allow the same claim, or one that includes it."""
    held = claims(cells, "holdout", context)
    result = []
    for (workload, name), claim in claims(cells, "explore", context).items():
        kind = claimed(claim)
        if not kind:
            continue
        other = held.get((workload, name))
        if other is None:
            confirmed = "not measured"
        else:
            enough = {kind, SMALLER_AT_COST} if kind == SMALLER else {kind}
            confirmed = "confirmed" if claimed(other) in enough else "not confirmed"
        result.append(
            {
                "workload": workload,
                "policy": name,
                "claim": kind,
                "bytes_of_baseline": claim["size"],
                "cpu_of_baseline": claim["cpu"] if claim["sure"] else None,
                "held_out": confirmed,
            }
        )
    return result


def judge(result):
    """Adds verdicts and recommendations to a result."""
    inputs = result["inputs"]
    context = {
        "hashes": {name: policy["sha256"] for name, policy in inputs["policies"].items()},
        "dedicated": inputs["runner"] == "dedicated",
        "rate": inputs["rate"],
    }
    result["verdicts"], result["recommendations"] = [], []
    if result["status"] != "ok":
        return result
    result["verdicts"] = [
        verdict(cell, name, context)
        for cell in result["cells"]
        for name in cell["policies"]
        if name not in (BASELINE, CONTROL)
    ]
    # A policy that does not hold under full load is never recommended for that workload.
    slower = {
        (item["workload"], item["policy"])
        for item in result["verdicts"]
        if saturated(item["load"]) and item["verdict"] == "does not hold"
    }
    result["recommendations"] = [
        item
        for item in recommendations(result["cells"], context)
        if (item["workload"], item["policy"]) not in slower
    ]
    return result


def recovered(rows):
    """The recovery time of the rounds, for the table."""
    if any(row["recovery_ms"] is None for row in rows):
        return "not in every round"
    return f"{median(rows, 'recovery_ms'):.0f}"


def markdown(result):
    """The short tables of a result."""
    inputs = result["inputs"]
    lines = [
        "# Compression comparison",
        "",
        f"commit {inputs['commit']}, {inputs['server']}, {inputs['runner']} runner,"
        f" {inputs['rounds']} rounds of {inputs['seconds']} s,"
        f" {inputs.get('protocol', 'http/1.1')}, link"
        f" {inputs['link']} Mbit/s modeled, baseline {BASELINE}",
        "",
    ]
    if result["status"] != "ok":
        return "\n".join([*lines, f"**Invalid run, no verdict:** {result['error']}", ""])
    for cell in result["cells"]:
        recovery = cell["load"] == RECOVERY
        lines += [
            f"## {cell['workload']} ({cell['split']}), {cell['load']}",
            "",
            "| policy | req/s | TTFB p50/p95/p99 ms | TTLB p50/p95/p99 ms | bytes/resp |"
            " CPU us/resp | peak RSS KiB | fallbacks | rps spread |"
            + (" recovery ms |" if recovery else ""),
            "|---|---|---|---|---|---|---|---|---|" + ("---|" if recovery else ""),
        ]
        for name, rows in cell["policies"].items():
            times = [
                "/".join(f"{median(rows, f'{kind}{p}') * 1000:.3f}" for p in (50, 95, 99))
                for kind in ("ttfb", "ttlb")
            ]
            label = f"{name} (control)" if name == CONTROL else name
            rps_spread = spread([row["rps"] for row in rows]) if len(rows) > 1 else 0
            lines.append(
                f"| {label} | {median(rows, 'rps'):.0f} | {times[0]} | {times[1]} |"
                f" {median(rows, 'bytes'):.0f} | {median(rows, 'cpu'):.0f} |"
                f" {median(rows, 'peak'):.0f} | {median(rows, 'fallbacks'):.1%} |"
                f" {rps_spread:.0%} |" + (f" {recovered(rows)} |" if recovery else "")
            )
        lines.append("")
    if records := result.get("records"):
        lines += [
            "## Streamed records, medians in ms",
            "",
            "| protocol | policy | coding | first record | between records | upstream to client |",
            "|---|---|---|---|---|---|",
        ]
        lines += [
            f"| {row['protocol']} | {row['policy']} | {row['coding']} |"
            f" {row['first_record_median_ms']} | {row['inter_record_median_ms']} |"
            f" {row['record_latency_median_ms']} |"
            for row in records
        ]
        lines.append("")
    lines += ["## Verdicts against the baseline", ""]
    for item in result["verdicts"]:
        why = f": {'; '.join(item['reasons'])}" if item["reasons"] else ""
        lines.append(
            f"- {item['workload']} ({item['split']}) {item['load']} {item['policy']}:"
            f" {item['verdict']}{why}"
        )
    lines += ["", "## Recommendations", ""]
    lines += [
        f"- {item['workload']}: {item['policy']}, {item['claim']}"
        f" ({item['bytes_of_baseline']:.0%} of the idle output size; held-out corpus: {item['held_out']})"
        for item in result["recommendations"]
    ] or ["- none"]
    lines += ["", "No entry here changes a default.", ""]
    return "\n".join(lines)
