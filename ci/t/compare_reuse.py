"""The same traffic with and without reuse of compressed pages, for the verdict of reuse_verdict.py.

The four servers are those of variant_reuse.py. docs/README.md has the design and the criteria.
Each measurement has a new nginx with one worker on a core of its own, and each round takes the
servers in random order. The pages come from an nginx on another core.

result.json goes to --out, and the verdict is printed. --cell measures only some cells, so that a
run can be split; --merge reads the results of such parts and judges them together.

Exit status: 0 for a complete run, whatever the verdict; 3 for an error.
"""

import argparse
import contextlib
import importlib
import json
import multiprocessing
import os
import random
import signal
import stat
import statistics
import sys
import tempfile
import time
import traceback
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import compare_matrix
from harness import MODULE_SO, NGINX_BIN, Nginx, fetch
from reuse_verdict import (
    ARMS,
    BASELINE,
    CEILING,
    CHURN,
    COLD,
    FULL,
    PRIVATE,
    QUIET,
    REUSE,
    SCHEMA,
    WARM,
    judge,
    median,
)
from variant_reuse import Limits, accept_set, config, encodings

modes = importlib.import_module("compare-modes")

PAGES = 64
# Together more than the source zone of the servers with variants holds, not more than the others'.
MANY_PAGES = 400
REQUESTS = 2000
USERS = ("one", "two")
LIMITS = Limits(valid="1h")

# The clients of compare-modes.py that can have a variant, which are the browsers. The rest,
# with weights or without gzip, is encoded for each request in every server.
BROWSERS = {
    accept: share
    for accept, share in modes.ACCEPTS.items()
    if accept in ("gzip, deflate, br, zstd", "gzip, deflate", "gzip")
}
# How a request shows who it is from. The origin's answer is private for all of them.
PUBLIC, CREDENTIALS, ANONYMOUS = "public", "Authorization", "X-User"
# What X-Variant and X-Variant-Source say of a body that did not come from the cache.
NOT_STORED = ("", "-", "MISS", "EXPIRED", "BYPASS")


@dataclass(frozen=True)
class Cell:
    workload: str
    load: str
    pages: int = PAGES
    accepts: tuple = tuple(BROWSERS)
    # Shares of the requests that each kind of client sends.
    users: tuple = ((PUBLIC, 1),)
    # A purge of a page after so many requests of a connection.
    purge_after: int = 0


ALL = tuple(modes.ACCEPTS)
CELLS = {
    "warm-quiet": Cell(WARM, QUIET),
    "warm-full": Cell(WARM, FULL),
    "cold-quiet": Cell(COLD, QUIET),
    "private-credentials": Cell(PRIVATE, FULL, users=((CREDENTIALS, 1),)),
    "private-anonymous": Cell(PRIVATE, FULL, users=((ANONYMOUS, 1),)),
    "churn-100": Cell(CHURN, FULL, purge_after=100),
    "churn-20": Cell(CHURN, FULL, purge_after=20),
    "churn-5": Cell(CHURN, FULL, purge_after=5),
    # No criterion is about these two.
    "mixed": Cell(
        "mixed", FULL, accepts=ALL, users=((PUBLIC, 8), (CREDENTIALS, 1), (ANONYMOUS, 1))
    ),
    "wide": Cell("wide", FULL, pages=MANY_PAGES),
}


class Quiet(Nginx):
    """An nginx that does not log each step, which would be measured too."""

    def _config(self, *parts):
        return super()._config(*parts).replace(" debug;", " error;")


class Server(Quiet):
    """One with Cache Turbo too, which ci/run.sh builds."""

    def _config(self, *parts):
        return f"load_module {os.environ['CACHE_TURBO_SO']};\n" + super()._config(*parts)


class Client(modes.Connection):
    def close(self):
        self.stream.close()
        self.sock.close()

    def ask(self, path, accept, user=PUBLIC, name="", method="GET"):
        """The headers, the body and the number of bytes of the whole response."""
        head = [f"{method} {path} HTTP/1.1", "Host: test"]
        if accept is not None:
            head.append(f"Accept-Encoding: {accept}")
        if user != PUBLIC:
            head.append(f"{user}: {name}")
        self.sock.sendall("\r\n".join([*head, "", ""]).encode())
        status = self.stream.readline(1024)
        if not status.startswith(b"HTTP/1.1 200 "):
            raise AssertionError(f"{path}: {status!r}")
        wire, headers = len(status) + 2, {}
        while (line := self.stream.readline(8192)) != b"\r\n":
            if not line.endswith(b"\r\n"):
                raise AssertionError(f"{path}: no complete response head")
            wire += len(line)
            field, _, value = line.decode("latin-1").partition(":")
            headers[field.lower()] = value.strip()
        if headers.get("transfer-encoding") != "chunked":
            body = self.exactly(int(headers["content-length"]))
            return headers, body, wire + len(body)
        parts = []
        while True:
            line = self.stream.readline(1024)
            chunk = self.exactly(int(line, 16) + 2)
            if not chunk.endswith(b"\r\n"):
                raise AssertionError(f"{path}: a chunk is not followed by CRLF")
            wire += len(line) + len(chunk)
            if len(chunk) == 2:
                return headers, b"".join(parts), wire
            parts.append(chunk[:-2])


@dataclass(frozen=True)
class Request:
    page: str
    accept: str | None
    user: str = PUBLIC
    name: str = ""

    @property
    def path(self):
        return f"/{'page' if self.user == PUBLIC else 'private'}/{self.page}"

    @property
    def file(self):
        """The body that the client has to get, below the origin's root."""
        return f"now{self.path}" if self.user == PUBLIC else f"{self.name}{self.path}"


def drawn(cell, count, rng):
    """The requests of a cell, in the order in which each connection sends them."""
    pages = [f"{number}.json" for number in range(cell.pages)]
    users = [user for user, share in cell.users for _ in range(share)]
    weights = [modes.ACCEPTS[accept] for accept in cell.accepts]
    found = []
    for _ in range(count):
        user = rng.choice(users)
        accept = rng.choices(cell.accepts, weights)[0]
        name = "" if user == PUBLIC else rng.choice(USERS)
        found.append(Request(rng.choice(pages), accept, user, name))
    return found


def write_pages(root, count):
    """What the origin serves: two versions of each public page, and a page of each user."""
    rng = random.Random("reuse")
    sizes = rng.choices(list(modes.SIZES), modes.SIZES.values(), k=count)
    for place in ("v1/page", "v2/page", *(f"{name}/private" for name in USERS)):
        (root / place).mkdir(parents=True)
        for number, size in enumerate(sizes):
            (root / place / f"{number}.json").write_bytes(modes.made("json", size, rng))
    point_to(root, "v1")
    return sizes


def point_to(root, version):
    """Makes this version of the public pages the current one, at one instant."""
    (root / "next").symlink_to(version)
    os.replace(root / "next", root / "now")


def start_origin(root, cpu):
    names = "|".join(USERS)
    outer = f"""
        map $http_authorization$http_x_user $user {{ default nobody; "~^(?<name>{names})$" $name; }}
    """
    http = f"""
        location /page/ {{ root {root}/now; add_header Cache-Control "public, max-age=3600"; }}
        location /private/ {{ root {root}/$user; add_header Cache-Control private; }}
    """
    origin = Quiet(modes.COMMON + http, root, module=False, outer=outer)
    os.sched_setaffinity(origin.worker(), {cpu})
    return origin


def kind_of(request, headers, body):
    """What Checker has to know of a response. The last part says whether it is a private page
    from a cache."""
    states = [headers.get(name, "") for name in ("x-variant", "x-variant-source")]
    stored = any(state not in NOT_STORED for state in states)
    coding = headers.get("content-encoding")
    return request, coding, zlib.crc32(body), request.user != PUBLIC and stored


def run_client(port, cell, requests, first, begin, counted, end, interval):
    """One connection. Returns for each response between `counted` and `end` its time, size, user
    and whether it was reused, then how often each body came at any time, and those bodies."""
    with contextlib.closing(Client(port)) as client:
        results, seen, bodies = [], Counter(), {}
        number, due = first, begin
        time.sleep(max(0.0, begin - time.monotonic()))
        while True:
            if interval:
                time.sleep(max(0.0, due - time.monotonic()))
                due += interval
            start = time.monotonic()
            if start >= end:
                return results, seen, bodies
            sent = number - first
            # A cold page is asked for twice: the first fills the source, the second the variant.
            request = requests[
                (first + sent // 2 if cell.workload == COLD else number) % len(requests)
            ]
            path = f"{request.path}?{first}-{sent // 2}" if cell.workload == COLD else request.path
            number += 1
            headers, body, wire = client.ask(path, request.accept, request.user, request.name)
            done = time.monotonic()
            kind = kind_of(request, headers, body)
            seen[kind] += 1
            bodies.setdefault(kind, body)
            if start >= counted and done <= end:
                reused = headers.get("x-variant") in ("REVALIDATED", "FRESH")
                results.append((done - start, wire, request.user == PUBLIC, reused))
            if cell.purge_after and (sent + 1) % cell.purge_after == 0:
                other = requests[(number * 7) % len(requests)]
                client.ask(other.path, None, method="PURGE")


def client_pool(count):
    """The processes of the connections. They have the handler of harness.py, with which the end
    of the pool would print a traceback for each, so they get the default one."""
    fork = multiprocessing.get_context("fork")
    return fork.Pool(count, signal.signal, (signal.SIGTERM, signal.SIG_DFL))


class Checker:
    """Decodes each kind of body once, and says which are not the page that was asked for. A
    private page from a cache is wrong too, even if it is the one of this user."""

    def __init__(self, root):
        self.root = root
        self.unpack = modes.decoders()
        self.known = {}

    def right(self, kind, body):
        request, coding, _, private_from_cache = kind
        if private_from_cache:
            return False
        if coding and coding not in modes.offered_codings(request.accept):
            return False
        if not self.unpack.get(coding):
            raise AssertionError(f"cannot check {coding}, there is no decoder here")
        found = (kind, os.readlink(self.root / "now"))
        if found not in self.known:
            try:
                plain = self.unpack[coding](body)
            except Exception:
                # Whatever the decoder says, the client cannot read it.
                plain = None
            self.known[found] = plain == (self.root / request.file).read_bytes()
        return self.known[found]

    def wrong(self, seen, bodies):
        return sum(count for kind, count in seen.items() if not self.right(kind, bodies[kind]))


def fetch_all(port, requests, times):
    """Every kind of these requests, some times in a row, as the clients would count them."""
    seen, bodies = Counter(), {}
    with contextlib.closing(Client(port)) as client:
        for request in dict.fromkeys(requests):
            for _ in range(times):
                headers, body, _ = client.ask(
                    request.path, request.accept, request.user, request.name
                )
                kind = kind_of(request, headers, body)
                seen[kind] += 1
                bodies.setdefault(kind, body)
    return seen, bodies


def stale(nginx, root, requests, checker):
    """The wrong responses after each page got a new version at the origin and was purged."""
    public = [request for request in requests if request.user == PUBLIC]
    point_to(root, "v2")
    try:
        for path in {request.path for request in public}:
            status = fetch(nginx.port, path, method="PURGE").status
            if status != 200:
                # The old page is then right, and not a fault of this server.
                raise AssertionError(f"PURGE {path}: {status}")
        return checker.wrong(*fetch_all(nginx.port, public, 3))
    finally:
        point_to(root, "v1")


def row_of(results, encoded, seconds, before, after):
    """The figures of a measurement as reuse_verdict.py reads them, but for the bytes kept, the
    memory and the wrong responses."""
    if len(results) < 2:
        raise AssertionError("no response in the time that counts; give more --seconds")
    ran, waited = (now - old for old, now in zip(before, after, strict=True))
    times = modes.percentiles([time for time, *_ in results], "p")
    public = [reused for *_, is_public, reused in results if is_public]
    return {
        "cpu_us": ran / len(results) / 1000,
        "p95_ms": times["p95"] * 1000,
        "p99_ms": times["p99"] * 1000,
        "bytes": statistics.fmean(wire for _, wire, *_ in results),
        "encodes": encoded / len(public) if public else 0.0,
        "reused": sum(public) / len(public) if public else 0.0,
        "busy": (ran + waited) / 1e9 / seconds,
        "responses": len(results),
    }


def allocated(path):
    """The bytes on disk of a file, which nginx may remove at any time."""
    try:
        found = path.stat()
    except FileNotFoundError:
        return 0
    return found.st_blocks * 512 if stat.S_ISREG(found.st_mode) else 0


def kept_bytes(arm, work, seen, bodies):
    if arm == REUSE:
        return sum(allocated(path) for path in (work / "variants").rglob("*"))
    if arm == CEILING:
        # Its zone does not say how much is in use. The bodies are the least that it can be, one
        # for each page and set of codings: clients with the same set share it.
        sizes = {}
        for kind in seen:
            request, coding, *_ = kind
            if request.user == PUBLIC and coding and accept_set(request.accept):
                key = request.page, accept_set(request.accept)
                sizes[key] = min(sizes.get(key, len(bodies[kind])), len(bodies[kind]))
        return sum(sizes.values())
    return 0


def measure(pool, root, origin, arm, cell, requests, options, number, checker):
    """One measurement of one server."""
    with tempfile.TemporaryDirectory(prefix="reuse-") as directory, closing() as cleanup:
        work = Path(directory)
        work.chmod(0o755)
        outer, http = config(arm, origin.port, work, LIMITS)
        nginx = Server(modes.COMMON + http, root, cleanup.append, outer=outer)
        worker = nginx.worker()
        os.sched_setaffinity(worker, {options.worker_cpu})
        first_seen, first_bodies = Counter(), {}
        if cell.workload != COLD:
            # The source, the variant and one hit.
            public = [request for request in requests if request.user == PUBLIC]
            first_seen, first_bodies = fetch_all(nginx.port, public, 3)
        clients = 1 if cell.load == QUIET else options.clients
        interval = 1 / options.rate if cell.load == QUIET else 0
        begin = time.monotonic() + 0.1
        counted = begin + options.warm
        end = counted + options.seconds
        starts = [
            (number * len(requests) // options.rounds + n * len(requests) // clients)
            % len(requests)
            for n in range(clients)
        ]
        running = pool.starmap_async(
            run_client,
            [
                (nginx.port, cell, requests, first, begin, counted, end, interval)
                for first in starts
            ],
            chunksize=1,
        )
        log = work / "encodings.log"
        time.sleep(max(0.0, counted - time.monotonic()))
        before, start = modes.worker_times(worker), log.stat().st_size
        time.sleep(max(0.0, end - time.monotonic()))
        after, stop = modes.worker_times(worker), log.stat().st_size
        done = running.get(60)
        row = row_of(
            [result for part, *_ in done for result in part],
            # All of public pages: this module does not compress a private response.
            len(encodings(work, start, stop)),
            options.seconds,
            before,
            after,
        )
        row["rss_mib"] = modes.peak_rss(worker) / 1024
        seen, bodies = first_seen, first_bodies
        for _, part, found in done:
            seen.update(part)
            bodies.update(found)
        row["kept_bytes"] = kept_bytes(arm, work, seen, bodies)
        row["wrong"] = checker.wrong(seen, bodies)
        # The pages of the ceiling do not end with their source, by design.
        if cell.workload == CHURN and arm != CEILING:
            row["wrong"] += stale(nginx, root, requests, checker)
        return row


def run(options, names):
    options.worker_cpu, options.origin_cpu = own_cores(options)
    result = {
        "schema": SCHEMA,
        "dedicated": options.dedicated,
        "options": {
            key: getattr(options, key)
            for key in ("rounds", "seconds", "warm", "rate", "clients", "seed")
        },
        "inputs": {
            **compare_matrix.inputs(NGINX_BIN, MODULE_SO, options.worker_cpu, options.cpus),
            "cache_turbo_sha256": compare_matrix.sha256(
                Path(os.environ["CACHE_TURBO_SO"]).read_bytes()
            ),
        },
        "cells": [],
    }
    order = random.Random(options.seed)
    with tempfile.TemporaryDirectory(prefix="reuse-pages-") as directory, closing() as cleanup:
        root = Path(directory)
        root.chmod(0o755)
        sizes = write_pages(root, MANY_PAGES)
        result["identity_bytes"] = sum(sizes[:PAGES])
        # The clients fork before anything else is started.
        pool = client_pool(options.clients)
        cleanup.append(pool.terminate)
        origin = start_origin(root, options.origin_cpu)
        cleanup.append(origin.stop)
        checker = Checker(root)
        for name in names:
            cell = CELLS[name]
            requests = drawn(cell, REQUESTS, random.Random(name))
            rows = {arm: [] for arm in ARMS}
            for number in range(options.rounds):
                for arm in order.sample(ARMS, len(ARMS)):
                    rows[arm].append(
                        measure(pool, root, origin, arm, cell, requests, options, number, checker)
                    )
            result["cells"].append(
                {"name": name, "workload": cell.workload, "load": cell.load, "arms": rows}
            )
            print(f"{name}: done, load {os.getloadavg()[0]:.1f}", flush=True)
    return result


@contextlib.contextmanager
def closing():
    """A list of functions, all called at the end, the last one first."""
    cleanup = []
    try:
        yield cleanup
    finally:
        for stop in reversed(cleanup):
            stop()


def own_cores(options):
    """A core for the measured worker, which nothing else here uses, and a CPU for the origin."""
    modes.pin(options)
    others = sorted(os.sched_getaffinity(0))
    if len(others) < 2:
        raise AssertionError("needs a core for the worker, one for the origin and the clients")
    os.sched_setaffinity(0, others[1:])
    return options.worker_cpu, others[0]


# The inputs in which the parts of a run must not differ.
SAME = ("commit", "server", "module_sha256", "cache_turbo_sha256", "cpu_model", "cpu_quota")


def merged(results):
    """The cells of several runs as one result. They must have measured the same thing."""
    first = results[0]
    if any(result["schema"] != SCHEMA for result in results):
        raise ValueError(f"a result is not of schema {SCHEMA}")
    for other in results[1:]:
        for key in ("dedicated", "options", "identity_bytes"):
            if other[key] != first[key]:
                raise ValueError(f"the results differ in {key}")
        for key in SAME:
            if other["inputs"][key] != first["inputs"][key]:
                raise ValueError(f"the results differ in {key}")
    cells = [cell for result in results for cell in result["cells"]]
    names = [cell["name"] for cell in cells]
    if len(set(names)) != len(names):
        raise ValueError("a cell is in more than one result")
    for cell in cells:
        # The verdict needs a cell by its name, and holds it to the criteria of its workload.
        known = CELLS.get(cell["name"])
        if not known or (cell["workload"], cell["load"]) != (known.workload, known.load):
            raise ValueError(f"{cell['name']} is not a cell of this comparison")
    return {**first, "cells": cells}


COLUMNS = ("cpu_us", "p95_ms", "p99_ms", "bytes", "encodes", "reused", "busy", "rss_mib", "wrong")


def report(result):
    """The medians of each cell, and the verdict."""
    lines = []
    for cell in result["cells"]:
        lines += ["", f"{cell['name']} ({cell['workload']}, {cell['load']})"]
        lines.append(" ".join([f"{'server':10}", *(f"{name:>9}" for name in COLUMNS)]))
        for arm, rows in cell["arms"].items():
            figures = [f"{median(rows, name):9.3f}" for name in COLUMNS[:-1]]
            count = sum(row["wrong"] for row in rows)
            lines.append(" ".join([f"{arm:10}", *figures, f"{count:9}"]))
    found = judge(result)
    lines += ["", f"verdict: {found['verdict']}", *(f"  {why}" for why in found["reasons"])]
    for arm, rows in found["checks"].items():
        lines += ["", f"{arm} against {BASELINE}"]
        for row in rows:
            figure = "none" if row["figure"] is None else f"{row['figure']:.3f}"
            lines.append(f"  {'holds' if row['holds'] else 'FAILS'} {row['name']}: {figure}")
    return "\n".join(lines[1:])


def positive(text):
    number = modes.finite(text)
    if number <= 0:
        raise ValueError
    return number


def arguments(words=None):
    parser = modes.Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="directory for result.json")
    parser.add_argument("--cell", action="append", choices=list(CELLS), help="only this one")
    parser.add_argument("--merge", type=Path, nargs="+", metavar="RESULT", help="measure nothing")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--seconds", type=positive, default=2, help="each measurement counts")
    parser.add_argument("--warm", type=positive, default=0.5, help="seconds before that")
    parser.add_argument("--rate", type=positive, default=200, help="requests/s, quiet server")
    parser.add_argument("--clients", type=int, default=6, help="connections, full server")
    parser.add_argument("--seed", type=int, default=0, help="order of the servers in each round")
    parser.add_argument("--dedicated", action="store_true", help="no other load on this host")
    options = parser.parse_args(words)
    if options.rounds < 2 or options.clients < 1:
        parser.error("--rounds must be 2 or more, --clients 1 or more")
    if options.merge and options.cell:
        parser.error("--merge measures nothing, so it takes no --cell")
    return options


def loaded(text):
    """A result.json. NaN is neither more nor less than any limit, so it must not be there."""

    def refused(name):
        raise ValueError(f"{name} in a result")

    return json.loads(text, parse_constant=refused)


def main():
    options = arguments()
    if options.merge:
        result = merged([loaded(path.read_text()) for path in options.merge])
    else:
        result = run(options, list(dict.fromkeys(options.cell or CELLS)))
    options.out.mkdir(parents=True, exist_ok=True)
    (options.out / "result.json").write_text(json.dumps(result, indent=1) + "\n")
    text = report(result)
    (options.out / "summary.txt").write_text(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # Not 1, which is a verdict of the other comparisons.
        traceback.print_exc()
        sys.exit(3)
