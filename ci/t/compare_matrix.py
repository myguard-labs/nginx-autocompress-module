"""The workloads, policies and reproduction inputs of "compare-modes.py --matrix"."""

import hashlib
import os
import platform
import random
import subprocess
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import adaptive_corpus
from compare_verdict import BASELINE, BURST, CONTROL, FULL, QUIET, RECOVERY

KIB = 1024
# Raise it when the bytes of a corpus or the request sequence change.
CORPUS_VERSION = 1
REQUESTS = 500
# The explore corpus and the held-out one, which confirms a recommendation.
SPLITS = {"explore": 0, "holdout": 1}
# Sizes spanning the classes of the module's decision table, and one below any threshold.
SIZES = {16: 2, 512: 3, 1 * KIB: 20, 4 * KIB: 30, 16 * KIB: 25, 64 * KIB: 15, 256 * KIB: 5}

OFFERS = {
    "mixed": {
        "gzip, deflate, br, zstd": 70,
        "gzip, deflate": 15,
        "gzip": 5,
        "deflate": 3,
        "gzip;q=0.5, br": 3,
        None: 4,
    },
    "gzip": {"gzip": 1},
    "br-gzip": {"br, gzip": 1},
    "zstd-gzip": {"zstd, gzip": 1},
    # Clients that have the dictionary, and some that cannot use one.
    "dictionary": {"dcz, zstd, gzip": 70, "zstd, gzip": 20, "gzip": 10},
}

# name: types with their shares, offer, splits.
WORKLOADS = {
    "json": ({"json": 1}, "mixed", ("explore", "holdout")),
    "html": ({"html": 1}, "mixed", ("explore", "holdout")),
    "jscss": ({"js": 3, "css": 2}, "mixed", ("explore", "holdout")),
    "media": ({"svg": 1, "png": 1, "txt": 1}, "mixed", ("explore", "holdout")),
    "json-gzip": ({"json": 1}, "gzip", ("explore",)),
    "json-br-gzip": ({"json": 1}, "br-gzip", ("explore",)),
    "json-zstd-gzip": ({"json": 1}, "zstd-gzip", ("explore",)),
    "json-dcz": ({"json": 1}, "dictionary", ("explore", "holdout")),
}

# The fixed held-out documents of the adaptive selection, see ci/tools/adaptive_corpus.py.
# Only --dimension adaptive takes them, and their bytes do not come from `made`.
ADAPTIVE = {
    "adaptive-json": ({"json": 1}, "mixed", ("holdout",)),
    "adaptive-html": ({"html": 1}, "mixed", ("holdout",)),
    "adaptive-jscss": ({"js": 3, "css": 2}, "mixed", ("holdout",)),
}
WORKLOADS.update(ADAPTIVE)
# Which documents of the class stand for a type.
DOCUMENTS = {
    "json": ("list.json", "detail.json"),
    "html": ("article.html", "listing.html"),
    "js": ("app.js",),
    "css": ("site.css",),
}

_TYPES = "text/css text/plain application/javascript application/json image/svg+xml"
_GZIP = "gzip on; gzip_comp_level {};"


def _auto(codings="", prefer=""):
    words = ["autocompress on;"]
    if codings:
        words.append(f"autocompress_codings {codings};")
    if prefer:
        words.append(f"autocompress_prefer {prefer};")
    return " ".join(words)


def _fixed(name, directive, level):
    """A fixed level of zstd or Brotli, with the same gzip fallback as the baseline."""
    return (
        f"{directive} on; {directive}_comp_level {level}; {directive}_types {_TYPES};"
        f" {_GZIP.format(1)}"
    )


POLICIES = {
    CONTROL: "gzip off;",
    "auto-balanced": _auto(prefer="balanced"),
    "auto-smaller": _auto(prefer="smaller"),
    "auto-faster": _auto(prefer="faster"),
    "auto-gzip": _auto("gzip"),
    "auto-br-gzip": _auto("br gzip"),
    "auto-zstd-gzip": _auto("zstd gzip"),
    "gzip1": _GZIP.format(1),
    "gzip6": _GZIP.format(6),
    **{f"br{n}-gzip1": _fixed("br", "brotli", n) for n in (3, 5, 8)},
    **{f"zstd{n}-gzip1": _fixed("zstd", "zstd", n) for n in (1, 3, 6)},
}

# Stands for the dictionary file of the run.
_DCZ = " zstd_dcz_dict_file @DICTIONARY@; zstd_dcz_assume_secure_transport on;"
# Each is the policy of the name after "dcz-", with the dictionary.
DCZ_POLICIES = {f"dcz-{name}": POLICIES[name] + _DCZ for name in (BASELINE, "auto-balanced")}
POLICIES.update(DCZ_POLICIES)

# Sidecars that are there before the server starts: the codings of the baseline and Brotli.
STATIC_POLICIES = {"static": "zstd_static on; brotli_static on; gzip_static on;"}
POLICIES.update(STATIC_POLICIES)
PRECOMPRESS = Path(__file__).resolve().parents[2] / "tools" / "precompress.py"

# The smallest run that goes through every part. No verdict can come from it.
SMOKE = {"workloads": ["json"], "policies": [BASELINE, "auto-balanced"], "splits": ["explore"]}


# What is left of the policies for the further dimensions.
SHORTLIST = [CONTROL, BASELINE, "auto-balanced", "auto-smaller", "auto-faster", "gzip1"]
# A run of a policy, and the loads it gives figures for.
LOADS = {QUIET: (QUIET,), FULL: (FULL,)}
# The connections and the autocompress_memory of each run of --dimension sweep. All have
# the server full; the clients of the other dimensions are --clients, without a budget.
SWEEP = {
    "full-c2": {"clients": 2, "memory": None},
    "full-c16": {"clients": 16, "memory": None},
    "full-c16-mem1m": {"clients": 16, "memory": "1m"},
}
# A burst lasts --seconds, and what follows it this many times that.
RECOVERY_SPAN = 3
# What a --dimension takes of the workloads and policies; "sizes" takes all of them.
DIMENSIONS = {
    "sizes": {
        "workloads": [
            name
            for name, (_, offer, _) in WORKLOADS.items()
            if offer != "dictionary" and name not in ADAPTIVE
        ],
        "policies": [name for name in POLICIES if name not in DCZ_POLICIES | STATIC_POLICIES],
    },
    "http2": {"workloads": ["json", "html"], "policies": SHORTLIST},
    "stream": {"workloads": ["json", "html"], "policies": SHORTLIST},
    "burst": {
        "workloads": ["json", "html"],
        "policies": SHORTLIST,
        "loads": {BURST: (BURST, RECOVERY)},
    },
    "sweep": {
        "workloads": ["json"],
        "policies": [CONTROL, BASELINE, "auto-balanced", "auto-smaller", "auto-faster"],
        "loads": {unit: (unit,) for unit in SWEEP},
    },
    "static": {
        "workloads": ["json", "html", "jscss"],
        "policies": [CONTROL, BASELINE, "auto-balanced", "auto-smaller", *STATIC_POLICIES],
    },
    "dcz": {
        "workloads": ["json-dcz"],
        "policies": [CONTROL, BASELINE, "auto-balanced", *DCZ_POLICIES],
    },
    # Judged by ci/t/compare_selector.py against a run with another module, not here.
    "adaptive": {
        "workloads": list(ADAPTIVE),
        "splits": ["holdout"],
        "policies": ["auto-balanced", "auto-smaller", "auto-faster"],
        "loads": {
            QUIET: (QUIET,),
            FULL: (FULL,),
            BURST: (BURST, RECOVERY),
            "full-c16-mem1m": ("full-c16-mem1m",),
        },
    },
}
# What a smoke run takes instead, where SMOKE would leave nothing of the dimension.
DIMENSION_SMOKE = {
    "static": {"policies": [BASELINE, *STATIC_POLICIES]},
    "dcz": {"workloads": ["json-dcz"], "policies": [BASELINE, f"dcz-{BASELINE}"]},
    "adaptive": {
        "workloads": ["adaptive-json"],
        "policies": ["auto-balanced"],
        "splits": ["holdout"],
    },
}
RECORDS_POLICY = "auto-balanced"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def sliced(kind, size, rng):
    """A body of this type and size from a fixed held-out document."""
    data = adaptive_corpus.document("holdout", rng.choice(DOCUMENTS[kind]))
    at = rng.randrange(len(data) - size + 1)
    return data[at : at + size]


def corpus(root, workload, split, made):
    """Writes the files of a workload and returns the requests, the offers and the hash."""
    types, offer, _ = WORKLOADS[workload]
    if workload in ADAPTIVE:
        made = sliced
    rng = random.Random(SPLITS[split])
    digest = hashlib.sha256(f"{CORPUS_VERSION} {workload} {split}".encode())
    for kind in types:
        for size in SIZES:
            body = made(kind, size, rng)
            (root / f"{size}.{kind}").write_bytes(body)
            digest.update(sha256(body).encode())

    def draw(weights):
        return rng.choices(list(weights), list(weights.values()), k=REQUESTS)

    paths = [f"/{size}.{kind}" for size, kind in zip(draw(SIZES), draw(types), strict=True)]
    accepts = draw(OFFERS[offer])
    requests = list(zip(paths, accepts, strict=True))
    digest.update(repr(requests).encode())
    return requests, sorted(OFFERS[offer], key=str), digest.hexdigest()


def needed_codings(name, offers):
    """The codings that the policy has to have sent, or it was not what it stands for."""
    if name in DCZ_POLICIES:
        return {"dcz"}
    found = sidecar_codings(name, offers)
    # Next to others, those with Brotli alone are few, so a timed window can be without one.
    return found - {"br"} or found


def sidecar_codings(name, offers):
    """The codings of the sidecars that the whole request sequence has to have got: for
    each client the first that it takes, in the order in which the module looks for them."""
    if name not in STATIC_POLICIES:
        return set()
    found = set()
    for accept in offers:
        names = {part.partition(";")[0].strip() for part in (accept or "").split(",")}
        found.update([coding for coding in ("zstd", "br", "gzip") if coding in names][:1])
    return found


def sidecars(root):
    """Writes the .zst, .br and .gz files next to those of the corpus."""
    subprocess.run([sys.executable, PRECOMPRESS, root], check=True, timeout=600)


def output(*command):
    """The first line a command says, or "unknown"."""
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    lines = (done.stdout or done.stderr).strip().splitlines()
    return lines[0] if done.returncode == 0 and lines else "unknown"


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return "unknown"


def inputs(nginx, module, worker_cpu, cpus):
    """What is needed to run the same again."""
    cpuinfo = read("/proc/cpuinfo").splitlines()
    model = next((line.split(":", 1)[1].strip() for line in cpuinfo if "model name" in line), "")
    governor = read(f"/sys/devices/system/cpu/cpu{worker_cpu}/cpufreq/scaling_governor")
    root = str(Path(__file__).resolve().parents[2])
    git = ("git", "-c", f"safe.directory={root}", "-C", root)
    try:
        status = subprocess.run(
            (*git, "status", "--porcelain", "--untracked-files=no"),
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        ).stdout
        dirty = bool(status.strip())
    except (OSError, subprocess.SubprocessError):
        dirty = None
    head = output(*git, "rev-parse", "HEAD")
    return {
        # What is checked out; GITHUB_SHA only where git cannot say.
        "commit": head if head != "unknown" else os.environ.get("GITHUB_SHA", head),
        # Whether tracked files differed from that commit; None if git cannot say.
        "dirty": dirty,
        "server": output(nginx, "-v"),
        "module_sha256": sha256(Path(module).read_bytes()),
        "rustc": output("rustc", "--version"),
        "zstd": output("zstd", "--version"),
        "gzip": output("gzip", "--version"),
        "brotli": output("brotli", "--version"),
        "zlib": zlib.ZLIB_RUNTIME_VERSION,
        "python": platform.python_version(),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "cpu_model": model or "unknown",
        # Those of the run, before the worker's core was taken from the clients.
        "cpus": cpus,
        "cpu_quota": read("/sys/fs/cgroup/cpu.max"),
        "governor": governor,
        "worker_cpu": worker_cpu,
        "corpus_version": CORPUS_VERSION,
        "protocol": "http/1.1",
        "shaping": "none; time over the link is modeled",
    }
