#!/usr/bin/env python3
"""Compare a stable resource at its origin URL and at its CDN URL.

    tools/cdn-check.py https://origin.example/app.js https://cdn.example/app.js

Each endpoint is asked for identity, gzip, br and zstd, with GET, HEAD and a conditional GET
that carries the validator of that endpoint. Decoded bytes are compared with the identity
response of the origin. Only the two given URLs are contacted: redirects are reported and not
followed, and proxy variables of the environment are not used.

Verdicts and exit status: pass and expected-transformation 0, mismatch 1, usage error 2,
inconclusive 3. br and zstd are decoded with the shared libraries of the system; without them
the result for that coding is inconclusive.
"""

import argparse
import ctypes
import ctypes.util
import hashlib
import http.client
import socket
import sys
import threading
import zlib
from functools import cache
from typing import NamedTuple
from urllib.parse import urlsplit

# identity last: a cache that ignores Accept-Encoding then has a coded response stored.
CODINGS = ("gzip", "br", "zstd", "identity")
ENDPOINTS = ("origin", "cdn")
# Ordered by how bad they are.
PASS, TRANSFORMED, INCONCLUSIVE, MISMATCH = range(4)
VERDICTS = ("pass", "expected-transformation", "inconclusive", "mismatch")
EXIT = {PASS: 0, TRANSFORMED: 0, INCONCLUSIVE: 3, MISMATCH: 1}
# These say that a server or the way to it has trouble, not that a cache is wrong.
ENVIRONMENTAL = (408, 429, 502, 503, 504)
ROOM = 1 << 17
# A body of many tiny gzip members costs quadratic time.
MAX_MEMBERS = 1000
LIBRARIES = {"br": "brotlidec", "zstd": "zstd"}


class Limits(NamedTuple):
    timeout: float
    wire: int
    decoded: int


class Reply(NamedTuple):
    status: int
    headers: object
    body: bytes

    def get(self, name):
        """All values of a header as one list, or None."""
        values = self.headers.get_all(name)
        return None if values is None else ", ".join(value.strip() for value in values)

    @property
    def coding(self):
        value = (self.get("Content-Encoding") or "").lower()
        value = {"identity": "", "x-gzip": "gzip"}.get(value, value)
        return value or None

    @property
    def varies(self):
        names = {name.strip().lower() for name in (self.get("Vary") or "").split(",")}
        return bool(names & {"accept-encoding", "*"})


class Failed(Exception):
    """No complete response."""


def fetch(url, method, headers, limits):
    """One request to one URL, bounded in time as a whole and in size. No redirects."""
    parts = urlsplit(url)
    kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    # Always a port: without one http.client takes the end of an IPv6 address for it.
    port = kind.default_port if parts.port is None else parts.port
    connection = kind(parts.hostname, port, timeout=limits.timeout)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    expired = threading.Event()
    timer = None
    try:
        # Connecting has the socket timeout for each address; the deadline is for what follows.
        connection.connect()
        sock = connection.sock

        def stop():
            expired.set()
            # Not SSLSocket.shutdown(), which drops the TLS state under the reader.
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass

        # A socket timeout alone does not end a server that sends a byte now and then.
        timer = threading.Timer(limits.timeout, stop)
        timer.daemon = True
        timer.start()
        sent = {"User-Agent": "cdn-check", "Connection": "close", **headers}
        connection.request(method, target, headers=sent)
        response = connection.getresponse()
        body = bytearray()
        while True:
            part = response.read1(1 << 16)
            if not part:
                break
            body += part
            if len(body) > limits.wire:
                raise Failed(f"body larger than {limits.wire} bytes (--max-bytes)")
        if expired.is_set():
            raise TimeoutError
        if response.length:
            raise Failed("connection closed before the whole body")
        return Reply(response.status, response.headers, bytes(body))
    except (OSError, http.client.HTTPException, ValueError) as error:
        if expired.is_set() or isinstance(error, TimeoutError):
            raise Failed(f"no complete response within {limits.timeout:g} s") from None
        # Not str(error): it can quote what the server sent, which can echo a secret.
        reason = getattr(error, "reason", None) or getattr(error, "strerror", None)
        detail = f" ({reason})" if reason else ""
        raise Failed(f"request failed: {type(error).__name__}{detail}") from None
    finally:
        if timer:
            timer.cancel()
        connection.close()


class Corrupt(Exception):
    pass


class TooLarge(Exception):
    pass


@cache
def library(coding):
    """The decoder library of br or zstd, or None."""
    path = ctypes.util.find_library(LIBRARIES[coding])
    try:
        return ctypes.CDLL(path) if path else None
    except OSError:
        return None


def function(found, name, result, *arguments):
    wanted = getattr(found, name)
    wanted.restype, wanted.argtypes = result, arguments
    return wanted


class ZstdBuffer(ctypes.Structure):
    """ZSTD_inBuffer, and ZSTD_outBuffer, which has the same layout."""

    _fields_ = (("data", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t))


def keep(out, part, limit):
    out += part
    if len(out) > limit:
        raise TooLarge


def gunzip(data, limit):
    out, members, at = bytearray(), 0, 0
    while True:
        members += 1
        if members > MAX_MEMBERS:
            raise TooLarge
        stream = zlib.decompressobj(31)
        while not stream.eof:
            part = data[at : at + ROOM]
            if not part:
                raise Corrupt("gzip: truncated")
            try:
                keep(out, stream.decompress(part, limit - len(out) + 1), limit)
            except zlib.error as error:
                raise Corrupt(f"gzip: {error}") from None
            at += len(part) - len(stream.unconsumed_tail) - len(stream.unused_data)
        if at >= len(data):
            return bytes(out)


def unzstd(data, limit):
    found = library("zstd")
    size_t, pointer = ctypes.c_size_t, ctypes.c_void_p
    context = pointer(function(found, "ZSTD_createDCtx", pointer)())
    try:
        # ZSTD_d_windowLogMax: a client refuses a window of more than 8 MiB, RFC 9659.
        set_parameter = function(
            found, "ZSTD_DCtx_setParameter", size_t, pointer, ctypes.c_int, ctypes.c_int
        )
        set_parameter(context, 100, 23)
        decode = function(found, "ZSTD_decompressStream", size_t, pointer, pointer, pointer)
        is_error = function(found, "ZSTD_isError", ctypes.c_uint, size_t)
        error_name = function(found, "ZSTD_getErrorName", ctypes.c_char_p, size_t)
        source = ctypes.create_string_buffer(data, len(data))
        room = ctypes.create_string_buffer(ROOM)
        input_ = ZstdBuffer(ctypes.addressof(source), len(data), 0)
        out = bytearray()
        while True:
            output = ZstdBuffer(ctypes.addressof(room), ROOM, 0)
            before = input_.pos
            left = decode(context, ctypes.byref(output), ctypes.byref(input_))
            if is_error(left):
                raise Corrupt(f"zstd: {error_name(left).decode()}")
            keep(out, ctypes.string_at(room, output.pos), limit)
            if left == 0 and input_.pos == len(data) and data:
                return bytes(out)
            if input_.pos == before and not output.pos:
                raise Corrupt("zstd: truncated")
    finally:
        function(found, "ZSTD_freeDCtx", size_t, pointer)(context)


def unbrotli(data, limit):
    found = library("br")
    pointer = ctypes.c_void_p
    create = function(found, "BrotliDecoderCreateInstance", pointer, pointer, pointer, pointer)
    state = pointer(create(None, None, None))
    try:
        decode = function(found, "BrotliDecoderDecompressStream", ctypes.c_int, *[pointer] * 6)
        source = ctypes.create_string_buffer(data, len(data))
        room = ctypes.create_string_buffer(ROOM)
        size, start = ctypes.c_size_t(len(data)), pointer(ctypes.addressof(source))
        out = bytearray()
        while True:
            free, end = ctypes.c_size_t(ROOM), pointer(ctypes.addressof(room))
            result = decode(state, *map(ctypes.byref, (size, start, free, end)), None)
            keep(out, ctypes.string_at(room, ROOM - free.value), limit)
            # BrotliDecoderResult: error, success, needs more input, needs more output.
            if result == 1 and not size.value:
                return bytes(out)
            if result != 3:
                reason = {0: "damaged data", 1: "bytes after the end", 2: "truncated"}
                raise Corrupt(f"br: {reason[result]}")
    finally:
        function(found, "BrotliDecoderDestroyInstance", None, pointer)(state)


def decode(coding, data, limit):
    if coding is None:
        if len(data) > limit:
            raise TooLarge
        return data
    return {"gzip": gunzip, "br": unbrotli, "zstd": unzstd}[coding](data, limit)


def shown(location):
    """Only the server of a redirect target: the rest of it can hold secrets."""
    parts = urlsplit(location)
    host = parts.netloc.rpartition("@")[2]
    return repr(f"{parts.scheme}://{host}")[:200] if host else "another path of this server"


def wrong_status(reply, expected=200):
    """The finding for a status that is not the expected one, or None."""
    status = reply.status
    if status == expected:
        return None
    if 300 <= status < 400 and status != 304:
        try:
            target = shown(reply.get("Location") or "")
        except ValueError:
            target = "an invalid URL"
        return INCONCLUSIVE, f"status {status}, redirect to {target} not followed"
    if status in ENVIRONMENTAL:
        return INCONCLUSIVE, f"status {status}"
    return MISMATCH, f"unexpected status {status}, expected {expected}"


def check_coding(reply, coding):
    """What is wrong with the coding headers of a 200, for a client of this coding."""
    found = []
    sent = reply.coding
    if sent and sent != coding:
        found.append(
            (MISMATCH, f"Content-Encoding {sent[:40]!r} sent to a client that takes {coding}")
        )
    if sent and not reply.varies:
        found.append((MISMATCH, "coded without Vary: Accept-Encoding"))
    return found


class Result:
    """One endpoint and coding."""

    def __init__(self):
        self.findings = []
        # Wrong only if the resource stayed the same during the check.
        self.if_stable = []
        self.reply = None
        self.plain = None

    @property
    def verdict(self):
        return max((level for level, _ in self.findings), default=PASS)


def probe(url, coding, limits):
    """GET, HEAD and conditional GET of one endpoint. Decodes, but compares with no other."""
    result = Result()
    add = result.findings.append
    headers = {"Accept-Encoding": coding}
    if coding in LIBRARIES and library(coding) is None:
        add((INCONCLUSIVE, f"no decoder: lib{LIBRARIES[coding]} is not installed"))
    try:
        reply = fetch(url, "GET", headers, limits)
    except Failed as error:
        add((INCONCLUSIVE, f"GET: {error}"))
        return result
    bad = wrong_status(reply)
    if bad:
        add((bad[0], f"GET: {bad[1]}"))
        return result
    result.reply = reply
    result.findings += check_coding(reply, coding)
    sent = reply.coding
    if sent in (None, coding) and (sent not in LIBRARIES or library(sent)):
        try:
            result.plain = decode(sent, reply.body, limits.decoded)
        except Corrupt as error:
            add((MISMATCH, f"body does not decode: {error}"))
        except TooLarge:
            add(
                (
                    INCONCLUSIVE,
                    f"decoded body over {limits.decoded} bytes (--max-decoded) or "
                    f"{MAX_MEMBERS} gzip members: possible decompression bomb",
                )
            )

    try:
        head = fetch(url, "HEAD", headers, limits)
    except Failed as error:
        add((INCONCLUSIVE, f"HEAD: {error}"))
    else:
        bad = wrong_status(head)
        if bad:
            add((bad[0], f"HEAD: {bad[1]}"))
        else:
            result.findings += [
                (level, f"HEAD: {text}") for level, text in check_coding(head, coding)
            ]
            length = head.get("Content-Length")
            if head.coding != sent:
                add((TRANSFORMED, "HEAD: Content-Encoding differs from GET"))
            elif (
                sent is None
                and length is not None
                and (length.lstrip("0") or "0") != str(len(reply.body))
            ):
                result.if_stable.append(
                    f"HEAD: Content-Length {length[:20]!r} is not the length of GET"
                )

    etag, modified = reply.get("ETag"), reply.get("Last-Modified")
    if etag:
        condition = {"If-None-Match": etag}
    elif modified:
        condition = {"If-Modified-Since": modified}
    else:
        add((INCONCLUSIVE, "conditional GET not checked: no ETag or Last-Modified"))
        return result
    try:
        again = fetch(url, "GET", {**headers, **condition}, limits)
    except Failed as error:
        add((INCONCLUSIVE, f"conditional GET: {error}"))
        return result
    bad = wrong_status(again, 304)
    if bad:
        text = f"conditional GET with its own validator: {bad[1]}"
        if again.status == 200:
            result.if_stable.append(text)
        else:
            add((bad[0], text))
    # If-None-Match and a 304 compare entity tags weakly, RFC 9110.
    # A 304 has to repeat the ETag of the 200.
    elif etag and (again.get("ETag") or "").removeprefix("W/") != etag.removeprefix("W/"):
        result.if_stable.append("conditional GET: the 304 has another ETag or none")
    return result


def digest(data):
    return f"sha256 {hashlib.sha256(data).hexdigest()[:16]} ({len(data)} bytes)"


def compare(results, reference, stable):
    """Adds what needs more than one response to the results."""
    changed = MISMATCH if stable else INCONCLUSIVE
    for (endpoint, coding), result in results.items():
        reply = result.reply
        result.findings += [(changed, text) for text in result.if_stable]
        if result.plain is not None:
            if reference is None:
                result.findings.append(
                    (INCONCLUSIVE, "nothing to compare with: no identity body from the origin")
                )
            elif result.plain != reference:
                result.findings.append(
                    (
                        changed,
                        f"decoded {digest(result.plain)} differs from origin identity "
                        f"{digest(reference)}",
                    )
                )
        if reply and coding != "identity" and reply.coding is None:
            result.findings.append((PASS, "sent unencoded"))
        other = results[("origin", coding)].reply
        if endpoint != "cdn" or not reply or not other:
            continue
        if reply.coding != other.coding:
            names = (reply.coding or "identity", other.coding or "identity")
            result.findings.append(
                (TRANSFORMED, f"coding {names[0][:40]!r}, the origin sent {names[1][:40]!r}")
            )
        elif reply.body != other.body:
            result.findings.append((TRANSFORMED, "other encoded bytes than the origin"))
        if reply.get("ETag") != other.get("ETag"):
            result.findings.append((TRANSFORMED, "other ETag than the origin"))


def identity(url, limits):
    """The identity body as it is now, or None."""
    try:
        reply = fetch(url, "GET", {"Accept-Encoding": "identity"}, limits)
    except Failed:
        return None
    return reply.body if reply.status == 200 and reply.coding is None else None


def run(urls, limits, out=sys.stdout):
    # Asked before and after all probes. A change that is undone between them is not seen.
    before = identity(urls["origin"], limits)
    results = {
        (endpoint, coding): probe(urls[endpoint], coding, limits)
        for endpoint in ENDPOINTS
        for coding in CODINGS
    }
    reference = results[("origin", "identity")].plain
    stable = reference is not None and before == reference == identity(urls["origin"], limits)
    compare(results, reference, stable)

    for (endpoint, coding), result in results.items():
        line = f"{endpoint:6} {coding:8} {VERDICTS[result.verdict]}"
        texts = [text for _, text in result.findings]
        print(f"{line}: {'; '.join(texts)}" if texts else line, file=out)
    total = max(result.verdict for result in results.values())
    if reference is not None and not stable:
        total = max(total, INCONCLUSIVE)
        print("origin changed or failed when asked again: no stable resource", file=out)
    print(f"result: {VERDICTS[total]}", file=out)
    return EXIT[total]


def url(value):
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        raise argparse.ArgumentTypeError("not a valid URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise argparse.ArgumentTypeError("an http or https URL with a host is needed")
    if parts.username is not None or parts.password is not None:
        raise argparse.ArgumentTypeError("a user name or password in the URL is not supported")
    if any(not "!" <= char <= "~" for char in value):
        raise argparse.ArgumentTypeError("percent-encode spaces and non-ASCII characters")
    return value


def positive(kind):
    def parse(value):
        number = kind(value)
        # A socket timeout in milliseconds has to fit into a C int.
        if not 0 < number <= (1 << 20 if kind is float else 1 << 30):
            raise argparse.ArgumentTypeError("out of range")
        return number

    parse.__name__ = kind.__name__
    return parse


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("origin", type=url, help="URL of the resource at the origin")
    parser.add_argument("cdn", type=url, help="URL of the same resource at the CDN")
    parser.add_argument(
        "--timeout", type=positive(float), default=10, help="seconds per request (default 10)"
    )
    parser.add_argument(
        "--max-bytes",
        type=positive(int),
        default=16 << 20,
        help="largest body as sent (default 16 MiB)",
    )
    parser.add_argument(
        "--max-decoded",
        type=positive(int),
        default=64 << 20,
        help="largest decoded body (default 64 MiB)",
    )
    args = parser.parse_args(argv)
    limits = Limits(args.timeout, args.max_bytes, args.max_decoded)
    return run({"origin": args.origin, "cdn": args.cdn}, limits)


if __name__ == "__main__":
    sys.exit(main())
