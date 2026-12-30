#!/usr/bin/env python3
"""What a change of the compression settings would do, without a server.

    tools/offline-replay.py CONFIG BUCKETS [--measured result.json] [--json]

CONFIG names the settings of today and one or more to try on a canary. BUCKETS counts
anonymous requests by MIME class, size, codings of the client and load step. The choice
of each comes from src/choose.rs of this checkout, built with rustc for the run. The
README has the formats and how to make buckets from the access log.

Every CPU and byte figure from the buckets is a MODEL ESTIMATE: the cost table of
src/choose.rs, scaled to the size of the bucket. MEASURED figures come only from a
result.json of "ci/t/compare-modes.py --matrix", over its own workloads.

Exit status: 0, with or without differences; 2 for a usage or input error; 1 if the
selector could not be built or asked.
"""

import argparse
import importlib.util
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
CONFIG_SCHEMA = "autocompress-replay-config/1"
BUCKET_SCHEMA = "autocompress-replay-buckets/1"
MEASURED_SCHEMA = "autocompress-compare/1"
# MIME class of a bucket to a Content-Type that stands for it. src/types.rs says whether
# that type is compressed.
TYPES = {
    "json": "application/json",
    "html": "text/html",
    "css": "text/css",
    "js": "application/javascript",
    "svg": "image/svg+xml",
    "xml": "application/xml",
    "text": "text/plain",
    "image": "image/png",
    "binary": "application/octet-stream",
}
# The workloads of the comparison matrix that are made of these classes.
WORKLOADS = {"json": ("json",), "html": ("html",), "jscss": ("js", "css")}
# --dimension adaptive has the same classes, with other documents.
WORKLOADS |= {f"adaptive-{name}": classes for name, classes in WORKLOADS.items()}
# The same JSON, asked for by clients that take other codings.
WORKLOADS |= dict.fromkeys(("json-gzip", "json-br-gzip", "json-zstd-gzip", "json-dcz"), ("json",))
WORKLOADS["media"] = ("svg", "text", "image")
PREFER = ("smaller", "balanced", "faster")
MIN_LENGTH = 256
LARGEST = 2**53
MOST_BYTES = 16 * 1024 * 1024
NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
# The helper prints its heading at once.
HEADING_SECONDS = 60


class InputError(Exception):
    """A file that the tool does not take. The message never repeats a value of it."""


class Config(NamedTuple):
    # In the order that wins a near-tie, "all" and its exclusions resolved.
    codings: tuple
    dcz: bool
    dcb: bool
    # Whether dcb wins from dcz for a client that likes both as much.
    dcb_first: bool
    prefer: str
    min_length: int


class Bucket(NamedTuple):
    mime: str
    size: int | None
    codings: tuple
    step: int
    responses: int


def refused(_):
    raise InputError("NaN and Infinity are not numbers here")


def unique(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise InputError("a field is there twice in one object")
    return found


def load(path):
    try:
        with open(path, "rb") as file:
            data = file.read(MOST_BYTES + 1)
        if len(data) > MOST_BYTES:
            raise InputError("the file is larger than 16 MiB")
        return json.loads(data, parse_constant=refused, object_pairs_hook=unique)
    except OSError as error:
        raise InputError(f"cannot read it: {error.strerror}") from None
    except (ValueError, RecursionError):
        raise InputError("it is not JSON") from None


def fields(value, what, required, optional=()):
    if not isinstance(value, dict):
        raise InputError(f"{what} is not an object")
    if value.keys() - {*required, *optional}:
        allowed = ", ".join((*required, *optional))
        raise InputError(f"{what} has an unknown field; allowed are {allowed}")
    if missing := [name for name in required if name not in value]:
        raise InputError(f"{what} lacks {', '.join(missing)}")
    return value


def integer(value, what, lowest, highest=LARGEST):
    if type(value) is not int or not lowest <= value <= highest:
        raise InputError(f"{what} is not a whole number from {lowest} to {highest}")
    return value


def parse_codings(text, names):
    """The value of autocompress_codings, by the rules of the module: "all" with
    exclusions, or a list in the order that wins a near-tie."""
    if not isinstance(text, str) or not text.split():
        raise InputError("autocompress_codings is not a list of names")
    words = text.lower().split()
    every = words[0] == "all"
    chosen, excluded, dcz, no_dcz = [], set(), False, False
    for word in words[every:]:
        exclude = word.startswith("-")
        name = word.removeprefix("-")
        if (
            name not in (*names, "dcz", "dcb")
            or exclude != every
            and not (name == "dcz" and exclude)
        ):
            raise InputError("autocompress_codings has a name that it cannot take there")
        if name in excluded or name in chosen or name == "dcz" and (dcz or no_dcz):
            raise InputError("autocompress_codings has a name twice")
        if name == "dcb" and not exclude:
            chosen.append(name)
        elif name == "dcz":
            no_dcz, dcz = exclude, not exclude
        elif exclude:
            excluded.add(name)
        else:
            chosen.append(name)
    if every:
        return tuple(name for name in names if name not in excluded), not no_dcz
    if no_dcz and "zstd" not in chosen:
        raise InputError('autocompress_codings has "-dcz" without "zstd"')
    chosen = [name for name in chosen if name != "dcb"]
    return tuple(chosen), dcz or "zstd" in chosen and not no_dcz


def offers_dcb(text):
    """Whether a value that parse_codings() took offers dcb: "all" does unless it leaves
    out dcb, br or dictionaries, a list only if it names it."""
    words = text.lower().split()
    if words[0] == "all":
        return not {"-dcb", "-br", "-dcz"} & set(words)
    return "dcb" in words


def prefers_dcb(text):
    """Whether such a value names dcb before what offers dcz: "all" never does."""
    before, dcb, _ = " ".join(text.lower().split()).partition("dcb")
    words = before.split()
    return bool(dcb) and not {"all", "dcz", "zstd"} & set(words)


def parse_config(value, what, names):
    known = ("autocompress_codings", "autocompress_prefer", "gzip_min_length")
    fields(value, what, (), known)
    text = value.get("autocompress_codings", "all")
    codings, dcz = parse_codings(text, names)
    prefer = value.get("autocompress_prefer", "balanced")
    if prefer not in PREFER:
        raise InputError(f"{what}: autocompress_prefer is not smaller, balanced or faster")
    length = integer(value.get("gzip_min_length", MIN_LENGTH), f"{what}: gzip_min_length", 0)
    # Without dcz there is nothing that dcb could go before.
    dcb_first = dcz and prefers_dcb(text)
    return Config(codings, dcz, offers_dcb(text), dcb_first, prefer, length)


def parse_configs(value, names):
    fields(value, "the configuration", ("schema", "baseline", "canaries"))
    if value["schema"] != CONFIG_SCHEMA:
        raise InputError(f"the schema is not {CONFIG_SCHEMA}")
    canaries = value["canaries"]
    if not isinstance(canaries, dict) or not canaries:
        raise InputError("canaries is not an object with at least one configuration")
    if not all(NAME.match(name) for name in canaries):
        raise InputError("a canary name is not 1 to 64 of letters, digits, _ . -")
    baseline = parse_config(value["baseline"], "baseline", names)
    return baseline, {
        name: parse_config(config, f"canary {name}", names) for name, config in canaries.items()
    }


def parse_buckets(value, names, steps):
    fields(value, "the input", ("schema", "buckets"))
    if value["schema"] != BUCKET_SCHEMA:
        raise InputError(f"the schema is not {BUCKET_SCHEMA}")
    rows = value["buckets"]
    if not isinstance(rows, list) or not rows:
        raise InputError("buckets is not a list with at least one bucket")
    buckets = []
    for number, row in enumerate(rows):
        what = f"bucket {number}"
        fields(row, what, ("mime", "size", "codings", "step", "count"))
        if not isinstance(row["mime"], str) or row["mime"] not in TYPES:
            raise InputError(f"{what}: unknown MIME class; known are {', '.join(TYPES)}")
        size = row["size"]
        if size != "unknown":
            integer(size, f"{what}: size", 1)
        codings = row["codings"]
        if not isinstance(codings, list) or any(c not in names for c in codings):
            raise InputError(f"{what}: unknown codec; known are {', '.join(names)}")
        if len(set(codings)) != len(codings):
            raise InputError(f"{what}: a codec is there twice")
        step = integer(row["step"], f"{what}: step", 0, steps - 1)
        count = integer(row["count"], f"{what}: count", 1)
        size = None if size == "unknown" else size
        ordered = tuple(name for name in names if name in codings)
        buckets.append(Bucket(row["mime"], size, ordered, step, count))
    return buckets


def build_helper(directory):
    """The program that asks src/choose.rs, built from this checkout."""
    source = ROOT / "ci" / "unit" / "examples" / "replay-choose.rs"
    program = Path(directory) / "replay-choose"
    command = [os.environ.get("RUSTC", "rustc"), "--edition", "2024", "-O"]
    subprocess.run([*command, "-o", program, source], check=True, timeout=600)
    return program


def ask(helper, questions):
    done = subprocess.run(
        [helper],
        input="".join(f"{q}\n" for q in questions),
        capture_output=True,
        text=True,
        check=True,
        timeout=600,
    )
    lines = done.stdout.splitlines()
    if len(lines) != len(questions) + 2:
        raise RuntimeError("the selector did not answer every question")
    return lines[2:]


def heading(helper):
    """The load steps and the codings, as src/choose.rs has them."""
    try:
        done = subprocess.run(
            [helper],
            input="",
            capture_output=True,
            text=True,
            check=True,
            timeout=HEADING_SECONDS,
        )
        steps, codings = done.stdout.splitlines()[:2]
        (first, count), (second, *names) = steps.split(), codings.split()
        if (first, second) != ("steps", "codings") or not names:
            raise ValueError
        return int(count), tuple(names)
    except ValueError:
        raise RuntimeError("it did not name the load steps and the codings") from None


def sizes_of_classes():
    """The body that stands for each size class in the measurements, unknown length last."""
    spec = importlib.util.spec_from_file_location("cost_table", ROOT / "ci/tools/cost-table.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [size for size, _ in module.CLASSES]


def question(config, bucket):
    size = "unknown" if bucket.size is None else bucket.size
    return "\t".join(
        (
            config.prefer,
            ",".join(config.codings) or "-",
            ",".join(bucket.codings) or "-",
            str(size),
            str(bucket.step),
            TYPES[bucket.mime],
        )
    )


def estimate(answer, config, bucket, representative):
    """The choice as words, and the CPU nanoseconds and bytes of one response."""
    words = answer.split()
    if words[0] == "plain":
        size = bucket.size or representative[-1]
        return "plain", 0.0, float(size), words[1]
    coding, level, size_class, nanoseconds, out = words
    body = representative[int(size_class)]
    if bucket.size is not None and bucket.size < config.min_length:
        return "plain", 0.0, float(bucket.size), "short"
    scale = (bucket.size or body) / body
    return f"{coding} {level}", int(nanoseconds) * scale, int(out) * scale, None


def replay(baseline, canaries, buckets, helper):
    representative = sizes_of_classes()
    configs = {"": baseline, **canaries}
    questions = [question(c, b) for c in configs.values() for b in buckets]
    answers = iter(ask(helper, questions))
    results = {
        name: [estimate(next(answers), config, b, representative) for b in buckets]
        for name, config in configs.items()
    }
    report = {}
    for name in canaries:
        total = {"responses": 0, "changed": 0}
        sums = {side: {"cpu_ms": 0.0, "bytes": 0.0} for side in ("baseline", "canary")}
        changes = []
        for bucket, old, new in zip(buckets, results[""], results[name], strict=True):
            total["responses"] += bucket.responses
            for side, row in (("baseline", old), ("canary", new)):
                sums[side]["cpu_ms"] += row[1] * bucket.responses / 1e6
                sums[side]["bytes"] += row[2] * bucket.responses
            if old[0] != new[0]:
                total["changed"] += bucket.responses
                changes.append(
                    {
                        "mime": bucket.mime,
                        "size": "unknown" if bucket.size is None else bucket.size,
                        "codings": list(bucket.codings),
                        "step": bucket.step,
                        "count": bucket.responses,
                        "from": old[0],
                        "to": new[0],
                        "cpu_ms_delta": (new[1] - old[1]) * bucket.responses / 1e6,
                        "bytes_delta": (new[2] - old[2]) * bucket.responses,
                    }
                )
        report[name] = {**total, **sums, "changes": changes}
    return report


def settings_of(directives):
    """The settings of a policy of the comparison matrix, None if it has others than
    those that a replay configuration can say."""
    found = {}
    for part in filter(None, (part.strip() for part in directives.split(";"))):
        name, _, value = part.partition(" ")
        if name in found:
            return None
        found[name] = value.strip()
    if found.pop("autocompress", None) != "on":
        return None
    if "gzip_min_length" in found:
        if not re.fullmatch(r"[0-9]{1,16}", found["gzip_min_length"]):
            return None
        found["gzip_min_length"] = int(found["gzip_min_length"])
    return found


def policy_of(result, config, names):
    for name, policy in result["inputs"]["policies"].items():
        found = settings_of(policy["directives"])
        if found is None:
            continue
        try:
            # The workloads of the matrix have no dictionary for dcb, so it makes no difference.
            theirs = parse_config(found, "a policy", names)
            if theirs._replace(dcb=config.dcb, dcb_first=config.dcb_first) == config:
                return name
        except InputError:
            continue
    return None


def label(value):
    """A name of the result that the report prints."""
    if not NAME.match(value):
        raise InputError("a name in the result is not 1 to 64 of letters, digits, _ . -")
    return value


def figure(value):
    if type(value) not in (int, float) or not 0 <= value <= LARGEST:
        raise InputError(f"a cpu or bytes figure is not a number from 0 to {LARGEST}")
    return value


def measured(result, baseline, canaries, buckets, names):
    if not isinstance(result, dict) or result.get("schema") != MEASURED_SCHEMA:
        raise InputError(f"the schema is not {MEASURED_SCHEMA}")
    if result.get("status") != "ok":
        raise InputError("the measurement was not valid")
    mimes = {bucket.mime for bucket in buckets}
    wanted = {name for name, classes in WORKLOADS.items() if mimes & set(classes)}
    try:
        base = policy_of(result, baseline, names)
        report = {}
        for name, config in canaries.items():
            policy = policy_of(result, config, names)
            if base is None or policy is None:
                report[name] = {"missing": "no policy of the result has these settings"}
                continue
            cells = []
            for cell in result["cells"]:
                if cell["workload"] not in wanted:
                    continue
                figures = {}
                for side, of in (("baseline", base), ("canary", policy)):
                    rows = cell["policies"][of]
                    figures[side] = {
                        key: statistics.median(figure(row[key]) for row in rows)
                        for key in ("cpu", "bytes")
                    }
                labels = {key: label(cell[key]) for key in ("workload", "split", "load")}
                cells.append(labels | figures)
            report[name] = {"policies": [label(base), label(policy)], "cells": cells}
            if not cells:
                report[name] = {"missing": "the result has no workload of these MIME classes"}
        return report
    except (KeyError, TypeError, AttributeError, statistics.StatisticsError):
        raise InputError("the result does not have the fields of a measurement") from None


def unknown_workloads(result):
    """The workloads of a result that WORKLOADS does not have, so no report shows them."""
    try:
        return sorted({label(cell["workload"]) for cell in result["cells"]} - WORKLOADS.keys())
    except (KeyError, TypeError):
        raise InputError("the result does not have the fields of a measurement") from None


def render(report):
    lines = []
    for name, found in report["model_estimate"].items():
        lines.append(f"canary {name}")
        old, new = found["baseline"], found["canary"]
        if not found["changes"]:
            lines.append(f"  no difference over {found['responses']} responses")
        else:
            lines.append(
                f"  MODEL ESTIMATE: {found['changed']} of {found['responses']} responses change"
            )
            for change in found["changes"]:
                codings = ",".join(change["codings"]) or "-"
                lines.append(
                    f"    {change['mime']} size {change['size']} codings {codings}"
                    f" step {change['step']} x{change['count']}:"
                    f" {change['from']} -> {change['to']},"
                    f" CPU {change['cpu_ms_delta']:+.2f} ms, bytes {change['bytes_delta']:+.0f}"
                )
            lines.append(
                f"  MODEL ESTIMATE total: CPU {old['cpu_ms']:.2f} -> {new['cpu_ms']:.2f} ms"
                f" ({new['cpu_ms'] - old['cpu_ms']:+.2f}), bytes {old['bytes']:.0f} ->"
                f" {new['bytes']:.0f} ({new['bytes'] - old['bytes']:+.0f})"
            )
        measurement = report.get("measured", {}).get(name)
        if measurement is None:
            continue
        if "missing" in measurement:
            lines.append(f"  MEASURED: none, {measurement['missing']}")
            continue
        lines.append(
            "  MEASURED per response, workloads of the comparison matrix, not your buckets"
            f" (policies {' -> '.join(measurement['policies'])}):"
        )
        for cell in measurement["cells"]:
            old, new = cell["baseline"], cell["canary"]
            lines.append(
                f"    {cell['workload']}/{cell['split']}/{cell['load']}:"
                f" CPU {old['cpu']:.1f} -> {new['cpu']:.1f} us,"
                f" bytes {old['bytes']:.0f} -> {new['bytes']:.0f}"
            )
    if report["notes"]:
        lines += [f"note: {note}" for note in report["notes"]]
    return "\n".join(lines) + "\n"


def run(options, helper):
    steps, names = heading(helper)
    files = {}
    for what, path in (("configuration", options.config), ("buckets", options.buckets)):
        try:
            files[what] = load(path)
        except InputError as error:
            raise InputError(f"{what}: {error}") from None
    baseline, canaries = parse_configs(files["configuration"], names)
    buckets = parse_buckets(files["buckets"], names, steps)
    notes = []
    offers = [(c.dcz, c.dcb, c.dcb_first) for c in (baseline, *canaries.values())]
    if len(set(offers)) > 1:
        notes.append(
            "dictionary responses (dcz, dcb) are not replayed; a change of them shows none"
        )
    report = {
        "model_estimate": replay(baseline, canaries, buckets, helper),
        "notes": notes,
    }
    if options.measured:
        try:
            result = load(options.measured)
            report["measured"] = measured(result, baseline, canaries, buckets, names)
            if unknown := unknown_workloads(result):
                notes.append(
                    "measured workloads that this tool does not know are left out: "
                    + ", ".join(unknown)
                )
        except InputError as error:
            raise InputError(f"measured result: {error}") from None
    return report


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("config", help="JSON with the baseline and the canaries")
    parser.add_argument("buckets", help="JSON with the workload buckets")
    parser.add_argument("--measured", help="result.json of the comparison matrix")
    parser.add_argument("--helper", help="a built replay-choose, instead of building one")
    parser.add_argument("--json", action="store_true", help="the report as JSON")
    options = parser.parse_args(arguments)
    try:
        with tempfile.TemporaryDirectory(prefix="autocompress-replay-") as directory:
            report = run(options, options.helper or build_helper(directory))
    except InputError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"error: the selector: {error}", file=sys.stderr)
        return 1
    json_text = json.dumps(report, indent=1, allow_nan=False) + "\n"
    sys.stdout.write(json_text if options.json else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
