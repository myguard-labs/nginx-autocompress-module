#!/usr/bin/env python3
"""The cost table of src/choose.rs, made from the measurements in codec-costs.csv.

    ci/tools/cost-table.py           write the table into src/choose.rs
    ci/tools/cost-table.py --check   only compare; exit 1 if it is out of date

A measurement on another CPU needs the same columns, the date and the CPU in the first
lines, and for each coding and level the same bodies.
"""

import collections
import csv
import math
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
DATA = TOOLS / "codec-costs.csv"
SOURCE = TOOLS.parents[1] / "src" / "choose.rs"
BEGIN = "// Made by ci/tools/cost-table.py: do not edit.\n"
END = "// End of what ci/tools/cost-table.py makes.\n"

# The body that stands for each size class of src/choose.rs, and whether the encoder knows
# its length. The last class is for bodies of unknown length.
CLASSES = [(1024, 1), (4096, 1), (16384, 1), (65536, 1), (262144, 1), (16384, 0)]
CODINGS = {"gzip": "Gzip", "deflate": "Deflate", "zstd": "Zstd", "br": "Br"}
# A gzip header and trailer take 18 bytes, those of zlib 6. The data between them is the same.
DEFLATE_SAVES = 12


def mean(values):
    """The geometric mean: every file counts the same, however well it compresses."""
    return math.exp(sum(map(math.log, values)) / len(values))


def read(lines):
    """The facts of the first lines, and per coding, level and body the measured values."""
    facts, rows = {}, []
    for line in lines:
        if line.startswith("#"):
            name, _, value = line[1:].partition(":")
            facts[name.strip()] = value.strip()
        else:
            rows.append(line)
    costs = collections.defaultdict(dict)
    for row in csv.DictReader(rows):
        option = costs[row["coding"], int(row["level"])]
        body = option.setdefault((int(row["size"]), int(row["known"])), {})
        if row["file"] in body:
            raise SystemExit(f"error: measured twice: {row}")
        body[row["file"]] = (float(row["us"]), int(row["out"]))
    return facts, costs


def table(facts, costs):
    """The generated part of src/choose.rs."""
    lines = [
        f"/// Measured {facts['date']} on: {facts['cpu']}.",
        "/// Nanoseconds of CPU time, then bytes sent, for a body of each size class.",
        "#[rustfmt::skip]",
        "pub const COSTS: &[Cost] = &[",
    ]
    files = {}
    for (coding, level), bodies in sorted(
        costs.items(), key=lambda c: (list(CODINGS).index(c[0][0]), c[0][1])
    ):
        times, sizes = [], []
        for size, known in CLASSES:
            # Only zstd was measured without the length. gzip never uses it, and Brotli
            # takes it as a hint.
            body = bodies.get((size, known)) or bodies[size, 1]
            if files.setdefault(size, set(body)) != set(body):
                raise SystemExit(f"error: {coding} {level}, {size} bytes: other files")
            times.append(round(1000 * mean([us for us, _ in body.values()])))
            sizes.append(round(mean([out for _, out in body.values()])))
        lines.append(f"    cost({CODINGS[coding]}, {level}, {times}, {sizes}),")
    return "\n".join([*lines, "];", ""])


def main(arguments):
    if arguments not in ([], ["--check"]):
        raise SystemExit(__doc__)
    with open(DATA, encoding="ascii") as file:
        facts, costs = read(file)
    for coding, level in list(costs):
        if coding == "gzip":
            costs["deflate", level] = {
                body: {name: (us, out - DEFLATE_SAVES) for name, (us, out) in files.items()}
                for body, files in costs[coding, level].items()
            }
    source = SOURCE.read_text(encoding="utf-8")
    before, begin, rest = source.partition(BEGIN)
    _, end, after = rest.partition(END)
    if not begin or not end:
        raise SystemExit(f"error: {SOURCE} has no place for the table")
    made = before + begin + table(facts, costs) + end + after
    if arguments:
        if made != source:
            raise SystemExit("error: the table in src/choose.rs is out of date")
    elif made != source:
        SOURCE.write_text(made, encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1:])
