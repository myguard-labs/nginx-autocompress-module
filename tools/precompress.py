#!/usr/bin/env python3
# Copyright (C) 2026 Thijs Eilander
# SPDX-License-Identifier: BSD-2-Clause
"""Writes .br, .zst and .gz sidecars next to the files of a tree, for brotli_static,
zstd_static and gzip_static.

The static handler finds a sidecar by its suffix after the name of the original and takes
Last-Modified and the ETag from the sidecar, so each one gets the modification time of its
source. A .zst file must be one frame with a window of at most 8 MiB and no dictionary.

The manifest records what this command wrote: for each sidecar the SHA-256 of the source, of
the sidecar and the encoder. A sidecar is the command's own only while its bytes are those
that the manifest records. Every other one is left alone. A variant that is not smaller
than its source is recorded as skipped.

Exit status: 0 done, 1 something is stale or missing, 2 the command could not do its work.
"""

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import struct
import subprocess
import sys

# Suffix: how to pack and how to unpack. The same input and the same encoder version give the
# same bytes: no name or time in the gzip header, one thread for zstd.
CODINGS = {
    "br": (["brotli", "-c", "--quality=11", "--lgwin=22"], ["brotli", "-dc"]),
    "zst": (["zstd", "-qc", "-19", "--single-thread"], ["zstd", "-qdc", "--memory=8MB"]),
    "gz": (["gzip", "-nc", "-9"], ["gzip", "-dc"]),
}
SUFFIXES = tuple(f".{suffix}" for suffix in CODINGS)
MANIFEST = ".precompress.json"
FORMAT = "autocompress-precompress-1"
# The files of a write that has not finished.
TEMPORARY = re.compile(r"\.precompress\.[0-9a-f]{16}\.tmp")
# A sidecar that is there but is not a regular file, for example a symlink.
SPECIAL = object()
# The attribute that holds the POSIX access control list of a file.
ACL = "system.posix_acl_access"


class Failure(Exception):
    """The command cannot go on."""


class Rejected(Failure):
    """A program ran and refused its input."""


def run(command, data):
    """The output of one of the programs. Variables such as ZSTD_CLEVEL do not reach it."""
    environment = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C"}
    try:
        done = subprocess.run(command, input=data, capture_output=True, env=environment)
    except OSError as error:
        raise Failure(f"cannot run {command[0]}: {error}") from None
    if done.returncode:
        message = done.stderr.decode(errors="replace").strip()
        raise Rejected(f"{command[0]} failed with status {done.returncode}: {message}")
    return done.stdout


def encoder(suffix):
    """The program, its version and its options: what the bytes of a sidecar depend on."""
    command = CODINGS[suffix][0]
    lines = run([command[0], "--version"], b"").decode(errors="replace").splitlines()
    if not lines:
        raise Failure(f"{command[0]} --version printed nothing")
    return f"{lines[0]}: {' '.join(command)}"


def pack(suffix, data):
    command = CODINGS[suffix][0]
    if suffix == "zst":
        # With the length in the header, the window is no larger than the file.
        command = [*command, f"--stream-size={len(data)}"]
    return run(command, data)


def decodes_to(suffix, packed, data):
    try:
        return run(CODINGS[suffix][1], packed) == data
    except Rejected:
        return False


def digest(data):
    return hashlib.sha256(data).hexdigest()


def access_list(file):
    """The access control list of an open file, or None if it has only permission bits."""
    try:
        return os.getxattr(file, ACL)
    except OSError as error:
        if error.errno in (errno.ENODATA, errno.ENOTSUP):
            return None
        raise


def set_access_list(file, value):
    if value is not None:
        os.setxattr(file, ACL, value)
    elif access_list(file) is not None:
        # The directory gave the new file one that the source does not have.
        os.removexattr(file, ACL)


def read(directory, name):
    """The bytes and status of a regular file, SPECIAL for anything else, None if not there.

    Does not follow a symlink.
    """
    try:
        status = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(status.st_mode):
        return SPECIAL
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as file:
        status = os.fstat(file.fileno())
        if not stat.S_ISREG(status.st_mode):
            return SPECIAL
        return file.read(), status, access_list(file.fileno())


def owner_readable(acl):
    """The access list with read access for the owner, as the mode of a sidecar has."""
    if acl is None:
        return None
    # A version number, then tag, permissions and id of each entry. Tag 1 is the owner.
    entries = struct.iter_unpack("<HHI", acl[4:])
    return acl[:4] + b"".join(
        struct.pack("<HHI", tag, permissions | (4 if tag == 1 else 0), who)
        for tag, permissions, who in entries
    )


def regular_identity(directory, name):
    """The identity of a regular file, None for anything else and if it is not there."""
    try:
        status = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return None
    return identity(status) if stat.S_ISREG(status.st_mode) else None


def group_matters(mode):
    """Whether the group may do something else with the file than everybody may."""
    return mode >> 3 & 7 != mode & 7


def set_owner(file, user, group, mode, acl):
    """The owner and group of the source. Only root can give a file away."""
    try:
        os.fchown(file, user, group)
    except PermissionError:
        try:
            os.fchown(file, -1, group)
        except PermissionError:
            # The group bits would then be for other people than those of the source.
            if acl is not None or group_matters(mode):
                raise


def write_temporary(directory, data, mode, times=None, owner=None, acl=None):
    """A new file with these bytes, on disk, under a temporary name."""
    name = f".precompress.{secrets.token_hex(8)}.tmp"
    handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
            file.flush()
            if owner is not None:
                set_owner(file.fileno(), *owner, mode, acl)
            # The list first: with one from the directory, the mode would open the file to others.
            set_access_list(file.fileno(), acl)
            os.fchmod(file.fileno(), mode)
            if times:
                os.utime(file.fileno(), ns=times)
            os.fsync(file.fileno())
    except BaseException:
        remove(directory, name)
        raise
    return name


def publish(directory, temporary, name, replace=True):
    """Gives the new file its name in one step. Without replace, the name has to be free."""
    if replace:
        os.rename(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    else:
        os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        remove(directory, temporary)


def holds(directory, name, expected):
    """Whether the name still has the bytes with this digest, or is still free for None."""
    current = read(directory, name)
    if current is None or current is SPECIAL:
        return current is expected
    return digest(current[0]) == expected


def valid(key, entry):
    """Whether this is a record that the command can have written."""
    source, _, suffix = key.rpartition("/")[2].rpartition(".")
    if not source or suffix not in CODINGS or not isinstance(entry, dict):
        return False
    texts = all(isinstance(entry.get(field), str) for field in ("source", "encoder"))
    return texts and all(
        field in entry and isinstance(entry[field], str | None) for field in ("sha256", "previous")
    )


def remove(directory, name):
    with contextlib.suppress(FileNotFoundError):
        os.unlink(name, dir_fd=directory)


def identity(status):
    """Changes when the file is replaced or written to."""
    return status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def attributes_match(sidecar, source, mode):
    """Modification time, permission bits, access list and, if they count, owner and group."""
    _, status, acl = sidecar
    _, wanted, wanted_acl = source
    # Whole seconds: nginx makes Last-Modified and the ETag from those.
    return (
        int(status.st_mtime) == int(wanted.st_mtime)
        and stat.S_IMODE(status.st_mode) == mode
        and acl == owner_readable(wanted_acl)
        and (acl is None and not group_matters(mode) or status.st_gid == wanted.st_gid)
        # Only root can give a file the owner of its source.
        and (status.st_uid == wanted.st_uid or os.geteuid() != 0)
    )


class Manifest:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.files = {}
        self.saved = {}
        found = read(None, self.path)
        if found is None:
            return
        if found is not SPECIAL and found[1].st_uid not in (os.geteuid(), 0):
            # It says which files to replace and remove.
            raise Failure(f"{self.path!r} belongs to another user")
        try:
            content = json.loads(found[0]) if found is not SPECIAL else None
            if content["format"] != FORMAT:
                raise ValueError
            self.files = content["files"]
            if not isinstance(self.files, dict) or not all(
                valid(key, entry) for key, entry in self.files.items()
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise Failure(f"{self.path!r} is not a manifest of this command") from None
        self.saved = dict(self.files)

    def save(self):
        if self.files == self.saved:
            return
        content = {"format": FORMAT, "files": self.files}
        data = json.dumps(content, indent=1, sort_keys=True).encode() + b"\n"
        parent, name = os.path.split(self.path)
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # It lists file names: not for the server to read, unless it runs as this user.
            publish(directory, write_temporary(directory, data, 0o600), name)
            os.fsync(directory)
        finally:
            os.close(directory)
        self.saved = dict(self.files)


class Tree:
    def __init__(self, root, manifest, check):
        self.root = root
        self.manifest = manifest
        self.check = check
        self.problems = 0
        self.written = 0
        self.encoders = {} if check else {suffix: encoder(suffix) for suffix in CODINGS}

    def problem(self, key, what):
        self.problems += 1
        print(f"precompress: {key!r}: {what}", file=sys.stderr)

    def walk(self):
        def fail(error):
            raise error

        visited = set()
        for path, _, names, directory in os.fwalk(self.root, onerror=fail):
            relative = os.path.relpath(path, self.root)
            prefix = "" if relative == "." else f"{relative}/"
            visited.add(prefix)
            self.directory(directory, prefix, sorted(names))
        if not self.check:
            # A directory that is gone took its files with it.
            for key in list(self.manifest.files):
                if key[: key.rfind("/") + 1] not in visited:
                    del self.manifest.files[key]
            self.manifest.save()

    def directory(self, directory, prefix, names):
        """All sidecars of one directory: first every new file, then the manifest, then the
        renames, so that an interrupted run leaves the old sidecars and knows its own."""
        temporaries = {}
        obsolete = []
        entries = {}
        sources = {}
        try:
            for name in names:
                if TEMPORARY.fullmatch(name):
                    # Left by a run that was killed. A name alone does not make it ours.
                    print(f"precompress: {prefix + name!r}: unfinished file", file=sys.stderr)
                    continue
                path = os.path.join(self.root, prefix + name)
                if name.endswith(SUFFIXES) or path == self.manifest.path:
                    continue
                found = read(directory, name)
                if found is None or found is SPECIAL:
                    continue
                sources[name] = identity(found[1])
                for suffix in CODINGS:
                    self.variant(
                        directory, prefix, name, suffix, found, temporaries, obsolete, entries
                    )
            self.orphans(directory, prefix, sources, obsolete)
            if self.check:
                return
            self.manifest.files.update(entries)
            changes = bool(temporaries or obsolete)
            if changes:
                self.manifest.save()
            for name in list(temporaries):
                # Something else than this command may have written there since.
                expected = entries[prefix + name]["previous"]
                source = name.rpartition(".")[0]
                if regular_identity(directory, source) != sources[source]:
                    self.problem(prefix + name, "its source changed during the run")
                    continue
                if not holds(directory, name, expected):
                    self.problem(prefix + name, "changed during the run, left alone")
                    continue
                publish(directory, temporaries[name], name, replace=expected is not None)
                del temporaries[name]
                self.written += 1
            for name, expected in obsolete:
                source = name.rpartition(".")[0]
                if regular_identity(directory, source) != sources.get(source):
                    self.problem(prefix + name, "its source changed during the run")
                    continue
                if not holds(directory, name, expected):
                    self.problem(prefix + name, "changed during the run, left alone")
                    continue
                remove(directory, name)
                if source not in sources:
                    del self.manifest.files[prefix + name]
            if changes:
                os.fsync(directory)
        finally:
            for temporary in temporaries.values():
                remove(directory, temporary)

    def variant(self, directory, prefix, source, suffix, found, temporaries, obsolete, entries):
        data, status, acl = found
        name = f"{source}.{suffix}"
        key = prefix + name
        entry = self.manifest.files.get(key)
        source_digest = digest(data)
        current = read(directory, name)
        if current is SPECIAL:
            self.problem(key, "not a regular file, left alone")
            return
        current_digest = None if current is None else digest(current[0])
        ours = bool(entry) and current is not None
        ours = ours and current_digest in (entry["sha256"], entry["previous"])
        if current is not None and not ours:
            # Not from this command. It is served all the same, so it has to match.
            if not decodes_to(suffix, current[0], data):
                self.problem(key, "stale, and not written by this command: left alone")
            return
        fresh = bool(entry) and entry["source"] == source_digest
        fresh = fresh and current_digest == entry["sha256"]
        # The command owns the sidecar and reads it again in later runs.
        mode = stat.S_IMODE(status.st_mode) & 0o777 | stat.S_IRUSR
        fresh = fresh and (current is None or attributes_match(current, found, mode))
        if self.check:
            if not fresh:
                self.problem(key, "missing" if current is None else "stale")
            return
        if fresh and entry["encoder"] == self.encoders[suffix]:
            return
        packed = pack(suffix, data)
        new = {"source": source_digest, "encoder": self.encoders[suffix]}
        new["previous"] = current_digest
        if len(packed) >= len(data):
            new["sha256"] = None
            if current is not None:
                obsolete.append((name, current_digest))
        else:
            new["sha256"] = digest(packed)
            temporaries[name] = write_temporary(
                directory,
                packed,
                mode,
                (status.st_atime_ns, status.st_mtime_ns),
                (status.st_uid, status.st_gid),
                owner_readable(acl),
            )
            # What is on disk, not what is in memory.
            written = read(directory, temporaries[name])
            if not decodes_to(suffix, written[0], data):
                raise Failure(f"{key!r}: the new sidecar does not decode to its source")
        entries[key] = new

    def orphans(self, directory, prefix, sources, obsolete):
        """Sidecars of this command whose source is gone."""
        for key, entry in list(self.manifest.files.items()):
            head, _, name = key.rpartition("/")
            if (f"{head}/" if head else "") != prefix or name.rpartition(".")[0] in sources:
                continue
            current = read(directory, name)
            ours = current is not None and current is not SPECIAL
            if ours and digest(current[0]) in (entry["sha256"], entry["previous"]):
                if self.check:
                    self.problem(key, "stale: its source is gone")
                else:
                    obsolete.append((name, digest(current[0])))
            elif not self.check:
                del self.manifest.files[key]


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__.partition("\n\n")[0])
    parser.add_argument("root", help="the directory that nginx serves")
    parser.add_argument(
        "--check",
        action="store_true",
        help="write nothing; fail if a sidecar is stale or missing",
    )
    parser.add_argument("--manifest", help=f"where the record is kept (default: ROOT/{MANIFEST})")
    options = parser.parse_args(arguments)
    try:
        # The tree that was named may be a symlink, as in a release layout.
        root = os.path.realpath(options.root, strict=True)
        lock = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            kind = fcntl.LOCK_SH if options.check else fcntl.LOCK_EX
            try:
                fcntl.flock(lock, kind | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Failure("another run works on this tree") from None
            path = options.manifest or os.path.join(root, MANIFEST)
            parent, name = os.path.split(os.path.abspath(path))
            if name.endswith(SUFFIXES):
                raise Failure(f"{path!r}: a manifest cannot have the name of a sidecar")
            manifest = Manifest(os.path.join(os.path.realpath(parent), name))
            tree = Tree(root, manifest, options.check)
            tree.walk()
        finally:
            os.close(lock)
    except (Failure, OSError) as error:
        print(f"precompress: {error}", file=sys.stderr)
        return 2
    if not options.check:
        print(f"precompress: {tree.written} sidecars written")
    return 1 if tree.problems else 0


if __name__ == "__main__":
    sys.exit(main())
