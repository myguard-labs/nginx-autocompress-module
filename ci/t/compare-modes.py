"""The same traffic against several configurations of one nginx, to see whether an
automatic choice of coding and level is worth it against the best fixed setting.

Each FILE has the directives of one server block; its name without ".conf" names it in
the tables. --auto names the file of the automatic mode, which gets the verdict.

A quiet server gets --rate requests a second from one client. A full server gets
requests from --clients connections, each sending the next as soon as it has its
answer. Each has one worker on a core of its own, which the clients do not use. Every
measurement has a new nginx, and each round takes all of them in random order.

The verdict is about two figures, each against the best fixed setting for it:

  quiet   median time to last byte over a link of --link Mbit/s: what was measured over
          loopback, plus the time that the bytes of the response take on that link
  full    requests per second

The automatic mode holds if it is worse in neither by more than 5% relative to the
fixed setting. Both comparisons use the median of the relative differences within
each round. There is no conclusion if the rounds
spread more (their quartiles) than that median is away from the 5% line, or if the
clients did not keep the worker of the full server busy.

Exit status: 0 holds, or nothing to judge; 1 does not hold; 2 no conclusion;
3 an error, such as a wrong response.

With --matrix no FILE is taken: the workloads and policies of compare_matrix.py are
measured, and result.json and summary.md go to --out. Verdicts are those of
compare_verdict.py, against the equal-work baseline of AC-54, and only on a --dedicated
runner. --dimension sizes is the response sizes over HTTP/1.1, http2 the shortlisted
policies with several streams of a connection, and the latency of streamed records, and
stream the shortlisted policies on proxied responses that have no length, and dcz a
policy with a dictionary (RFC 9842) against the same one without, and static the dynamic
policies against sidecars written beforehand.
 The exit status is 0 for any complete run, and 3 for one that failed.
"""

import argparse
import contextlib
import functools
import hashlib
import json
import math
import multiprocessing
import os
import random
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
import zlib
from pathlib import Path

import compare_matrix
import compare_streams
import compare_verdict
from bench import html_page, load, pick_cpus
from harness import MAX_RESPONSE, MODULE_SO, NGINX_BIN, Nginx, gunzip, wait_for
from test_dictionaries import MAGIC, named, unzstd

KIB = 1024
MARGIN = 1.05
# The share of the time that the worker of the full server has to want its CPU. Less, and
# the clients were the limit.
BUSY = 0.9
QUIET, FULL = "quiet", "full"
# In the server block of a run over HTTP/2, which still answers HTTP/1.1.
HTTP2 = "http2 on;\n"

# Size and type of a response, and how often each is asked for.
SIZES = {1 * KIB: 25, 4 * KIB: 30, 16 * KIB: 25, 64 * KIB: 15, 256 * KIB: 5}
TYPES = {"html": 30, "json": 25, "js": 15, "css": 10, "svg": 5, "txt": 5, "png": 10}
# Accept-Encoding of the clients; None sends none.
ACCEPTS = {
    "gzip, deflate, br, zstd": 70,
    "gzip, deflate": 15,
    "gzip": 5,
    "deflate": 3,
    "gzip;q=0.5, br": 3,
    None: 4,
}
REQUESTS = 500

# In every server block, before the file's own directives.
COMMON = """
types {
    text/html html; text/css css; text/plain txt; image/svg+xml svg; image/png png;
    application/javascript js; application/json json;
}
gzip_types text/css text/plain application/javascript application/json image/svg+xml;
keepalive_requests 1000000000;
keepalive_timeout 1h;
"""

WORDS = """account address amount archive article author balance basket branch button
    cache client column comment content cookie country currency customer delivery detail
    device domain editor element entry error event filter folder footer header history
    image index invoice item label language layout level link list location message
    method module network notice number offer option order owner package page parent
    password payment price product profile project query record region report request
    response result role search section server session setting shipping source status
    stock summary table target template text theme title token total type update upload
    user value version view visitor widget window""".split()


def made(kind, size, rng):
    """A body of this type and size, in words that repeat as those of a site do."""
    if kind == "png":
        return rng.randbytes(size)
    if kind == "html":
        return html_page(size + rng.randrange(size))[-size:]
    pick = rng.choice
    number = rng.randrange
    lines = {
        "json": lambda: (
            json.dumps(
                {
                    "id": number(10**7),
                    pick(WORDS): " ".join(rng.choices(WORDS, k=number(2, 9))),
                    pick(WORDS): number(10**5) / 100,
                    pick(WORDS): pick([True, False, None]),
                }
            )
            + ","
        ),
        "js": lambda: (
            f"function {pick(WORDS)}{pick(WORDS).title()}({pick(WORDS)}) {{\n"
            f"  const {pick(WORDS)} = document.querySelector('.{pick(WORDS)}-{number(99)}');\n"
            f"  if (!{pick(WORDS)}) return {number(1000)};\n"
            f"  return {pick(WORDS)}.{pick(WORDS)}.map((x) => x * {number(100)});\n}}"
        ),
        "css": lambda: (
            f".{pick(WORDS)}-{pick(WORDS)} > .{pick(WORDS)} {{\n"
            f"  margin: {number(32)}px {number(32)}px;\n  color: #{number(1 << 24):06x};\n}}"
        ),
        "svg": lambda: (
            f'<path id="{pick(WORDS)}{number(999)}" fill="#{number(1 << 24):06x}" '
            f'd="M{number(512)} {number(512)}C{number(512)} {number(512)} '
            f'{number(512)}.{number(100)} {number(512)} {number(512)} {number(512)}z"/>'
        ),
        "txt": lambda: " ".join(rng.choices(WORDS, k=number(5, 20))).capitalize() + ".",
    }[kind]
    parts, length = [], 0
    while length < size:
        parts.append(lines())
        length += len(parts[-1]) + 1
    return "".join(f"{part}\n" for part in parts)[:size].encode()


def corpus(root):
    """Writes the files and returns what is asked for, in order: path and Accept-Encoding."""
    rng = random.Random(0)
    for kind in TYPES:
        for size in SIZES:
            (root / f"{size}.{kind}").write_bytes(made(kind, size, rng))

    def draw(weights):
        return rng.choices(list(weights), list(weights.values()), k=REQUESTS)

    paths = [f"/{size}.{kind}" for size, kind in zip(draw(SIZES), draw(TYPES), strict=True)]
    return list(zip(paths, draw(ACCEPTS), strict=True))


# The dictionary of --dimension dcz: a sample of its own of what the JSON fixtures are
# made of, so that none of them is in it.
DICTIONARY = made("json", 64 * KIB, random.Random("dictionary"))
# The Available-Dictionary of a client that has it, and how a dcz body with it begins.
AVAILABLE = named(DICTIONARY)
DCZ_HEAD = MAGIC + hashlib.sha256(DICTIONARY).digest()


def offered_codings(accept):
    return [part.partition(";")[0].strip() for part in (accept or "").split(",")]


def undcz(data):
    if data[: len(DCZ_HEAD)] != DCZ_HEAD:
        raise AssertionError("not a dcz body of this dictionary")
    return unzstd(data, DICTIONARY)


class Connection:
    """A keep-alive connection that reads each response to its last byte."""

    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), 30)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.stream = self.sock.makefile("rb", 1 << 18)

    def exactly(self, length):
        if not 0 <= length <= MAX_RESPONSE:
            raise AssertionError(f"a response of {length} bytes")
        data = self.stream.read(length)
        if len(data) != length:
            raise AssertionError(f"truncated response: {len(data)} of {length} bytes")
        return data

    def get(self, path, accept):
        """The coding, the body and the number of bytes of the whole response."""
        header = f"Accept-Encoding: {accept}\r\n" if accept else ""
        if "dcz" in offered_codings(accept):
            header += f"Available-Dictionary: {AVAILABLE}\r\n"
        self.sock.sendall(f"GET {path} HTTP/1.1\r\nHost: test\r\n{header}\r\n".encode())
        status = self.stream.readline(KIB)
        # When the first byte of the response was there.
        self.first = time.monotonic()
        if not status.startswith(b"HTTP/1.1 200 "):
            raise AssertionError(f"{path}: {status!r}")
        wire, headers = len(status), {}
        while (line := self.stream.readline(8 * KIB)) != b"\r\n":
            if not line.endswith(b"\r\n"):
                raise AssertionError(f"{path}: no complete response head")
            wire += len(line)
            name, _, value = line.decode("latin-1").partition(":")
            headers[name.lower()] = value.strip()
        wire += 2
        self.chunked = headers.get("transfer-encoding") == "chunked"
        if self.chunked:
            parts, total = [], 0
            while True:
                line = self.stream.readline(KIB)
                length = int(line, 16)
                chunk = self.exactly(length + 2)
                if not chunk.endswith(b"\r\n"):
                    raise AssertionError(f"{path}: a chunk is not followed by CRLF")
                wire += len(line) + len(chunk)
                if not length:
                    break
                parts.append(chunk[:-2])
                total += length
                if total > MAX_RESPONSE:
                    raise AssertionError(f"{path}: the response is too large")
            body = b"".join(parts)
        else:
            body = self.exactly(int(headers["content-length"]))
            wire += len(body)
        return headers.get("content-encoding"), body, wire


class Unlengthed(Connection):
    """A connection that refuses a response with a length, for --dimension stream."""

    def get(self, path, accept):
        found = super().get(path, accept)
        if not self.chunked:
            raise AssertionError(f"{path}: the response has a length")
        return found


def client(port, requests, first, begin, counted, end, interval, connect=None):
    """One client process: requests from `begin` to `end`, one each `interval` seconds or
    as fast as they come. Returns what was sent and answered between `counted` and `end`,
    and the first body of each kind of response."""
    connection = (connect or Connection)(port)
    results, bodies = [], {}
    number, due = first, begin
    time.sleep(max(0.0, begin - time.monotonic()))
    while True:
        if interval:
            time.sleep(max(0.0, due - time.monotonic()))
            due += interval
        start = time.monotonic()
        if start >= end:
            return results, bodies
        path, accept = requests[number % len(requests)]
        number += 1
        coding, body, wire = connection.get(path, accept)
        done = time.monotonic()
        bodies.setdefault((path, accept, coding), body)
        if start >= counted and done <= end:
            fallback = coding is None and accept is not None
            results.append((done - start, wire, connection.first - start, fallback))


def external(*command):
    """A decoder that is a program, which reads the body and writes it unpacked."""
    if not shutil.which(command[0]):
        return None
    return lambda data: subprocess.run(command, input=data, capture_output=True, check=True).stdout


def inflate(data):
    decoder = zlib.decompressobj(15)
    plain = decoder.decompress(data, MAX_RESPONSE)
    if not decoder.eof or decoder.unused_data:
        raise AssertionError("not exactly one complete zlib stream")
    return plain


def decoders():
    """How a body is unpacked, by its Content-Encoding. zstd and Brotli need a module of
    Python or their program."""
    unpack = {None: bytes, "gzip": gunzip, "deflate": inflate, "dcz": undcz}
    try:
        from compression import zstd

        unpack["zstd"] = zstd.decompress
    except ImportError:
        unpack["zstd"] = external("zstd", "-dcq")
    try:
        import brotli

        unpack["br"] = brotli.decompress
    except ImportError:
        unpack["br"] = external("brotli", "-dc")
    return unpack


def check(bodies, root, unpack, checked):
    """Unpacks each kind of response once: that of each file, Accept-Encoding and coding."""
    for (path, accept, coding), body in bodies.items():
        if (path, accept, coding) in checked:
            continue
        if coding and coding not in offered_codings(accept):
            raise AssertionError(f"{path}: {coding} for a client that takes {accept}")
        if not unpack.get(coding):
            raise AssertionError(f"{path}: cannot check {coding}, there is no decoder here")
        if unpack[coding](body) != (root / path[1:]).read_bytes():
            raise AssertionError(f"{path}: wrong body from {coding}")
        checked.add((path, accept, coding))


def start_nginx(root, directives, more="", memory=None):
    directives = directives.replace("@DICTIONARY@", str(root / "dictionary.bin"))
    outer = f"autocompress_memory {memory};" if memory else ""
    nginx = Nginx(COMMON + directives + more, root, outer=outer)
    try:
        # The harness logs at debug level, which would be measured too.
        config = nginx.work / "nginx.conf"
        config.write_text(config.read_text().replace(" debug;", " error;"))
        old = nginx.worker()
        nginx.process.send_signal(signal.SIGHUP)
        wait_for(lambda: nginx.workers() not in ([], [old]) and len(nginx.workers()) == 1, "reload")
    except BaseException:
        nginx.stop()
        raise
    return nginx


def worker_times(pid):
    """The nanoseconds that the worker ran, and waited for a CPU."""
    ran, waited, _ = Path(f"/proc/{pid}/schedstat").read_text().split()
    return int(ran), int(waited)


def percentiles(values, name):
    ordered = sorted(values)
    return {f"{name}{p}": ordered[len(ordered) * p // 100] for p in (50, 95, 99)}


def measure(
    pool,
    root,
    directives,
    requests,
    scenario,
    options,
    number,
    send=client,
    more="",
    clients=None,
    memory=None,
):
    """One measurement of one configuration."""
    nginx = start_nginx(root, directives, more, memory)
    try:
        worker = nginx.worker()
        os.sched_setaffinity(worker, {options.worker_cpu})
        clients = 1 if scenario == QUIET else clients or options.clients
        interval = 1 / options.rate if scenario == QUIET else 0
        begin = time.monotonic() + 0.1
        counted = begin + options.warm
        end = counted + options.seconds
        running = pool.starmap_async(
            send,
            [
                (nginx.port, requests, first, begin, counted, end, interval)
                for first in firsts(options, number, clients)
            ],
            chunksize=1,
        )
        time.sleep(max(0.0, counted - time.monotonic()))
        before = worker_times(worker)
        time.sleep(max(0.0, end - time.monotonic()))
        after = worker_times(worker)
        done = running.get(60)
        peak = peak_rss(worker)
    finally:
        nginx.stop()
    results = [result for part, _ in done for result in part]
    bodies = {kind: body for _, part in done for kind, body in part.items()}
    row = row_of(results, options.seconds, before, after, options.link)
    return {**row, "peak": peak}, bodies


def firsts(options, number, clients):
    """Where each client starts: the same requests for every configuration of a round."""
    return [
        (number * REQUESTS // options.rounds + n * REQUESTS // clients) % REQUESTS
        for n in range(clients)
    ]


def peak_rss(pid):
    return int(Path(f"/proc/{pid}/status").read_text().split("VmHWM:")[1].split()[0])


def row_of(results, seconds, before, after, mbit, others=0):
    """The figures of the responses of `seconds`, between these worker_times(). `others`
    responses used the worker too."""
    if not results:
        raise AssertionError("no response in the time that counts; give more --seconds")
    link = [ttlb + wire * 8 / (mbit * 1e6) for ttlb, wire, _, _ in results]
    ran, waited = (now - old for old, now in zip(before, after, strict=True))
    return {
        "rps": len(results) / seconds,
        "ttlb": [ttlb for ttlb, _, _, _ in results],
        "ttfb": [ttfb for _, _, ttfb, _ in results],
        "fallbacks": sum(fallback for *_, fallback in results) / len(results),
        "link": statistics.median(link),
        "bytes": statistics.fmean(wire for _, wire, _, _ in results),
        "cpu": ran / (len(results) + others) / 1000,
        "busy": (ran + waited) / 1e9 / seconds,
    }


def probe(port, requests, first, begin, end, interval):
    """One request each `interval` seconds from `begin` to `end`, with when it was sent
    and for what, so that a burst in between can be seen in it."""
    connection = Connection(port)
    results, bodies = [], {}
    number, due = first, begin
    while True:
        time.sleep(max(0.0, due - time.monotonic()))
        start = time.monotonic()
        # A late one does not have the next sent sooner: the rate stays the quiet one.
        due = (start if start - due > interval else due) + interval
        if start >= end:
            return results, bodies
        path, accept = requests[number % len(requests)]
        number += 1
        coding, body, wire = connection.get(path, accept)
        done = time.monotonic()
        bodies.setdefault((path, accept, coding), body)
        fallback = coding is None and accept is not None
        results.append(
            (start, (path, accept), done - start, wire, connection.first - start, fallback)
        )


def measure_burst(pool, root, directives, requests, options, number):
    """A burst of --clients on a server that a probe asks at the quiet rate all along:
    what the burst got, and what the probe got after it. The pool needs a process more
    than --clients."""
    nginx = start_nginx(root, directives)
    try:
        worker = nginx.worker()
        os.sched_setaffinity(worker, {options.worker_cpu})
        begin = time.monotonic() + 0.1
        burst = begin + options.warm + options.seconds
        calm = burst + options.seconds
        end = calm + compare_matrix.RECOVERY_SPAN * options.seconds
        starts = firsts(options, number, options.clients)
        probing = pool.apply_async(
            probe, (nginx.port, requests, starts[0], begin, end, 1 / options.rate)
        )
        bursting = pool.starmap_async(
            client,
            [(nginx.port, requests, first, burst, burst, calm, 0) for first in starts],
            chunksize=1,
        )
        times = []
        for moment in (burst, calm, end):
            time.sleep(max(0.0, moment - time.monotonic()))
            times.append(worker_times(worker))
        done = bursting.get(60)
        probed, bodies = probing.get(60)
        peak = peak_rss(worker)
    finally:
        nginx.stop()
    bodies.update({kind: body for _, part in done for kind, body in part.items()})

    def between(low, high):
        return [item for item in probed if low <= item[0] and item[0] + item[2] <= high]

    during, after = between(burst, calm), between(calm, end)
    results = [result for part, _ in done for result in part]
    loaded = row_of(results, options.seconds, times[0], times[1], options.link, len(during))
    recovery = row_of(
        [(took, wire, first, fallback) for _, _, took, wire, first, fallback in after],
        end - calm,
        times[1],
        times[2],
        options.link,
    )
    recovery["recovery_ms"] = compare_verdict.recovery_ms(
        [item[:4] for item in between(begin + options.warm, burst)],
        [item[:4] for item in after],
        calm,
    )
    rows = {compare_verdict.BURST: loaded, compare_verdict.RECOVERY: recovery}
    return {load: {**row, "peak": peak} for load, row in rows.items()}, bodies


def median(rows, key):
    return statistics.median(row[key] for row in rows)


def table(results, scenario):
    print(f"\n{scenario} server, medians of the rounds; TTLB over the responses of all rounds")
    print(
        "configuration     requests/s  TTLB ms: median      99%  over link"
        "  bytes/response  CPU us/response  busy  peak RSS KiB"
    )
    for name, scenarios in results.items():
        rows = scenarios[scenario]
        ttlb = sorted(t for row in rows for t in row["ttlb"])
        print(
            f"{name:<17} {median(rows, 'rps'):10.0f} {statistics.median(ttlb) * 1000:16.3f}"
            f" {ttlb[len(ttlb) * 99 // 100] * 1000:8.3f} {median(rows, 'link') * 1000:10.3f}"
            f" {median(rows, 'bytes'):15.0f} {median(rows, 'cpu'):16.0f}"
            f" {median(rows, 'busy'):5.0%} {median(rows, 'peak'):13.0f}"
        )


def judge(results, auto):
    """Prints the verdict and returns the exit status."""
    fixed = [name for name in results if name != auto]
    print(f"\nverdict on {auto}: worse than the best fixed setting by at most {MARGIN - 1:.0%}?")
    verdicts = []
    for scenario, key, what, higher in (
        (QUIET, "link", "time over the link", False),
        (FULL, "rps", "requests per second", True),
    ):
        sign = -1 if higher else 1
        best = min(fixed, key=lambda name: sign * median(results[name][scenario], key))
        pairs = zip(results[auto][scenario], results[best][scenario], strict=True)
        # Above 1 is worse. Measure throughput loss relative to the fixed setting.
        ratios = [1 + (b[key] - a[key]) / b[key] if higher else a[key] / b[key] for a, b in pairs]
        low, middle, high = statistics.quantiles(ratios, n=4, method="inclusive")
        busy = min(median(results[name][scenario], "busy") for name in (auto, best))
        if scenario == FULL and busy < BUSY:
            verdict = f"no conclusion, the worker was only {busy:.0%} busy: more --clients"
            verdicts.append(2)
        elif high - low > abs(middle - MARGIN):
            verdict = "no conclusion, the rounds differ too much: more --rounds or --seconds"
            verdicts.append(2)
        elif middle <= MARGIN:
            verdict = "holds"
            verdicts.append(0)
        else:
            verdict = "does not hold"
            verdicts.append(1)
        print(
            f"  {scenario:<5} {what}: {abs(middle - 1):.1%} {'worse' if middle > 1 else 'better'}"
            f" than {best}, quartiles of worse by {low - 1:+.1%} to {high - 1:+.1%}: {verdict}"
        )
    return 1 if 1 in verdicts else max(verdicts)


def summarized(row):
    """A measurement with percentiles in place of every time."""
    times = {name: row.pop(name) for name in ("ttlb", "ttfb")}
    for name, values in times.items():
        row.update(percentiles(values, name))
    return row


def size_of(root, directives, requests, connect=Connection, more=""):
    """The mean response size over the whole request sequence, sent once to an idle
    server, and the bodies. Unlike a timed window it has the same requests for every
    policy."""
    nginx = start_nginx(root, directives, more)
    try:
        connection = connect(nginx.port)
        total, bodies = 0, {}
        for path, accept in requests:
            coding, body, wire = connection.get(path, accept)
            total += wire
            bodies.setdefault((path, accept, coding), body)
        connection.sock.close()
    finally:
        nginx.stop()
    return total / len(requests), bodies


def run_matrix(measure_one, size_one, unpack, options, selected, facts):
    """Measures the selected cells and returns the result. A wrong or failed response
    makes the whole run invalid: it has no figures to compare then."""
    policies = {
        name: {"directives": text, "sha256": compare_matrix.sha256(text.encode())}
        for name, text in compare_matrix.POLICIES.items()
        if name in selected["policies"]
    }
    keys = ("rounds", "seconds", "warm", "rate", "clients", "link")
    loads = selected.get("loads", compare_matrix.LOADS)
    result = {
        "schema": compare_verdict.SCHEMA,
        "status": "ok",
        "error": None,
        "inputs": {
            **facts,
            "dictionary_sha256": compare_matrix.sha256(DICTIONARY),
            **{key: getattr(options, key) for key in keys},
            "runner": "dedicated" if options.dedicated else "shared",
            "seed": compare_matrix.SPLITS,
            "tolerances": compare_verdict.TOLERANCES,
            "policies": policies,
            "loads": {unit: compare_matrix.SWEEP.get(unit, {}) for unit in loads},
            "workloads": {},
            "load_start": load(),
        },
        "cells": [],
    }
    order = random.Random(options.order_seed)
    result["inputs"]["order_seed"] = options.order_seed
    try:
        for workload in selected["workloads"]:
            for split in selected["splits"]:
                if split not in compare_matrix.WORKLOADS[workload][2]:
                    continue
                with tempfile.TemporaryDirectory(prefix="autocompress-compare-") as directory:
                    root = Path(directory)
                    root.chmod(0o755)
                    requests, offers, digest = compare_matrix.corpus(root, workload, split, made)
                    (root / "dictionary.bin").write_bytes(DICTIONARY)
                    result["inputs"]["workloads"][f"{workload}/{split}"] = digest
                    if policies.keys() & compare_matrix.STATIC_POLICIES.keys():
                        compare_matrix.sidecars(root)
                    cells = {
                        scenario: {
                            "workload": workload,
                            "split": split,
                            "load": scenario,
                            "offers": offers,
                            "policies": {name: [] for name in policies},
                            "codings": {name: [] for name in policies},
                        }
                        for produced in loads.values()
                        for scenario in produced
                    }
                    runs = [(name, unit) for name in policies for unit in loads]
                    # Of each server configuration: a load of the sweep has one of its own.
                    checked = {run: set() for run in runs}
                    sizes = {}
                    for name in policies:
                        sizes[name], bodies = size_one(root, policies[name]["directives"], requests)
                        check(bodies, root, unpack, set())
                        sent = {coding for _, _, coding in bodies}
                        if missing := compare_matrix.sidecar_codings(name, offers) - sent:
                            raise AssertionError(f"{name}: no sidecar of {sorted(missing)}")
                    for cell in cells.values():
                        cell["size"] = sizes
                    for number in range(options.rounds):
                        for name, unit in order.sample(runs, len(runs)):
                            row, bodies = measure_one(
                                root,
                                policies[name]["directives"],
                                requests,
                                unit,
                                number,
                            )
                            check(bodies, root, unpack, checked[name, unit])
                            rows = row if len(loads[unit]) > 1 else {unit: row}
                            for scenario in loads[unit]:
                                cells[scenario]["policies"][name].append(summarized(rows[scenario]))
                                cells[scenario]["codings"][name] = sorted(
                                    {*cells[scenario]["codings"][name]}
                                    | {coding for _, _, coding in bodies if coding}
                                )
                    for name in policies:
                        for coding in sorted(compare_matrix.needed_codings(name, offers)):
                            if any(coding not in cell["codings"][name] for cell in cells.values()):
                                raise AssertionError(f"{name}: no response was {coding}")
                    result["cells"] += cells.values()
    except Exception as error:
        traceback.print_exc()
        result["status"] = "invalid"
        result["error"] = f"{type(error).__name__}: {error}"
        result["cells"] = []
    result["inputs"]["load_end"] = load()
    wanted = {
        (workload, split, scenario)
        for workload in selected["workloads"]
        for split in selected["splits"]
        if split in compare_matrix.WORKLOADS[workload][2]
        for produced in loads.values()
        for scenario in produced
    }
    found = {(cell["workload"], cell["split"], cell["load"]) for cell in result["cells"]}
    if result["status"] == "ok" and (missing := wanted - found or not wanted):
        result["status"] = "invalid"
        result["error"] = f"missing cells: {sorted(missing) if wanted else 'none were selected'}"
        result["cells"] = []
    return compare_verdict.judge(result)


def records_of(options):
    """The record latency of the automatic mode, over HTTP/1.1 and HTTP/2."""
    records = compare_streams.Records()
    cleanup = []
    try:
        origin = compare_streams.upstream(records, cleanup.append)
        location = (
            f"location /records/ {{ proxy_pass http://127.0.0.1:{origin.port};"
            " proxy_buffering off; }"
        )
        with tempfile.TemporaryDirectory(prefix="autocompress-compare-") as directory:
            root = Path(directory)
            root.chmod(0o755)
            name = compare_matrix.RECORDS_POLICY
            nginx = start_nginx(root, compare_matrix.POLICIES[name], HTTP2 + location)
            try:
                os.sched_setaffinity(nginx.worker(), {options.worker_cpu})
                return compare_streams.measure_records(nginx.port, records, name, options.rounds)
            finally:
                nginx.stop()
    finally:
        for stop in cleanup:
            stop()


def add_records(result, measured):
    """Adds the record latency, and makes the run invalid without it."""
    if result["status"] != "ok":
        return result
    try:
        result["records"] = measured()
    except Exception as error:
        traceback.print_exc()
        result.update(status="invalid", error=f"{type(error).__name__}: {error}")
        result.update(cells=[], verdicts=[], recommendations=[])
    return result


def write_result(result, out):
    out.mkdir(parents=True, exist_ok=True)
    (out / "result.json").write_text(json.dumps(result, indent=1) + "\n")
    text = compare_verdict.markdown(result)
    (out / "summary.md").write_text(text)
    print(text)
    return 0 if result["status"] == "ok" else 3


@contextlib.contextmanager
def closing():
    """A list of functions, which are all called at the end."""
    cleanup = []
    try:
        yield cleanup
    finally:
        for stop in cleanup:
            stop()


def matrix(options, parser):
    selected = {
        "workloads": list(compare_matrix.WORKLOADS),
        "policies": list(compare_matrix.POLICIES),
        "splits": list(compare_matrix.SPLITS),
    }
    selected.update(compare_matrix.DIMENSIONS[options.dimension])
    if options.matrix == "smoke":
        selected.update(compare_matrix.SMOKE)
        selected.update(compare_matrix.DIMENSION_SMOKE.get(options.dimension, {}))
    for key, given, known in (
        ("workloads", options.workload, compare_matrix.WORKLOADS),
        ("policies", options.policy, compare_matrix.POLICIES),
    ):
        if given:
            if unknown := set(given) - set(known):
                parser.error(f"no such {key}: {', '.join(sorted(unknown))}")
            selected[key] = given
    pin(options)
    facts = compare_matrix.inputs(NGINX_BIN, MODULE_SO, options.worker_cpu, options.cpus)
    facts["dimension"] = options.dimension
    send, connect, more = client, Connection, ""
    if options.dimension == "http2":
        send, connect, more = compare_streams.client, compare_streams.Connection, HTTP2
        facts.update(protocol="h2", streams=compare_streams.STREAMS)
    # A process for each connection of the largest run, and one for the probe of a burst.
    processes = max(
        options.clients + 1, *(point["clients"] for point in compare_matrix.SWEEP.values())
    )
    with multiprocessing.get_context("fork").Pool(processes) as pool, closing() as cleanup:
        if options.dimension == "stream":
            # Started after the clients forked: it has threads.
            origin = compare_streams.files_upstream(cleanup.append)
            connect, more = Unlengthed, compare_streams.proxied(origin.port)
            send = functools.partial(client, connect=Unlengthed)
            facts.update(length="unknown", upstream_chunk=compare_streams.CHUNK)

        def measure_one(root, directives, requests, unit, number):
            if unit == compare_verdict.BURST:
                return measure_burst(pool, root, directives, requests, options, number)
            point = compare_matrix.SWEEP.get(unit, {})
            return measure(
                pool, root, directives, requests, unit, options, number, send, more, **point
            )

        def size_one(root, directives, requests):
            return size_of(root, directives, requests, connect, more)

        result = run_matrix(measure_one, size_one, decoders(), options, selected, facts)
    if options.dimension == "http2":
        result = add_records(result, lambda: records_of(options))
    return write_result(result, options.out)


def pin(options):
    """Gives the worker a core of its own, which the clients do not use."""
    options.worker_cpu, _ = pick_cpus()
    siblings = Path(
        f"/sys/devices/system/cpu/cpu{options.worker_cpu}/topology/thread_siblings_list"
    ).read_text()
    # Such as "0,16" or "0-1".
    ends = [[int(cpu) for cpu in part.split("-")] for part in siblings.split(",")]
    own = {cpu for part in ends for cpu in range(part[0], part[-1] + 1)}
    options.cpus = len(os.sched_getaffinity(0))
    os.sched_setaffinity(0, os.sched_getaffinity(0) - own)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # Not 2, which is "no conclusion".
        self.print_usage(sys.stderr)
        self.exit(3, f"{self.prog}: error: {message}\n")


def finite(text):
    """The number in an option. NaN is neither more nor less than any limit."""
    number = float(text)
    if not math.isfinite(number):
        raise ValueError
    return number


def main():
    parser = Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", type=Path, metavar="FILE", help="a fixed setting")
    parser.add_argument("--auto", type=Path, metavar="FILE", help="the automatic mode")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--seconds", type=finite, default=0.8, help="each measurement counts")
    parser.add_argument("--warm", type=finite, default=1.0, help="seconds before that")
    parser.add_argument("--rate", type=finite, default=100, help="requests/s, quiet server")
    parser.add_argument("--clients", type=int, default=6, help="connections, full server")
    parser.add_argument("--link", type=finite, default=50, help="Mbit/s of each client")
    parser.add_argument("--matrix", choices=("smoke", "full"), help="the extended matrix")
    parser.add_argument(
        "--dimension",
        choices=list(compare_matrix.DIMENSIONS),
        default="sizes",
        help="what the matrix varies, --matrix",
    )
    parser.add_argument("--out", type=Path, help="directory for result.json and summary.md")
    parser.add_argument("--dedicated", action="store_true", help="no other load on this host")
    parser.add_argument("--order-seed", type=int, default=0, help="round order, --matrix")
    parser.add_argument("--workload", action="append", help="only this one, --matrix")
    parser.add_argument("--policy", action="append", help="only this one, --matrix")
    options = parser.parse_args()
    if options.matrix:
        if options.files or options.auto or not options.out:
            parser.error("--matrix takes --out, and no FILE or --auto")
        if options.dedicated and options.matrix == "smoke":
            parser.error("--dedicated is for --matrix full: a smoke run gives no verdict")
        if options.rounds < 2 or options.clients < 1:
            parser.error("--rounds must be 2 or more, --clients 1 or more")
        if min(options.seconds, options.rate, options.link) <= 0 or options.warm < 0:
            parser.error("--seconds, --rate and --link must be more than 0, --warm not less")
        return matrix(options, parser)
    files = options.files + ([options.auto] if options.auto else [])
    names = [file.stem for file in files]
    if not files or len(set(names)) != len(names):
        parser.error("give one or more files, each with a name of its own")
    if options.auto and not options.files:
        parser.error("--auto needs fixed settings to compare with")
    if options.rounds < 2 or options.clients < 1:
        parser.error("--rounds must be 2 or more, --clients 1 or more")
    if min(options.seconds, options.rate, options.link) <= 0 or options.warm < 0:
        parser.error("--seconds, --rate and --link must be more than 0, --warm not less")
    directives = {file.stem: file.read_text() for file in files}

    pin(options)
    print(
        f"{options.rounds} rounds of {options.seconds} s after {options.warm} s, worker on"
        f" CPU {options.worker_cpu}, link {options.link} Mbit/s, load {load()}"
    )

    unpack = decoders()
    rng = random.Random()
    runs = [(name, scenario) for name in directives for scenario in (QUIET, FULL)]
    results = {name: {QUIET: [], FULL: []} for name in directives}
    checked = {name: set() for name in directives}
    with tempfile.TemporaryDirectory(prefix="autocompress-compare-") as directory:
        root = Path(directory)
        root.chmod(0o755)
        requests = corpus(root)
        with multiprocessing.get_context("fork").Pool(options.clients) as pool:
            for number in range(options.rounds):
                for name, scenario in rng.sample(runs, len(runs)):
                    row, bodies = measure(
                        pool, root, directives[name], requests, scenario, options, number
                    )
                    check(bodies, root, unpack, checked[name])
                    results[name][scenario].append(row)

    for scenario in (QUIET, FULL):
        table(results, scenario)
    print(f"\nload at the end: {load()}")
    for name, kinds in checked.items():
        codings = sorted({coding or "none" for _, _, coding in kinds})
        print(f"checked {len(kinds)} kinds of response of {name}: {', '.join(codings)}")
    return judge(results, options.auto.stem) if options.auto else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        # Not 1, which is the verdict "does not hold".
        traceback.print_exc()
        sys.exit(3)
