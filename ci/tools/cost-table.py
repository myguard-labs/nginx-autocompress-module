#!/usr/bin/env python3
"""The cost table of src/choose.rs, made from the measurements in codec-costs.csv.

    ci/tools/cost-table.py           write the table into src/choose.rs
    ci/tools/cost-table.py --check   only compare; exit 1 if it is out of date
    ci/tools/cost-table.py --data FILE [--class NAME]
                                     print the table of other measurements, for each class
                                     that they have, or for one; nothing is written

A measurement on another CPU needs the same columns, the date and the CPU in the first
lines, and for each coding and level the same bodies. Measurements of held-out documents
are refused: those only judge a table.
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


def read(lines, kind=None):
    """The facts of the first lines, and per coding, level and body the measured values.
    With `kind`, only the rows of this class of body."""
    facts, rows = {}, []
    for line in lines:
        if line.startswith("#"):
            name, _, value = line[1:].partition(":")
            facts[name.strip()] = value.strip()
        else:
            rows.append(line)
    if facts.get("split", "train") != "train":
        raise SystemExit(f"error: no table from the split {facts['split']}, only from train")
    costs = collections.defaultdict(dict)
    for row in csv.DictReader(rows):
        if kind is not None and row.get("class") != kind:
            continue
        if kind is None and "class" in row:
            raise SystemExit("error: the measurements have classes, choose one")
        option = costs[row["coding"], int(row["level"])]
        body = option.setdefault((int(row["size"]), int(row["known"])), {})
        if row["file"] in body:
            raise SystemExit(f"error: measured twice: {row}")
        body[row["file"]] = (float(row["us"]), int(row["out"]))
    if not costs:
        raise SystemExit(f"error: no measurement of class {kind}")
    return facts, costs


def classes(lines):
    """The classes of body that the measurements have, none for those of one table."""
    rows = csv.DictReader(line for line in lines if not line.startswith("#"))
    return sorted({row["class"] for row in rows if "class" in row})


def with_deflate(costs):
    for coding, level in list(costs):
        if coding == "gzip":
            costs["deflate", level] = {
                body: {name: (us, out - DEFLATE_SAVES) for name, (us, out) in files.items()}
                for body, files in costs[coding, level].items()
            }
    return costs


def show(data, kind):
    """The tables of the measurements in `data`, for one class or each that they have."""
    lines = data.read_text(encoding="ascii").splitlines(keepends=True)
    found = classes(lines)
    if kind is not None and kind not in found:
        raise SystemExit(f"error: no measurement of class {kind}")
    for name in [kind] if kind is not None else found or [None]:
        facts, costs = read(lines, name)
        if name is not None:
            print(f"// class {name}")
        if "trial" in facts:
            print("// TRIAL: these figures mean nothing")
        print(table(facts, with_deflate(costs)), end="")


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
    if arguments[:1] == ["--data"] and len(arguments) in (2, 4):
        if len(arguments) == 4 and arguments[2] != "--class":
            raise SystemExit(__doc__)
        show(Path(arguments[1]), arguments[3] if len(arguments) == 4 else None)
        return
    if arguments not in ([], ["--check"]):
        raise SystemExit(__doc__)
    with open(DATA, encoding="ascii") as file:
        facts, costs = read(file)
    with_deflate(costs)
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
