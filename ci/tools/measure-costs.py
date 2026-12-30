#!/usr/bin/env python3
"""Measures what each coding and level costs for API JSON, HTML and JS/CSS, on this CPU.

    ci/tools/measure-costs.py --out DIR [--cpu N] [--trial]

Writes DIR/costs.csv in the form that ci/tools/cost-table.py reads, with the CPU, the date
and the versions in its first lines, and DIR/tables.rs with the table of each class. It
measures the training documents only, the held-out ones only judge. It
builds ci/tools/codec_costs.rs and runs it on one CPU. Nothing in the repository changes.
Run it on a quiet host. --trial shows in a few seconds that it all works; its figures are
marked and mean nothing.
"""

import argparse
import datetime
import os
import platform
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import adaptive_corpus

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parents[1]

LEVELS = {
    "gzip": (1, 2, 3, 4, 6, 9),
    "zstd": (-7, -3, -1, 1, 2, 3, 4, 5, 6, 7, 9, 12),
    "br": (0, 1, 2, 3, 4, 5, 6, 7, 9),
}
TRIAL_LEVELS = {"gzip": (1, 6), "zstd": (-1, 3), "br": (1, 5)}
# Runs of at least these milliseconds, the best one counts.
FULL, TRIAL = (4, 12), (1, 1)
# The crates whose C sources are the encoders.
ENCODERS = ("libz-ng-sys", "zstd-sys", "brotlic-sys")


def cpu_model(cpuinfo):
    lines = (line.split(":", 1) for line in cpuinfo.splitlines() if line.startswith("model name"))
    return next((parts[1].strip() for parts in lines), "unknown")


def versions(lock):
    """The version of each of ENCODERS in this Cargo.lock."""
    found = {}
    for package in tomllib.loads(lock)["package"]:
        if package["name"] in ENCODERS:
            found.setdefault(package["name"], []).append(package["version"])
    if missing := [name for name in ENCODERS if name not in found]:
        raise ValueError(f"not in Cargo.lock: {', '.join(missing)}")
    return ", ".join(f"{name} {' and '.join(found[name])}" for name in ENCODERS)


def header(cpu, trial, known):
    """The first lines of costs.csv."""
    lines = ["# What one body costs with each coding and level, per class of body."]
    if trial:
        lines.append("# trial: yes, a proof that it runs; the figures mean nothing")
    lines += [
        f"# date: {known['date']}",
        f"# cpu: {known['model']}, CPU {cpu}",
        f"# libraries: {known['libraries']}",
        "# windows: 32 KiB for gzip, 512 KiB for zstd and br",
        f"# commit: {known['commit']}",
        f"# kernel: {known['kernel']}; rustc: {known['rustc']}",
        "# split: train",
        "# coding, level; known: 1 if the encoder got the length; class, file, size: the body;",
        "# us: microseconds of CPU time; out: bytes after compression; mem: Encoder::size()",
    ]
    return "".join(f"{line}\n" for line in lines)


def said(*command, env=None):
    done = subprocess.run(command, capture_output=True, text=True, check=True, env=env)
    return done.stdout.strip()


def checkout(root):
    """The commit that is checked out, and whether tracked files differ from it."""
    git = ("git", "-c", f"safe.directory={root}", "-C", str(root))
    # A git hook that runs this names its own index or repository there.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    commit = said(*git, "rev-parse", "HEAD", env=env)
    changed = said(*git, "status", "--porcelain", "--untracked-files=no", env=env)
    return f"{commit}, with local changes" if changed else commit


def facts():
    return {
        "date": datetime.datetime.now(datetime.UTC).date().isoformat(),
        "model": cpu_model(Path("/proc/cpuinfo").read_text(encoding="utf-8")),
        "libraries": versions((ROOT / "Cargo.lock").read_text(encoding="utf-8")),
        "commit": checkout(ROOT),
        "kernel": platform.release(),
        "rustc": said("rustc", "--version"),
    }


def build():
    """Builds the measurement and returns the program. In ROOT, for .cargo/config.toml."""
    command = ["cargo", "build", "--locked", "--release", "-p", "autocompress-unit"]
    subprocess.run([*command, "--example", "codec-costs"], cwd=ROOT, check=True)
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target"))
    return (ROOT / target / "release" / "examples" / "codec-costs").resolve()


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cpu", type=int, default=min(os.sched_getaffinity(0)))
    parser.add_argument("--trial", action="store_true")
    options = parser.parse_args()
    if options.cpu not in os.sched_getaffinity(0):
        parser.error(f"--cpu {options.cpu}: not a CPU that this process may run on")
    adaptive_corpus.check()
    program = build()
    levels, (runs, milliseconds) = (TRIAL_LEVELS, TRIAL) if options.trial else (LEVELS, FULL)
    known = facts()
    options.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="autocompress-costs-") as directory:
        root = Path(directory)
        adaptive_corpus.write(root)
        arguments = [f"{coding}:{level}" for coding, found in levels.items() for level in found]
        done = subprocess.run(
            [program, str(runs), str(milliseconds), root / "train", *arguments],
            preexec_fn=lambda: os.sched_setaffinity(0, {options.cpu}),
            capture_output=True,
            text=True,
            check=False,
        )
    if done.returncode:
        raise ValueError(f"the measurement failed: {done.stderr.strip()}")
    data = options.out / "costs.csv"
    data.write_text(header(options.cpu, options.trial, known) + done.stdout, encoding="ascii")
    tables = subprocess.run(
        [sys.executable, TOOLS / "cost-table.py", "--data", data],
        capture_output=True,
        text=True,
        check=False,
    )
    if tables.returncode:
        raise ValueError(f"no table from {data}: {tables.stderr.strip()}")
    (options.out / "tables.rs").write_text(tables.stdout, encoding="utf-8")
    print(f"wrote {data} and {options.out / 'tables.rs'}" + (" (TRIAL)" if options.trial else ""))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"error: {error}")
