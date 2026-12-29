"""Whether keeping compressed responses pays off, from the figures of a comparison.

The criteria were fixed before the first measurement; docs/README.md has the reasons. A
result has cells: a workload and a load, with one row per round for each server. No server
is needed here.
"""

import statistics

SCHEMA = "autocompress-reuse/1"
PLAIN, BASELINE, REUSE, CEILING = "plain", "recompress", "reuse", "ceiling"
ARMS = (PLAIN, BASELINE, REUSE, CEILING)
QUIET, FULL = "quiet", "full"
WARM, COLD, PRIVATE = "warm", "cold", "private"
# Cells in which a share of the pages is purged all the time.
CHURN = "churn"

# The first six are ratios to the baseline, by the median of the rounds.
CRITERIA = {
    "cpu": 0.70,
    "p95": 1.05,
    "p99": 1.10,
    "cold_p95": 1.25,
    "private_cpu": 1.05,
    "bytes": 1.02,
    # Encodings per public response of the warm cell.
    "encodes": 0.05,
    # Bytes kept for the variants, relative to those of the identity bodies.
    "kept": 0.50,
    # Peak memory of the worker, in MiB above the baseline's.
    "rss_mib": 16,
    # The share of public responses that have to come from a variant to break even on CPU.
    "cutoff": 0.50,
}
# The cells that the criteria are about, by the names of compare_reuse.py. Without one of them
# there is no verdict: each kind of private response has to meet its criterion, for one.
NEEDED = (
    "warm-quiet",
    "warm-full",
    "cold-quiet",
    "private-credentials",
    "private-anonymous",
    "churn-100",
    "churn-20",
    "churn-5",
)
# When the figures are good enough for a verdict. This is about every cell of a result, also about
# one without a criterion.
ELIGIBLE = {"rounds": 5, "spread": 0.10, "busy": 0.9}

GO, NATIVE_ONLY, NO_GO, NONE = "go", "native only", "no-go", "no verdict"


def median(rows, key):
    return statistics.median(row[key] for row in rows)


def spread(values):
    """The interquartile range relative to the median."""
    low, middle, high = statistics.quantiles(values, n=4, method="inclusive")
    return (high - low) / middle if middle else 0.0


def cells(result, workload, load=None):
    return [
        cell
        for cell in result["cells"]
        if cell["workload"] == workload and load in (None, cell["load"])
    ]


def missing(result):
    """What the run lacks for a verdict."""
    reasons = [] if result["dedicated"] else ["the host is not named --dedicated"]
    names = {cell["name"] for cell in result["cells"]}
    reasons += [f"no cell {name}" for name in NEEDED if name not in names]
    for cell in result["cells"]:
        where = cell["name"]
        for arm in ARMS:
            rows = cell["arms"].get(arm, [])
            if len(rows) < ELIGIBLE["rounds"]:
                reasons.append(f"{where}, {arm}: {len(rows)} rounds")
                continue
            if spread([row["cpu_us"] for row in rows]) > ELIGIBLE["spread"]:
                reasons.append(f"{where}, {arm}: the rounds spread too much")
            if cell["load"] == FULL and median(rows, "busy") < ELIGIBLE["busy"]:
                reasons.append(f"{where}, {arm}: the worker was not busy enough")
    return reasons


def cutoff(result, arm):
    """The lowest reused share at which the arm uses no more CPU time than the baseline, or
    None if it does so nowhere. Between two cells it is on the line through them."""
    points = sorted(
        (
            median(cell["arms"][arm], "reused"),
            median(cell["arms"][arm], "cpu_us") / median(cell["arms"][BASELINE], "cpu_us"),
        )
        for cell in cells(result, WARM, FULL) + cells(result, CHURN, FULL)
    )
    if not points or points[-1][1] > 1:
        return None
    # From the highest share down, so that a dip at a low share does not count.
    share, ratio = points[-1]
    for lower, worse in reversed(points[:-1]):
        if worse > 1:
            return lower + (share - lower) * (worse - 1) / (worse - ratio)
        share, ratio = lower, worse
    return share


def checks(result, arm):
    """Each criterion for this arm: name, figure and whether it holds."""
    found = []

    def add(name, figure, limit):
        found.append(
            {"name": name, "figure": figure, "holds": figure is not None and figure <= limit}
        )

    def ratios(name, workload, key, load=None):
        for cell in cells(result, workload, load):
            figure = median(cell["arms"][arm], key) / median(cell["arms"][BASELINE], key)
            limit = CRITERIA[name]
            add(f"{name}, {workload}, {cell['load']}", figure, limit)

    ratios("cpu", WARM, "cpu_us")
    ratios("p95", WARM, "p95_ms")
    ratios("p99", WARM, "p99_ms")
    ratios("cold_p95", COLD, "p95_ms")
    ratios("private_cpu", PRIVATE, "cpu_us")
    ratios("bytes", WARM, "bytes")
    for cell in cells(result, WARM):
        rows, base = cell["arms"][arm], cell["arms"][BASELINE]
        load = cell["load"]
        add(f"encodes, {load}", median(rows, "encodes"), CRITERIA["encodes"])
        kept = median(rows, "kept_bytes") / result["identity_bytes"]
        add(f"kept, {load}", kept, CRITERIA["kept"])
        more = median(rows, "rss_mib") - median(base, "rss_mib")
        add(f"rss_mib, {load}", more, CRITERIA["rss_mib"])
    add("cutoff", cutoff(result, arm), CRITERIA["cutoff"])
    return found


def wrong(result, arms):
    """Responses with bytes that this client must not get at that time."""
    return sum(
        row["wrong"]
        for cell in result["cells"]
        for arm in arms
        for row in cell["arms"].get(arm, [])
    )


def judge(result):
    """The verdict with its reasons. Wrong bytes decide it alone, also on a shared host."""
    if count := wrong(result, (REUSE,)):
        return {"verdict": NO_GO, "reasons": [f"{count} wrong responses"], "checks": {}}
    reasons = missing(result)
    if count := wrong(result, (PLAIN, BASELINE, CEILING)):
        reasons.append(f"{count} wrong responses from the servers it is compared with")
    if reasons:
        return {"verdict": NONE, "reasons": reasons, "checks": {}}
    found = {arm: checks(result, arm) for arm in (REUSE, CEILING)}
    failed = {arm: [row["name"] for row in rows if not row["holds"]] for arm, rows in found.items()}
    # The ceiling is about hits. It says nothing on cold, private or changing pages.
    unmet = [name for name in failed[CEILING] if not name.startswith(("cold", "private", "cutoff"))]
    if not failed[REUSE]:
        verdict = GO
    elif not unmet:
        verdict = NATIVE_ONLY
    else:
        verdict = NO_GO
    return {"verdict": verdict, "reasons": failed[REUSE], "checks": found}
