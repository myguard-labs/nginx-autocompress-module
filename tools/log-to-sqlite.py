#!/usr/bin/env python3
"""Load JSON access logs of the dashboard format into the database that the dashboard reads.

    tools/log-to-sqlite.py compression.db /var/log/nginx/autocompress.json [older logs...]

The format is in docs/README.md under "Dashboard". Each run builds the database anew from the
files given and then puts it in place, so that running it again counts nothing twice. A file
that ends in .gz is decompressed and "-" reads standard input. Only the named fields are
stored. A counter or a text that nginx left empty is stored as NULL, not as zero. A line that
is not of the format is skipped and counted. Exit status: 0 done, 1 no line at all was of the
format, a file could not be read or the database could not be written (the database that was
there stays), 2 usage error.
"""

import argparse
import contextlib
import errno
import gzip
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import zlib

SCHEMA = """
CREATE TABLE requests (
    time REAL NOT NULL,
    vhost TEXT NOT NULL,
    coding TEXT,
    step INTEGER,
    bytes_in REAL,
    bytes_out REAL,
    reason TEXT
);
CREATE INDEX requests_time ON requests (time);
CREATE TABLE skipped (lines INTEGER NOT NULL);
"""
TIME = re.compile(r"[0-9]{1,12}(\.[0-9]{1,3})?")
# Bytes are stored as REAL: a sum of integers in SQLite fails when it gets too large.
NUMBER = re.compile(r"[0-9]{1,15}")
FIELDS = ("time", "vhost", "coding", "step", "bytes_in", "bytes_out", "reason")
ACL = "system.posix_acl_access"


def number(text):
    if not text:
        return None
    if not NUMBER.fullmatch(text):
        raise ValueError("not a number")
    return int(text)


def row(line):
    """The values of one line in the order of FIELDS, or ValueError."""
    entry = json.loads(line.decode("utf-8"))
    if not isinstance(entry, dict) or not all(isinstance(entry.get(name), str) for name in FIELDS):
        raise ValueError("not the dashboard format")
    for name in FIELDS:
        entry[name].encode("utf-8")  # SQLite cannot store a lone surrogate
    if not TIME.fullmatch(entry["time"]):
        raise ValueError("not a time")
    bytes_in, bytes_out = number(entry["bytes_in"]), number(entry["bytes_out"])
    # The module reports both or neither.
    if (bytes_in is None) != (bytes_out is None):
        raise ValueError("one counter without the other")
    return (
        float(entry["time"]),
        entry["vhost"] or "(no server_name)",
        entry["coding"] or None,
        number(entry["step"]),
        bytes_in,
        bytes_out,
        entry["reason"] or None,
    )


def rows(paths, counts):
    for path in paths:
        if path == "-":
            # Not ours to close.
            source = contextlib.nullcontext(sys.stdin.buffer)
        else:
            source = (gzip.open if path.endswith(".gz") else open)(path, "rb")
        with source as lines:
            for line in lines:
                try:
                    values = row(line)
                except (ValueError, RecursionError):
                    counts["skipped"] += 1
                    continue
                counts["stored"] += 1
                yield values


def keep_acl(database, temporary):
    absent = (errno.ENODATA, errno.ENOTSUP)
    try:
        acl = os.getxattr(database, ACL)
    except OSError as error:
        if error.errno not in absent:
            raise
    else:
        os.setxattr(temporary, ACL, acl)
        return
    # The new file may have one from the default ACL of the directory.
    try:
        os.removexattr(temporary, ACL)
    except OSError as error:
        if error.errno not in absent:
            raise


def keep_access(database, temporary):
    """Give the new file the owner, group, mode and ACL of the database, so that who could
    read it still can.
    """
    # mkstemp() lets only the owner read, and Grafana runs as another user.
    try:
        there = os.stat(database)
    except FileNotFoundError:
        mask = os.umask(0)
        os.umask(mask)
        os.chmod(temporary, 0o644 & ~mask)
        return
    os.chown(temporary, there.st_uid, there.st_gid)
    # Python reads extended attributes, and so an ACL, on Linux only.
    if hasattr(os, "getxattr"):
        keep_acl(database, temporary)
    os.chmod(temporary, stat.S_IMODE(there.st_mode))


def check_is_database(path):
    """A log given in the place of the database must not be written over."""
    try:
        with open(path, "rb") as source:
            start = source.read(16)
    except FileNotFoundError:
        return
    if start != b"SQLite format 3\x00":
        raise ValueError(f"{path} is not an SQLite database")


def build(database, paths):
    """Write the database and return how many lines were stored and skipped."""
    counts = {"stored": 0, "skipped": 0}
    # Through a link: whoever reads the file that it names sees the new figures too.
    database = os.path.realpath(database)
    check_is_database(database)
    descriptor, temporary = tempfile.mkstemp(
        dir=os.path.dirname(os.path.abspath(database)), suffix=".tmp"
    )
    os.close(descriptor)
    try:
        connection = sqlite3.connect(temporary)
        try:
            with connection:
                connection.executescript(SCHEMA)
                connection.executemany(
                    "INSERT INTO requests VALUES (?, ?, ?, ?, ?, ?, ?)", rows(paths, counts)
                )
                connection.execute("INSERT INTO skipped VALUES (?)", (counts["skipped"],))
        finally:
            connection.close()
        if counts["skipped"] and not counts["stored"]:
            raise ValueError(f"none of the {counts['skipped']} lines is of the dashboard format")
        keep_access(database, temporary)
        os.replace(temporary, database)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return counts


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("database")
    parser.add_argument("log", nargs="+")
    options = parser.parse_args(arguments)
    try:
        counts = build(options.database, options.log)
    except (OSError, EOFError, ValueError, zlib.error, sqlite3.Error) as error:
        print(f"log-to-sqlite: {error}", file=sys.stderr)
        return 1
    print(f"log-to-sqlite: {counts['stored']} lines stored, {counts['skipped']} skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
