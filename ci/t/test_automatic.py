"""Set and forget: a server with the one line "autocompress on;" gives the right answer for
every type, size, client and protocol, at every step of the load. The same line in the middle
of a full configuration for gzip and for the old Brotli and zstd modules gives the same.

What "right" is, does not depend on what the module chooses: only on the client's weights and
on HTTP. So the tests do not know which coding wins, but for the ones that say so.
"""

import itertools
import math
import re
import signal
import subprocess
import threading
import time
import unittest
from pathlib import Path

from bench import html_page
from codings import unpack
from harness import (
    BAD_LOG,
    Nginx,
    Response,
    Upstream,
    connect,
    fetch,
    read_all,
    wait_for,
    web_root,
)
from test_autocompress import PACKED, PAGE, Case

ONE_LINE = "autocompress on;"
# As in many a nginx.conf. None of it takes a page out, and what it tunes does not count.
FULL = """
    gzip on;
    gzip_vary on;
    gzip_comp_level 9;
    gzip_buffers 4 8k;
    gzip_window 4k;
    gzip_no_buffer on;
    gzip_min_length 200;
    gzip_proxied any;
    gzip_http_version 1.1;
    gzip_disable msie6;
    gzip_types text/plain text/css application/json application/javascript image/svg+xml;

    brotli on;
    brotli_comp_level 11;
    brotli_window 1k;
    brotli_buffers 16 8k;
    brotli_min_length 1000;
    brotli_types text/plain text/css application/json application/javascript image/svg+xml;

    zstd on;
    zstd_comp_level 19;
    zstd_window_log 10;
    zstd_long on;
    zstd_buffers 4 128k;
    zstd_target_cblock_size 1340;
    zstd_max_cctx_memory 1k;
    zstd_min_length 1024;
    zstd_max_length 10m;
    zstd_types text/plain text/css application/json application/javascript image/svg+xml;
    zstd_bypass $arg_nozstd;
"""
# The suffix of a file, its type, and whether it is worth to compress it.
TYPES = {
    "html": ("text/html", True),
    "css": ("text/css", True),
    "js": ("application/javascript", True),
    "json": ("application/json", True),
    "rss": ("application/rss+xml", True),
    "svg": ("image/svg+xml", True),
    "wasm": ("application/wasm", True),
    "txt": ("text/plain", True),
    "png": ("image/png", False),
    "imgxml": ("image/vnd.example+xml", False),
    "mp4": ("video/mp4", False),
    "zip": ("application/zip", False),
    "woff2": ("font/woff2", False),
}
# One for each size class of src/choose.rs, the smallest that counts, and one that is too
# short.
SIZES = (100, 256, 1500, 6000, 30_000, 100_000, 300_000)
TOO_SHORT = 100
BODIES = {size: html_page(size) for size in SIZES}
FILES = {f"{size}.{suffix}": BODIES[size] for size in SIZES for suffix in TYPES}

# What a client sends, and the codings that are right for it; none is the plain body.
PLAIN = ()
CLIENTS = {
    # Browsers over HTTPS and over HTTP, and older ones.
    "gzip, deflate, br, zstd": ("gzip", "br", "zstd"),
    "gzip, deflate, br": ("gzip", "br"),
    "gzip, deflate": ("gzip",),
    "gzip": ("gzip",),
    "deflate": ("deflate",),
    "br": ("br",),
    "zstd": ("zstd",),
    "br;q=0.5, gzip;q=0.9": ("gzip",),
    "zstd;q=0.2, gzip;q=0.1, br;q=0.2": ("zstd", "br"),
    "*": ("gzip", "br", "zstd"),
    "gzip;q=0, *;q=0.3": ("deflate", "br", "zstd"),
    "identity": PLAIN,
    "gzip;q=0.5, identity": PLAIN,
    None: PLAIN,
}


# Longer than what the module looks at to find the end, or its level would depend on how much
# of it comes at once.
HELD = html_page(1 << 20)


class Page:
    """The routes of the upstream."""

    def __init__(self):
        self.go_on = threading.Event()

    def whole(self, request):
        request.reply(BODIES[int(request.argument)], {"ETag": '"v1"'})

    def chunked(self, request):
        """Of unknown length, in pieces, and with all of a small one in the first."""
        body = BODIES[int(request.argument)]
        request.chunks([body[at : at + 8192] for at in range(0, len(body), 8192)])

    def held(self, request):
        """The header first, and the body when the test says so. That takes no longer than all
        that the test waits for before it, together."""
        request.start_chunked()
        request.wfile.flush()
        if self.go_on.wait(300):
            for at in range(0, len(HELD), 65536):
                request.chunk(HELD[at : at + 65536])
        request.chunk(b"")

    def case(self, request):
        status, headers = CASES[request.argument]
        body = PACKED if request.argument == "encoded" else PAGE
        if status in (204, 304):
            request.start(status, headers)
        else:
            request.reply(body, headers, status)


# What must stay as it is, whatever the client takes. HTTP says so, except for the error: that
# it stays plain is a rule of nginx's gzip, which this module keeps.
CASES = {
    "no-transform": (200, {"Cache-Control": "public, no-transform"}),
    "digest": (200, {"Content-Digest": "sha-256=:AA==:"}),
    "encoded": (200, {"Content-Encoding": "gzip"}),
    "part": (206, {"Content-Range": f"bytes 0-{len(PAGE) - 1}/99999"}),
    "nothing": (204, {}),
    "not-modified": (304, {"ETag": '"v1"'}),
    "error": (500, {}),
}


class Answers(unittest.TestCase):
    """The right answer, by the rules of HTTP alone."""

    @classmethod
    def serve(cls, settings, locations=""):
        cls.root = web_root(FILES, cls.addClassCleanup)
        page = Page()
        routes = {name: getattr(page, name) for name in ("whole", "chunked", "case")}
        upstream = Upstream(routes, cls.addClassCleanup)
        types = " ".join(f"{type_} {suffix};" for suffix, (type_, _) in TYPES.items())
        cls.nginx = Nginx(
            f"""
            types {{ {types} }}
            location /up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}
            {locations}
            """,
            cls.root,
            cls.addClassCleanup,
            outer=settings,
        )

    def check(self, response, body, accept, worth=True, validator=True):
        """A complete answer to GET. Returns its coding."""
        self.assertEqual(response.status, 200)
        headers = response.headers
        coding = headers.get("content-encoding")
        codings = CLIENTS[accept] if worth else PLAIN
        self.assertIn(coding, codings or (None,))
        self.assertTrue(unpack(response.body, coding) == body, "another body")
        # Every client of a page that some get compressed must hear that, for the caches.
        head = response.raw.partition(b"\r\n\r\n")[0].lower()
        vary = re.findall(rb"(?m)^vary:[ \t]*([^\r\n]+)", head)
        fields = [field.strip() for line in vary for field in line.split(b",")]
        self.assertEqual(fields.count(b"accept-encoding"), int(worth))
        if validator:
            self.assertRegex(headers["etag"], r'^W/"' if coding else r'^"')
        if coding:
            self.assertNotIn("content-length", headers)
            self.assertNotIn("accept-ranges", headers)
        return coding

    @staticmethod
    def client(accept, via=False, **more):
        headers = {} if accept is None else {"Accept-Encoding": accept}
        return headers | ({"Via": "1.1 proxy"} if via else {}) | more

    def every_client(self, prefix="", types=("html",), sizes=SIZES):
        cases = itertools.product(types, sizes, CLIENTS, (False, True))
        for suffix, size, accept, via in cases:
            path = f"{prefix}/{size}.{suffix}"
            with self.subTest(path=path, accept=accept, via=via):
                response = fetch(self.nginx.port, path, self.client(accept, via))
                worth = TYPES[suffix][1] and size > TOO_SHORT
                self.check(response, BODIES[size], accept, worth)


class SetAndForget(Answers):
    """The released module, and nothing but the one line."""

    SETTINGS = ONE_LINE

    @classmethod
    def setUpClass(cls):
        cls.serve(cls.SETTINGS)

    def test_the_test_can_fail(self):
        """A control: what check() calls right for one client is wrong for another."""
        response = fetch(self.nginx.port, "/6000.html", self.client("gzip"))
        self.assertEqual(self.check(response, BODIES[6000], "gzip"), "gzip")
        for wrong in ({"accept": "deflate"}, {"worth": False}, {"body": PAGE}):
            with self.subTest(wrong), self.assertRaises(AssertionError):
                self.check(response, **{"body": BODIES[6000], "accept": "gzip"} | wrong)
        head, separator, body = response.raw.partition(b"\r\n\r\n")
        head, changed = re.subn(
            rb"(?im)^vary: accept-encoding(?=\r?$)",
            b"vary: Accept-Encoding-Other",
            head,
        )
        self.assertEqual(changed, 1)
        with self.assertRaises(AssertionError):
            self.check(Response(head + separator + body), BODIES[6000], "gzip")

    def test_every_type(self):
        self.every_client(types=TYPES, sizes=(TOO_SHORT, 6000))

    def test_every_size(self):
        self.every_client(sizes=SIZES)

    def test_upstream(self):
        """With the length in the header and without it."""
        for route, size in itertools.product(("whole", "chunked"), SIZES[1:]):
            for accept in CLIENTS:
                path = f"/up/{route}/{size}"
                with self.subTest(path=path, accept=accept):
                    response = fetch(self.nginx.port, path, self.client(accept, True))
                    whole = route == "whole"
                    self.check(response, BODIES[size], accept, validator=whole)

    def test_what_must_stay_as_it_is(self):
        for name, (status, headers) in CASES.items():
            with self.subTest(name):
                accept = "gzip, deflate, br, zstd"
                response = fetch(self.nginx.port, f"/up/case/{name}", self.client(accept))
                self.assertEqual(response.status, status)
                self.assertEqual(
                    response.headers.get("content-encoding"), headers.get("Content-Encoding")
                )
                self.assertNotIn("vary", response.headers)
                if status not in (204, 304):
                    self.assertEqual(response.body, PACKED if name == "encoded" else PAGE)

    def test_http_1_0(self):
        """nginx's own rule: such a client may not know what to do with it."""
        response = fetch(self.nginx.port, "/6000.html", self.client("gzip"), version="1.0")
        self.assertNotIn("content-encoding", response.headers)
        self.assertEqual(response.body, BODIES[6000])
        self.assertEqual(response.headers["vary"], "Accept-Encoding")

    def test_head_range_and_condition(self):
        # Compare GET and HEAD at the same worker load step.
        nginx = Nginx(
            "", self.root, self.addCleanup, outer=f"{self.SETTINGS} autocompress_test step=0;"
        )
        for accept in CLIENTS:
            with self.subTest(accept):
                client = self.client(accept)
                get = fetch(nginx.port, "/6000.html", client)
                head = fetch(nginx.port, "/6000.html", client, method="HEAD")
                self.assertEqual((get.status, head.status), (200, 200))
                self.assertEqual(head.wire, b"")
                for headers in (get.headers, head.headers):
                    headers.pop("transfer-encoding", None)
                    headers.pop("date")
                self.assertEqual(head.headers, get.headers)
                again = {**client, "If-None-Match": get.headers["etag"]}
                again = fetch(nginx.port, "/6000.html", again)
                self.assertEqual((again.status, again.wire), (304, b""))
                part = fetch(nginx.port, "/6000.html", {**client, "Range": "bytes=5-9"})
                if CLIENTS[accept]:
                    self.check(part, BODIES[6000], accept)
                else:
                    self.assertEqual((part.status, part.body), (206, BODIES[6000][5:10]))

    def test_secrets(self):
        """A request that another site may have caused, with a cookie, stays plain."""
        for more, compressed in (
            ({"Cookie": "a=1", "Sec-Fetch-Site": "cross-site"}, False),
            ({"Cookie": "a=1"}, False),
            ({"Cookie": "a=1", "Sec-Fetch-Site": "same-origin"}, True),
            ({"Sec-Fetch-Site": "cross-site"}, True),
        ):
            with self.subTest(more):
                headers = self.client("gzip, br, zstd", **more)
                response = fetch(self.nginx.port, "/6000.html", headers)
                self.assertEqual("content-encoding" in response.headers, compressed)
                self.assertEqual(response.headers["vary"], "Accept-Encoding")


class SetAndForgetInFull(SetAndForget):
    SETTINGS = f"{ONE_LINE} {FULL}"


class Http2(Answers):
    def test_every_client(self):
        """curl reads the header block of HTTP/2."""
        self.serve(f"{ONE_LINE} http2 on;")
        for size, accept in itertools.product((256, 6000, 100_000), CLIENTS):
            with self.subTest(size=size, accept=accept):
                lines = [f"{name}: {value}" for name, value in self.client(accept, True).items()]
                url = f"http://127.0.0.1:{self.nginx.port}/{size}.html"
                raw = subprocess.run(
                    [
                        "curl",
                        "-sS",
                        "--noproxy",
                        "127.0.0.1",
                        "--http2-prior-knowledge",
                        "-m",
                        "60",
                        "-D",
                        "-",
                        url,
                    ]
                    + [part for line in lines for part in ("-H", line)],
                    capture_output=True,
                    check=True,
                ).stdout
                self.assertTrue(raw.startswith(b"HTTP/2 200"), raw[:40])
                self.check(Response(raw), BODIES[size], accept)


class EveryStep(Answers):
    """The module for the tests, in which a directive fixes the step of the load."""

    STEPS = range(6)

    def test_every_client_and_size(self):
        log_format = "log_format facts 'coding=$autocompress_coding step=$autocompress_step';"
        for settings in (ONE_LINE, f"{ONE_LINE} {FULL}"):
            root = web_root(FILES, self.addCleanup)
            self.serve(
                f"{log_format} {settings}",
                "".join(
                    f"location /{step}/ {{ alias {root}/; access_log {root}/{step}.log facts;"
                    f" autocompress_test step={step}; }}"
                    for step in self.STEPS
                ),
            )
            for step in self.STEPS:
                with self.subTest(settings=settings, step=step):
                    self.every_client(f"/{step}")
                    self.assert_logged_step(root / f"{step}.log", step)

    def assert_logged_step(self, log, step):
        """Each compressed response of every_client() was chosen at this step."""
        requests = len(SIZES) * len(CLIENTS) * 2
        wait_for(lambda: log.read_text().count("\n") == requests, "the log lines")
        lines = [dict(re.findall(r"(\w+)=(\S+)", line)) for line in log.read_text().splitlines()]
        self.assertEqual({line["step"] for line in lines if line["coding"] != "-"}, {str(step)})


# As in src/load.rs: the loads between which the step stays, the seconds in which the
# smoothed load falls to 1/e, and the least seconds between a change and a step back.
LOW, HIGH = 0.5, 0.8
FALL = 5.0
WAIT = 5.0
# A full load that ended not longer ago than this is still above HIGH when smoothed.
OVER = 0.7


class Load(Case):
    """The released module under a load that is really there."""

    BROWSER = {"Accept-Encoding": "gzip, deflate, br, zstd"}
    LOCATIONS = ""

    @classmethod
    def files(cls):
        return {"small.html": BODIES[6000], "large.html": html_page(2 << 20)}

    @classmethod
    def setUpClass(cls):
        cls.page = Page()
        upstream = Upstream({"held": cls.page.held}, cls.addClassCleanup)
        up = f"proxy_pass http://127.0.0.1:{upstream.port}/;"
        up += " proxy_read_timeout 310s;"
        # The requests that make the load write no debug lines. On a host with a busy disk
        # such a write can make the worker sleep, and then it never is under a full load. At
        # level info the lines of the module about a change are still there.
        cls.load_log = web_root({}, cls.addClassCleanup) / "load.log"
        quiet = f"location = /large.html {{ error_log {cls.load_log} info; access_log off; }}"
        cls.start(f"location /up/ {{ postpone_output 0; {up} }} {quiet} {cls.LOCATIONS}", ONE_LINE)

    def look(self):
        """The step of a small response now, and the times before and after which the module
        cannot have chosen it. It looks at the load four times a second, and only when there
        is a request."""
        number = next(self.ids)
        before = time.monotonic()
        fetch(self.nginx.port, "/small.html", {**self.BROWSER, "X-Id": number})
        # Before the wait for the log line, which can take long on a busy host.
        after = time.monotonic()
        return before, int(self.logged(number)["step"]), after

    def step(self):
        """That of a small response now."""
        return self.look()[1]

    def logged(self, number):
        """What is in the log line of that request."""
        line = rf"^id={number} (.*)\n"
        wait_for(lambda: re.search(line, self.log.read_text(), re.M), "the log line")
        return dict(re.findall(r"(\w+)=(\S+)", re.search(line, self.log.read_text(), re.M)[1]))

    def held(self):
        """What the log says about a response of which the header goes out now and the body
        when the test says so."""
        self.page.go_on.clear()
        number = next(self.ids)
        sock = connect(self.nginx.port, "/up/held", {**self.BROWSER, "X-Id": number})
        self.addCleanup(sock.close)
        head = b""
        while b"\r\n\r\n" not in head:
            part = sock.recv(4096)
            self.assertTrue(part)
            head += part

        def finish():
            self.page.go_on.set()
            response = Response(head + read_all(sock))
            coding = response.headers["content-encoding"]
            self.assertTrue(unpack(response.body, coding) == HELD)
            facts = self.logged(number)
            self.assertEqual(facts["coding"], coding)
            return {name: facts[name] for name in ("coding", "level", "step")}

        return finish

    def loaded(self):
        """Waits until the smoothed load of the worker is above HIGH for certain, and returns
        a time at which it was.

        This smooths what the kernel says about the worker, as the module does, but from 0 and
        as slowly as a fall. The module follows a rise faster, so its own value is not lower.
        The 0.05 is for its samples, which begin and end at other times than these. From 0 this
        takes more than 9 seconds, so the wait before a step back is over too."""
        stat = Path(f"/proc/{self.nginx.worker()}/schedstat")

        def look():
            # The time first: a pause between the two can only make the time measured from
            # here longer.
            return time.monotonic(), sum(map(int, stat.read_text().split()[:2])) / 1e9

        load, (last, wanted) = 0.0, look()

        def above():
            nonlocal load, last, wanted
            time.sleep(0.25)
            now, total = look()
            share = min((total - wanted) / (now - last), 1.0)
            load += (share - load) * (1 - math.exp((last - now) / FALL))
            last, wanted = now, total
            return load > HIGH + 0.05

        wait_for(above, "a high load", 60)
        return last

    def check_under_load(self):
        """What else must hold while the load is there."""

    def new_worker(self):
        """One that has seen no load yet, and waits the shortest time before a step back."""
        old = self.nginx.worker()
        self.nginx.process.send_signal(signal.SIGHUP)
        wait_for(
            lambda: len(self.nginx.workers()) == 1 and self.nginx.worker() != old,
            "a new worker",
            30,
        )

    def quiet_start_step(self):
        """Measure the first step on a worker that was not held up by the scheduler."""
        waited = []
        for attempt in range(3):
            if attempt:
                self.new_worker()
            stat = Path(f"/proc/{self.nginx.worker()}/schedstat")
            step = self.step()
            waited.append(int(stat.read_text(encoding="ascii").split()[1]))
            # A worker that already spent a whole 250 ms sample interval waiting for
            # a CPU can legitimately start at a higher step.
            if waited[-1] < 250_000_000:
                return step
        raise self.failureException(
            f"the worker waited for a CPU at every starting probe: {waited} ns"
        )

    def watch_the_step_back(self, last, stopped):
        """Looks until the first step back, and then on while the module must wait before the
        next one. `last` is the time before a look that showed step 5, and `stopped` a time at
        which the smoothed load was above HIGH. False: the looks were too far apart to tell
        anything, so it must be measured again.

        The first step back must wait until the smoothed load is below LOW, although the 5
        seconds since the last change are over. A slow host can only make that later."""
        limit = stopped + FALL * math.log(HIGH / LOW)
        back = []

        def first_step_back():
            nonlocal last
            time.sleep(0.25)
            before, step, after = self.look()
            if step == 5:
                last = before
                return False
            back.extend((step, after))
            return True

        wait_for(first_step_back, "the first step back", 180)
        step, after = back
        # The change was between `last` and `after`.
        self.assertGreaterEqual(after, limit, "a step back before the load can have fallen")
        # A change is one step, and the next one WAIT seconds later at the earliest. After a
        # longer gap between the two looks, more than one step can be right.
        if after - last < WAIT:
            self.assertEqual(step, 4, "the first step back skips steps")
        if last < limit:
            return False
        # A second step back must wait WAIT seconds. So each look that is answered within
        # that time of `last` shows no lower step. A higher one would be right after a load.
        inside = False
        while True:
            # Longer than the time between two looks of the module.
            time.sleep(0.3)
            _, again, after = self.look()
            if after - last >= WAIT:
                return inside
            self.assertGreaterEqual(again, step, "a second step back inside the wait")
            inside = True

    def test_a_sudden_full_load_takes_two_steps_at_once(self):
        """A load that comes at once and in full skips a step, also on a fast or a busy host.
        A response just after it gets no further step, although the smoothed load is still
        high: the worker is not busy any more.

        A worker that slept for more than a twentieth of the time was not under a full load,
        and one step is right then. A host that reclaims memory or writes much to its disk can
        make it sleep so long. The module logs what it saw together with a change, so such a
        run is told apart and measured again with a new server."""
        seen = []
        for _ in range(5):
            (*steps, later), changes, gap = self.sudden_load()
            shares = re.findall(r"running (\d+)%, waiting (\d+)%", "".join(changes[:1]))
            load = sum(map(int, shares[0] if shares else ()))
            # Each part is rounded, and two steps need more than 95% together. So more than 96
            # must bring two steps, and two steps cannot come at 94 or less.
            if steps == ["0", "2"] or load > 96:
                self.assertEqual(steps, ["0", "2"], changes)
                self.assertGreater(load, 94, "two steps without a full load")
                # A much later look can also see a step back, which is right then.
                if gap < OVER:
                    self.assertEqual(len(changes), 1, changes)
                    self.assertEqual(later, steps[-1], "a step after the load was over")
                    return
                seen.append((steps, gap))
                continue
            # Less than a full load brings one step at most.
            self.assertIn(steps, (["0", "0"], ["0", "1"]), changes)
            seen.append((steps, changes))
        self.fail(f"the load was never full, or the next look was late each time: {seen}")

    def sudden_load(self):
        """The steps of a response before the load, one at its end and one soon after it, the
        lines that the module logged about changes, and the most seconds that can be between
        the looks of the last two.

        One response keeps the worker busy without a pause, for as long as the client wants:
        nginx reads a file that never ends, and the zeros in it become few bytes to send. No
        other response begins meanwhile. So the next one finds the load of all those seconds
        in one look, and that is a whole CPU: when the worker did not run, it waited for one."""
        root = web_root({"small.html": BODIES[6000]}, self.addCleanup)
        with (root / "endless.html").open("wb") as endless:
            endless.truncate(1 << 40)  # It takes no space on the disk.
        log = root / "step.log"
        locations = self.LOCATIONS.replace("ROOT", f"alias {root}/;")
        # The logs of the endless response go to a disk that others use too. A write there
        # can sleep, and sleep is no load. So that response has no log lines.
        log_off = f"error_log {root}/endless.log crit; access_log off;"
        locations += f" location = /endless.html {{ {log_off} }}"
        nginx = Nginx(
            f"access_log {log} step; {locations}",
            root,
            self.addCleanup,
            outer=f"log_format step '$uri $autocompress_step'; {ONE_LINE}",
        )

        def small_steps():
            return re.findall(r"^/small\.html (\d)$", log.read_text(), re.M)

        fetch(nginx.port, "/small.html", self.BROWSER)
        wait_for(small_steps, "the log line of the first response")
        self.assertEqual(small_steps(), ["0"])
        # Longer than the time between two looks. So the endless response begins with one, and
        # the rest until here does not count as a part of the time after it.
        time.sleep(1)
        busy = connect(nginx.port, "/endless.html", {"Accept-Encoding": "br"})
        self.addCleanup(busy.close)
        head = b""
        while b"\r\n\r\n" not in head:
            part = busy.recv(4096)
            self.assertTrue(part)
            head += part.lower()
        self.assertTrue(head.startswith(b"http/1.1 200 "), head)
        self.assertIn(b"\r\ncontent-encoding: br\r\n", head)
        # The smoothed load passes the limit for two steps after a second and a half. The
        # client reads all the time, or the worker would wait for it.
        end = time.monotonic() + 4
        while time.monotonic() < end:
            self.assertTrue(busy.recv(1 << 18))
        # It is there before the endless response ends, so the worker has no rest between them.
        ended = time.monotonic()
        after = connect(nginx.port, "/small.html", self.BROWSER)
        self.addCleanup(after.close)
        busy.close()
        response = Response(read_all(after))
        self.assertTrue(unpack(response.body, response.headers["content-encoding"]) == BODIES[6000])
        wait_for(lambda: len(small_steps()) == 2, "the log line of the second response")
        # Longer than the time between two looks, so the next response looks again.
        time.sleep(0.35)
        fetch(nginx.port, "/small.html", self.BROWSER)
        ended = time.monotonic() - ended
        wait_for(lambda: len(small_steps()) == 3, "the log line of the third response")
        return small_steps(), [line for line in nginx.module_log() if "load step" in line], ended

    def test_the_steps_follow_the_load_and_come_back(self):
        """A response keeps the choice that it began with, also if the load changes before its
        compressor is made. A control: the same page, begun under the load, gets another."""
        self.addCleanup(self.page.go_on.set)
        bodies, failures = set(), []

        def report_remaining_failures():
            if failures:
                failed = failures.copy()
                failures.clear()
                raise ExceptionGroup("load clients failed", failed)

        self.addCleanup(report_remaining_failures)
        for attempt in range(3):
            if attempt:
                self.new_worker()
            self.assertEqual(self.quiet_start_step(), 0)
            quiet = self.held()()
            self.assertEqual(quiet["step"], "0")
            early = self.held()

            busy = threading.Event()
            busy.set()

            def client(busy):
                try:
                    while busy.is_set():
                        response = fetch(self.nginx.port, "/large.html", self.BROWSER)
                        bodies.add((response.body, response.headers["content-encoding"]))
                except Exception as failure:
                    failures.append(failure)

            def last_step():
                if failures:
                    raise failures.pop(0)
                return self.step() == 5

            clients = []
            try:
                for _ in range(4):
                    thread = threading.Thread(target=client, args=(busy,))
                    thread.start()
                    clients.append(thread)
                wait_for(last_step, "the last step", 60)
                self.check_under_load()
                self.assertEqual(early(), quiet)
                late = self.held()()
                self.assertGreater(int(late["step"]), 0)
                self.assertNotEqual(
                    (late["coding"], late["level"]), (quiet["coding"], quiet["level"])
                )
                stopped = self.loaded()
                before, step, _ = self.look()
                self.assertEqual(step, 5)
                busy.clear()
                self.page.go_on.set()
                # This looks before the clients are joined, so that a slow end of theirs
                # hides nothing.
                measured = self.watch_the_step_back(before, stopped)
            finally:
                busy.clear()
                self.page.go_on.set()
                for thread in clients:
                    thread.join()

            report_remaining_failures()
            if measured:
                break
        else:
            self.fail("the looks at the first step back were always too far apart")

        # Each step back takes 5 seconds or more, so this looks less often.
        def quiet_again():
            time.sleep(0.5)
            return self.step() == 0

        wait_for(quiet_again, "step 0", 180)
        self.assertEqual(self.held()(), quiet)
        # Among them responses that were under way while the step changed.
        plain = (self.root / "large.html").read_bytes()
        self.assertTrue(bodies)
        self.assertTrue(all(unpack(*body) == plain for body in bodies))
        # The harness looks for these only in the log of the server.
        load_log = self.load_log.read_text()
        self.assertEqual(
            [line for line in load_log.splitlines() if any(m in line for m in BAD_LOG)], []
        )
        steps = re.findall(r"autocompress: load step (\d)", self.nginx.log_text() + load_log)
        self.assertGreaterEqual(len(steps), 6, steps)


class LoadWithTestModule(Load):
    """The module for the tests under the same load: only the location with the directive has a
    fixed step, all others follow the load. Without this, that build would look at the load only
    when the host happens to be busy, and coverage of it would differ from run to run."""

    LOCATIONS = "location /fixed/ { ROOT autocompress_test step=0; }"

    def check_under_load(self):
        self.assertEqual(self.facts("/fixed/small.html", self.BROWSER)["step"], "0")


if __name__ == "__main__":
    unittest.main()
