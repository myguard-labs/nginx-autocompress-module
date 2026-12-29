"""Performance gate: this module against stock gzip, both at the default level.

Prints a table; exits with status 1 when a target is missed. Compressed sizes do
not depend on the machine's load: "--rounds 0" checks only those.

Three nginx with the same configuration run: two without the module and one with
it. Their workers share one core, the client has another. What is measured is a
worker's CPU time from the scheduler, so waiting and the client do not count.
Each round takes three short samples per body size: stock, module, stock, with
the two stock ones swapped every round. The module's sample is divided by
the mean of its two neighbours, which cancels drift in clock speed and
load. The verdict is the median of those ratios: other work on the machine
only disturbs some rounds, and a median ignores those. The two stock ones do the
same work, so the same median over their ratio shows the error that is left.
"""

import argparse
import ctypes
import os
import platform
import random
import re
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from harness import MODULE_SO, NGINX_BIN, Nginx, gunzip, wait_for

KIB = 1024
# Body size: requests per sample (some 10 ms of worker time), and the most CPU
# time and bytes the module may use, relative to stock.
SIZES = {
    # Up to this size it runs at zlib-ng's level 1, which takes less time but more
    # bytes, 737 where stock makes 556. The response is still one packet.
    1 * KIB: (300, 1.10, 1.35),
    4 * KIB: (200, 1.00, 1.00),
    16 * KIB: (80, 0.75, 1.00),
    64 * KIB: (20, 0.75, 1.00),
    256 * KIB: (6, 0.75, 1.00),
}
MAX_NOISE = 0.05
PROFILE_SECONDS = 20


def html_page(size):
    """A page of cards in made-up words; gzip leaves a bit over a third of a large one."""
    rng = random.Random(0)
    syllables = [a + b for a in "bcdfghklmnprstvw" for b in ("a", "e", "i", "o", "u", "en", "or")]
    words = ["".join(rng.choices(syllables, k=rng.randint(1, 4))) for _ in range(3000)]
    weights = [1 / (rank + 5) for rank in range(len(words))]

    def text(count):
        return " ".join(rng.choices(words, weights, k=count))

    page = "<!DOCTYPE html>\n<html>\n<head><title>Test</title></head>\n<body>\n"
    while len(page) < size:
        page += (
            f'<div class="card" id="item-{rng.randrange(10**6)}">\n'
            f'  <h2><a href="/{text(2).replace(" ", "/")}.html">{text(3).title()}</a></h2>\n'
            f"  <p>{text(rng.randint(15, 50)).capitalize()}.</p>\n</div>\n"
        )
    return page[:size].encode()


class Client:
    """A keep-alive connection that checks every response."""

    def __init__(self, nginx, pages):
        self.worker = nginx.worker()
        self.sock = socket.create_connection(("127.0.0.1", nginx.port), 30)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.stream = self.sock.makefile("rb", 1 << 18)
        self.pages = pages
        self.bodies = {}  # size: the different compressed bodies seen

    def get(self, size):
        self.sock.sendall(
            f"GET /{size}.html HTTP/1.1\r\nHost: test\r\nAccept-Encoding: gzip\r\n\r\n".encode()
        )
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            line = self.stream.readline(KIB)
            if not line or len(head) > 8 * KIB:
                raise AssertionError(f"no complete response head: {head!r}")
            head += line
        if (
            not head.startswith(b"HTTP/1.1 200 ")
            or b"\r\nContent-Encoding: gzip\r\n" not in head
            or b"\r\nTransfer-Encoding: chunked\r\n" not in head
        ):
            raise AssertionError(f"not a compressed response: {head!r}")
        body = b""
        while length := int(self.stream.readline(KIB), 16):
            if length < 0:
                raise AssertionError(f"negative chunk size, {length}")
            if len(body) + length > 2 * size + KIB:
                raise AssertionError("the response is too large")
            chunk = self.stream.read(length + 2)
            if len(chunk) != length + 2:
                raise AssertionError(f"truncated chunk: {len(chunk)} of {length + 2} bytes")
            if not chunk.endswith(b"\r\n"):
                raise AssertionError(f"a chunk is not followed by CRLF: {chunk[-2:]!r}")
            body += chunk[:-2]
        if (line := self.stream.readline(KIB)) != b"\r\n":
            raise AssertionError(f"no empty line after the last chunk: {line!r}")
        # Decompressing each different body once checks them all.
        seen = self.bodies.setdefault(size, set())
        if body not in seen:
            if gunzip(body) != self.pages[size]:
                raise AssertionError(f"wrong body from /{size}.html")
            seen.add(body)


def start_nginx(root, module, settings=""):
    nginx = Nginx(
        f"gzip on; {settings} keepalive_requests 1000000000; keepalive_timeout 1h;",
        root,
        module=module,
    )
    # The harness logs at debug level, which would be measured too.
    config = nginx.work / "nginx.conf"
    config.write_text(config.read_text().replace(" debug;", " error;"))
    old = nginx.worker()
    nginx.process.send_signal(signal.SIGHUP)
    wait_for(lambda: nginx.worker() != old, "the worker without debug log")
    return nginx


def cpu_time(pid):
    """The process's CPU time in nanoseconds, read once it has gone to sleep."""
    stat = Path(f"/proc/{pid}/stat")
    wait_for(lambda: stat.read_text().rpartition(")")[2].split()[0] == "S", "an idle worker")
    return int(Path(f"/proc/{pid}/schedstat").read_text().split()[0])


def sample(client, size):
    """CPU time per response in microseconds."""
    count = SIZES[size][0]
    # The first requests pay for the caches the previous sample left behind.
    for _ in range(2):
        client.get(size)
    start = cpu_time(client.worker)
    for _ in range(count):
        client.get(size)
    return (cpu_time(client.worker) - start) / count / 1000


def pick_cpus():
    """The two most idle physical cores, of the fastest kind in the machine."""

    def read(cpu, name, default):
        path = Path(f"/sys/devices/system/cpu/cpu{cpu}/{name}")
        return path.read_text().strip() if path.exists() else default

    def idle():
        lines = re.findall(r"^cpu(\d+) (.*)", Path("/proc/stat").read_text(), re.MULTILINE)
        return {int(cpu): int(fields.split()[3]) for cpu, fields in lines}

    cpus = os.sched_getaffinity(0)
    speed = {cpu: int(read(cpu, "cpufreq/cpuinfo_max_freq", "1")) for cpu in cpus}
    before = idle()
    time.sleep(1)
    after = idle()
    cores = {}
    for cpu in sorted(cpus):
        if speed[cpu] > 0.9 * max(speed.values()):
            siblings = read(cpu, "topology/thread_siblings_list", str(cpu))
            cores.setdefault(siblings, []).append(cpu)
    # A core is as idle as its busiest thread.
    ranked = sorted(cores.values(), key=lambda core: min(after[c] - before[c] for c in core))
    if len(ranked) < 2:
        sys.exit("error: needs two physical cores")
    return ranked[-1][0], ranked[-2][0]


def print_conditions(nginx, cpus):
    def output(*command):
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        return (done.stdout + done.stderr).strip()

    zlib_path = re.search(r"\S+/libz\.so\S*", Path(f"/proc/{nginx.worker()}/maps").read_text())
    zlib = "linked statically"
    if zlib_path:
        version = ctypes.CDLL(zlib_path[0]).zlibVersion
        version.restype = ctypes.c_char_p
        zlib = f"{version().decode()} ({zlib_path[0]})"
    root = Path(__file__).resolve().parents[2]
    crate = re.search(r'name = "libz-ng-sys"\nversion = "(.*)"', (root / "Cargo.lock").read_text())
    model = re.search(r"model name\s*: (.*)", Path("/proc/cpuinfo").read_text())
    pinned = "not pinned, no CPU times"
    if cpus:
        governor = Path(f"/sys/devices/system/cpu/cpu{cpus[0]}/cpufreq/scaling_governor")
        name = governor.read_text().strip() if governor.exists() else "unknown"
        pinned = f"worker {cpus[0]}, client {cpus[1]}, governor {name}"
    print(f"""\
source:   {output("git", "-C", root, "describe", "--always", "--dirty")}
module:   {MODULE_SO}, libz-ng-sys {crate[1] if crate else "unknown"}
nginx:    {output(NGINX_BIN, "-v")}
zlib:     {zlib}
system:   Linux {platform.release()}, {model[1] if model else platform.machine()}
cpus:     {pinned}
load:     {load()}""")


def load():
    return " ".join(f"{average:.1f}" for average in os.getloadavg())


def judge(size, bytes_stock, bytes_module, ratio=None, noise=None):
    """The targets this body size misses."""
    _, limit, bytes_limit = SIZES[size]
    if bytes_module > bytes_limit * bytes_stock:
        yield f"size {bytes_module} bytes, stock {bytes_stock}, target {bytes_limit:.2f}x"
    if ratio is not None and ratio > limit:
        yield f"CPU time {ratio:.3f}x stock, target {limit:.2f}x"
    if noise is not None and not 1 - MAX_NOISE <= noise <= 1 + MAX_NOISE:
        yield f"noise: stock against stock {noise:.3f}, target 1 +/- {MAX_NOISE}; CPU times unusable"


def spread(values):
    """The median with the quartiles."""
    low, middle, high = statistics.quantiles(values, n=4, method="inclusive")
    return middle, f"{middle:.3f} ({low:.3f}-{high:.3f})"


def measure(clients, rounds):
    """Prints the table and returns the missed targets."""
    samples = {size: [] for size in SIZES}
    for size in SIZES:
        for client in clients.values():
            client.get(size)
    for number in range(rounds):
        first, last = ("stock1", "stock2") if number % 2 else ("stock2", "stock1")
        for size in SIZES:
            times = {at: sample(clients[at], size) for at in (first, "module", last)}
            samples[size].append((times["stock1"], times["module"], times["stock2"]))

    print("\n              bytes            CPU us/response   module/stock          stock/stock")
    print("   body   stock  module      stock   module   median (quartiles)    median (quartiles)")
    missed = []
    for size, rows in samples.items():
        stock = min(map(len, clients["stock1"].bodies[size] | clients["stock2"].bodies[size]))
        module = max(map(len, clients["module"].bodies[size]))
        line = f"{size // KIB:3} KiB {stock:7} {module:7}"
        ratio = noise = None
        if rows:
            ratio, ratio_text = spread([z / ((a + b) / 2) for a, z, b in rows])
            noise, noise_text = spread([b / a for a, _, b in rows])
            stock_time = statistics.median((a + b) / 2 for a, _, b in rows)
            module_time = statistics.median(z for _, z, _ in rows)
            line += f" {stock_time:10.1f} {module_time:8.1f}   {ratio_text}   {noise_text}"
        print(line)
        missed += [f"{size // KIB} KiB: {m}" for m in judge(size, stock, module, ratio, noise)]
    return missed


def cpu_pair(value):
    """The type of --cpus: the worker's and the client's CPU ID."""
    ids = value.split(",")
    if len(ids) != 2 or not all(part.isascii() and part.isdigit() for part in ids):
        raise argparse.ArgumentTypeError(f"must be two CPU IDs, WORKER,CLIENT, not {value!r}")
    return int(ids[0]), int(ids[1])


def main():
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--rounds", type=int, default=200, help="0 checks only the sizes")
    parser.add_argument(
        "--cpus", type=cpu_pair, help="WORKER,CLIENT; default: the two most idle cores"
    )
    parser.add_argument("--html", type=Path, help="cut the bodies from this file")
    parser.add_argument(
        "--level", type=int, help="the module's gzip_comp_level, to see a target missed"
    )
    parser.add_argument(
        "--profile",
        type=int,
        metavar="KIB",
        choices=[size // KIB for size in SIZES],
        help=f"only request this body from the module, {PROFILE_SECONDS} s long, for perf",
    )
    options = parser.parse_args()
    if options.rounds == 1 or options.rounds < 0:
        parser.error("--rounds must be 0, or 2 or more")

    page = options.html.read_bytes() if options.html else html_page(max(SIZES))
    if len(page) < max(SIZES):
        parser.error(f"--html needs a file of at least {max(SIZES)} bytes")
    pages = {size: page[:size] for size in SIZES}
    # Sizes do not depend on the processor, so checking them needs no particular cores.
    cpus = None
    if options.rounds or options.profile:
        cpus = options.cpus or pick_cpus()

    with tempfile.TemporaryDirectory(prefix="autocompress-bench-") as root:
        for size, body in pages.items():
            Path(root, f"{size}.html").write_bytes(body)
        level = f"gzip_comp_level {options.level};" if options.level is not None else ""
        servers = {}
        try:
            servers["stock1"] = start_nginx(root, module=False)
            servers["stock2"] = start_nginx(root, module=False)
            servers["module"] = start_nginx(root, module=True, settings=level)
            if cpus:
                for nginx in servers.values():
                    os.sched_setaffinity(nginx.worker(), {cpus[0]})
                os.sched_setaffinity(0, {cpus[1]})
            print_conditions(servers["module"], cpus)
            clients = {name: Client(nginx, pages) for name, nginx in servers.items()}
            log_sizes = [nginx.log.stat().st_size for nginx in servers.values()]
            if options.profile:
                end = time.monotonic() + PROFILE_SECONDS
                while time.monotonic() < end:
                    sample(clients["module"], options.profile * KIB)
                return 0
            missed = measure(clients, options.rounds)
            if [nginx.log.stat().st_size for nginx in servers.values()] != log_sizes:
                raise AssertionError("nginx wrote to its error log during the measurement")
        finally:
            for nginx in servers.values():
                nginx.stop()
    print(f"\nload at the end: {load()}")
    for target in missed:
        print(f"MISSED: {target}")
    if not missed:
        print("all targets met" if options.rounds else "sizes met; CPU time not measured")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
