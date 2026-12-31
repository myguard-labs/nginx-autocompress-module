"""Publish source coverage with independently verified object and suite identities."""

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from collections import Counter
from itertools import groupby
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


# Fixed entry points and support files read by the coverage builds and suites.
BUILD_INPUTS = (
    ".cargo/config.toml",
    ".github/versions.env",
    ".github/workflows/ci-deep.yml",
    "Cargo.lock",
    "Cargo.toml",
    "README.md",
    "build.rs",
    "ci/run.sh",
    "ci/t/bench.py",
    "ci/fixtures/adaptive.json",
    "ci/t/codings.py",
    "ci/t/compare-modes.py",
    "ci/t/compare_matrix.py",
    "ci/t/compare_selector.py",
    "ci/t/compare_streams.py",
    "ci/t/compare_verdict.py",
    "ci/t/harness.py",
    "ci/t/malloc_trace.c",
    "ci/t/pool_faults.c",
    "ci/t/request_test.c",
    "ci/t/slow_clock.c",
    "ci/tools/adaptive_corpus.py",
    "ci/tools/build-filter.sh",
    "ci/tools/build-nginx.sh",
    "ci/tools/codec-costs.csv",
    "ci/tools/codec_costs.rs",
    "ci/tools/cost-table.py",
    "ci/tools/coverage-rustc.sh",
    "ci/tools/coverage.py",
    "ci/tools/coverage.sh",
    "ci/tools/env.sh",
    "ci/tools/install-tools.sh",
    "ci/tools/measure-costs.py",
    "ci/tools/memcheck.py",
    "ci/tools/versions-env.sh",
    "ci/unit/Cargo.toml",
    "ci/unit/trained.dict",
)
TRACKED_FIXTURES = (
    ":(glob)ci/fixtures/incompatible-zstd/**",
    ":(glob)ci/fixtures/incompatible-zstd-order/**",
    ":(glob)ci/fixtures/redirected-gzip/**",
    ":(glob)ci/fixtures/replaced-value/**",
    ":(glob)ci/t/nginx-conf/*.conf",
    ":(glob)ci/t/test_*.py",
    ":(glob)ci/unit/src/*.rs",
    ":(glob)ci/unit/tests/*.rs",
)


def run(*args):
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    if result.returncode or result.stderr:
        raise ValueError(f"{args[0]} (status {result.returncode}): {result.stderr.strip()}")
    return result.stdout


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def object_identity(path):
    identifiers = re.findall(
        r"^[ \t]*GNU[ \t]+0x[0-9a-f]+[ \t]+NT_GNU_BUILD_ID(?: \([^\r\n]*\))?"
        r"[ \t]+Build ID: ([0-9a-f]+)[ \t]*$",
        run("readelf", "-n", "-W", path),
        re.MULTILINE,
    )
    if len(identifiers) != 1:
        raise ValueError(f"expected a single ELF build ID in {path}")
    return {"name": path.name, "build_id": identifiers[0], "sha256": digest(path)}


def owned(path, suffix):
    path = (ROOT / path).resolve()
    if path.is_relative_to(ROOT / "src") and path.suffix == suffix:
        return path.relative_to(ROOT).as_posix()
    return None


def file_map(files, path):
    return files.setdefault(path, {"lines": {}, "branches": {}})


def hit(mapping, key, count):
    if type(count) is not int or count < 0:
        raise ValueError(f"invalid execution count for {key}")
    mapping[key] = max(mapping.get(key, 0), count)


def mapped_rust_lines(segments):
    # The LLVM summary is calculated from function mappings. LCOV DA rows
    # describe unique mapped source lines, as do the JSON file segments.
    lines = set()
    previous = 0
    wrapped = False
    for line, segments_on_line in groupby(segments, key=lambda segment: segment[0]):
        if wrapped:
            lines.update(range(previous + 1, line))
        row = list(segments_on_line)
        starts_region = any(segment[3] and segment[4] for segment in row)
        skips_region = not row[0][3] and row[0][4]
        if starts_region or (wrapped and not skips_region):
            lines.add(line)
        previous = line
        wrapped = row[-1][3]
    return lines


def rust_coverage(tools, profiles, objects, files, peer):
    profdata = tools / "llvm-profdata"
    cov = tools / "llvm-cov"
    binaries = {object_identity(path)["build_id"]: path for path in objects}
    raw = sorted(profiles.glob("*.profraw"))
    if not raw or len(binaries) != len(objects):
        raise ValueError("missing Rust profiles or duplicate object build IDs")
    peer_id = object_identity(peer)["build_id"] if peer else None
    observed = set()
    selected = []
    for path in raw:
        ids = run(profdata, "show", "--binary-ids", path).partition("Binary IDs:")[2].split()
        if ids == [peer_id]:
            continue
        if len(ids) != 1 or ids[0] not in binaries:
            raise ValueError(f"unexpected Rust profile binary ID in {path}: {ids}")
        observed.add(ids[0])
        selected.append(path)
    if observed != binaries.keys():
        raise ValueError(f"missing Rust profiles for object IDs {binaries.keys() - observed}")

    with tempfile.TemporaryDirectory(dir=profiles) as work:
        merged = Path(work) / "rust.profdata"
        run(profdata, "merge", "-o", merged, *selected)
        args = (
            cov,
            "export",
            "--check-binary-ids",
            f"-instr-profile={merged}",
            objects[0],
            *(f"-object={path}" for path in objects[1:]),
            ROOT / "src",
        )
        lcov = run(*args, "-format=lcov", "-skip-branches")
        lcov_files = {}
        lines = None
        for line in lcov.splitlines():
            if line.startswith("SF:"):
                path = owned(line[3:], ".rs")
                # Keep compiler aliases separate until their per-record maps agree.
                lines = lcov_files.setdefault((path, line[3:]), {}) if path else None
            if line.startswith("DA:") and lines is not None:
                number, count = line[3:].split(",")
                hit(lines, int(number), int(count))
        for entry in json.loads(run(*args, "-skip-functions"))["data"][0]["files"]:
            path = owned(entry["filename"], ".rs")
            if path:
                record = file_map(files, path)
                lines = lcov_files.pop((path, entry["filename"]), {})
                mapped = mapped_rust_lines(entry["segments"])
                if lines.keys() != mapped or (entry["summary"]["lines"]["count"] and not lines):
                    raise ValueError(
                        f"LCOV line map for {entry['filename']}: "
                        f"{len(lines)} DA entries for {len(mapped)} mapped lines"
                    )
                for line, count in lines.items():
                    hit(record["lines"], str(line), count)
                branches = record["branches"]
                for start, col, end, last, yes, no, *_ in entry["branches"]:
                    span = f"{start}:{col}-{end}:{last}"
                    hit(branches, f"{span}:true", yes)
                    hit(branches, f"{span}:false", no)
        missing = sorted({path for (path, _), lines in lcov_files.items() if lines})
        if missing:
            raise ValueError(f"owned LCOV files missing from LLVM JSON: {missing}")
    if not any(record["branches"] for record in files.values()):
        raise ValueError("LLVM export contains no owned Rust branches")
    return {
        "llvm_raw_count": len(selected),
        "llvm_profdata": run(profdata, "--version").strip(),
        "llvm_cov": run(cov, "--version").strip(),
    }


def c_coverage(note, object_path, files):
    profile = note.with_suffix(".gcda")
    if not profile.is_file():
        raise ValueError(f"missing C profile: {profile}")
    if b"\0" + bytes(profile.resolve()) + b"\0" not in object_path.read_bytes():
        raise ValueError(f"C profile path in {object_path} does not match {profile}")
    # gcov checks the original stamp and function checksums when it reads this pair.
    export = json.loads(run("gcov", "-b", "-c", "-j", "-t", profile))

    checksums = {}
    pattern = r"lineno_checksum=(0x[0-9a-f]+), cfg_checksum=(0x[0-9a-f]+), `([^']+)'"
    for line in run("gcov-dump", "-l", note).splitlines():
        match = re.search(pattern, line)
        if match:
            source, cfg, function = match.groups()
            checksums[function] = f"{source}:{cfg}"
    # gcov can attribute inlined branches to a line without a function name.
    # Require the entire notes mapping to agree before combining those branches.
    graph = hashlib.sha256(json.dumps(checksums, sort_keys=True).encode()).hexdigest()
    version = export["gcc_version"]
    for entry in export["files"]:
        path = owned(entry["file"], ".c")
        if not path:
            continue
        record = file_map(files, path)
        for line in entry["lines"]:
            number = line["line_number"]
            hit(record["lines"], str(number), line["count"])
            for index, branch in enumerate(line["branches"]):
                function = line.get("function_name")
                mapping = checksums[function] if function else graph
                key = f"{number}:{function or 'inline'}:{version}:{mapping}:{index}"
                hit(record["branches"], key, branch["count"])
    if not any(files.get("src/request.c", {}).get("branches", {}).values()):
        raise ValueError("gcov export contains no executed module C branches")
    return {
        "gcov": run("gcov", "--version").splitlines()[0],
        "gcno_sha256": digest(note),
        "gcda_sha256": digest(profile),
        "gcov_profile_count": 1,
    }


def counts(files):
    return {
        path: {
            kind: {
                "hit": sum(n > 0 for n in values.values()),
                "total": len(values),
                "uncovered": sorted(key for key, n in values.items() if not n),
            }
            for kind, values in record.items()
        }
        for path, record in files.items()
    }


def write(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n")


def build_input_hashes():
    tracked = run("git", "-C", ROOT, "ls-files", "-z", "--", *TRACKED_FIXTURES)
    fixtures = {name for name in tracked.split("\0") if name}
    paths = sorted(set(BUILD_INPUTS) | fixtures)
    hashes = {}
    for name in paths:
        path = ROOT / name
        if not path.is_file() or path.resolve() != path:
            raise ValueError(f"expected a regular coverage build input: {name}")
        hashes[name] = digest(path)
    return hashes


def source_identity():
    return {
        "commit": run("git", "-C", ROOT, "rev-parse", "HEAD").strip(),
        "source_sha256": {
            file.relative_to(ROOT).as_posix(): digest(file)
            for file in sorted((ROOT / "src").rglob("*"))
            if file.suffix in {".rs", ".c"} and file.is_file()
        },
        "build_inputs_sha256": build_input_hashes(),
    }


def collect(args):
    source = json.loads(args.baseline.read_text())
    objects = args.objects
    if args.cargo:
        objects = [
            Path(item["executable"])
            for item in map(json.loads, args.cargo.read_text().splitlines())
            if item.get("profile", {}).get("test") and item.get("executable")
        ]
    if not objects or bool(args.note) != bool(args.server):
        raise ValueError("expected unit test objects or a module object with gcov notes and server")

    files = {}
    tools = rust_coverage(args.tools, args.profiles, objects, files, args.peer)
    if args.note:
        tools.update(c_coverage(args.note, objects[0], files))
        tools["gcc"] = run("gcc", "--version").splitlines()[0]
    report = {
        **source,
        "suite": args.suite,
        "profile": args.profile,
        "rustc": run("rustc", f"+{args.nightly}", "-vV").strip(),
        "tools": tools,
        "objects": [object_identity(path) for path in objects],
        "server": object_identity(args.server) if args.server else None,
        "files": files,
        "counts": counts(files),
    }
    current = source_identity()
    if source.get("build_inputs_sha256") != current["build_inputs_sha256"]:
        raise ValueError("coverage build inputs changed after the prebuild snapshot")
    if source != current:
        raise ValueError("coverage source changed after the prebuild snapshot")
    write(args.output, report)


def require_measurements(report):
    files = report["files"]
    owned_rust = [
        record
        for path, record in files.items()
        if path in report["source_sha256"] and path.startswith("src/") and path.endswith(".rs")
    ]
    label = f"{report['suite']} {report['profile']}"
    for kind in ("lines", "branches"):
        if not any(record.get(kind) for record in owned_rust):
            raise ValueError(f"{label}: missing measured Rust {kind}")
        if report["suite"] == "real-server" and not files.get("src/request.c", {}).get(kind):
            raise ValueError(f"{label}: missing measured C {kind}")


def union(args):
    files = {}
    reports = [json.loads(path.read_text()) for path in sorted(args.reports.glob("*/*.json"))]
    expected = (
        {
            ("real-server", f"{server}/default/{mode}")
            for server in ("mainline", "stable", "oldest", "angie")
            for mode in ("release", "test-directive")
        }
        | {
            ("real-server", f"mainline/{codecs}/{mode}")
            for codecs in ("brotli", "zstd", "minimal")
            for mode in ("release", "test-directive")
        }
        | {("unit", f"{codecs}/debug") for codecs in ("default", "brotli", "zstd", "minimal")}
    )
    identities = Counter((report["suite"], report["profile"]) for report in reports)
    duplicates = sorted(key for key, count in identities.items() if count > 1)
    if duplicates:
        raise ValueError(f"duplicate coverage profiles: {duplicates}")
    profiles = set(identities)
    if profiles != expected:
        raise ValueError(
            f"coverage reports disagree with CI profiles: {sorted(profiles ^ expected)}"
        )
    commit = reports[0]["commit"]
    source = reports[0]["source_sha256"]
    if any((report["commit"], report["source_sha256"]) != (commit, source) for report in reports):
        raise ValueError("coverage reports were built from different source revisions")
    build_inputs = reports[0].get("build_inputs_sha256", {})
    if not isinstance(build_inputs, dict) or not set(BUILD_INPUTS).issubset(build_inputs):
        raise ValueError("coverage reports lack build input hashes")
    if any(report.get("build_inputs_sha256") != build_inputs for report in reports):
        raise ValueError("coverage reports were built from different build inputs")
    for report in reports:
        require_measurements(report)
        for path, record in report["files"].items():
            for kind, values in record.items():
                target = file_map(files, path)[kind]
                for key, value in values.items():
                    hit(target, key, value)
    write(
        args.reports / "union.json",
        {
            "commit": commit,
            "source_sha256": source,
            "build_inputs_sha256": build_inputs,
            "profiles": sorted(profiles),
            "files": files,
            "counts": counts(files),
        },
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    snapshot = commands.add_parser("snapshot")
    snapshot.add_argument("output", type=Path)
    collection = commands.add_parser("collect")
    collection.add_argument("--baseline", type=Path, required=True)
    collection.add_argument("--tools", type=Path, required=True)
    collection.add_argument("--nightly", required=True)
    collection.add_argument("--profiles", type=Path, required=True)
    collection.add_argument("--suite", required=True)
    collection.add_argument("--profile", required=True)
    collection.add_argument("--output", type=Path, required=True)
    collection.add_argument("--peer", type=Path)
    collection.add_argument("--note", type=Path)
    collection.add_argument("--server", type=Path)
    collection.add_argument("--cargo", type=Path)
    collection.add_argument("objects", type=Path, nargs="*")
    merge = commands.add_parser("union")
    merge.add_argument("reports", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "snapshot":
            write(args.output, source_identity())
        elif args.command == "collect":
            collect(args)
        else:
            union(args)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"coverage: {error}\n")


if __name__ == "__main__":
    main()
