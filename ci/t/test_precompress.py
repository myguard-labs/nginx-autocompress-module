"""tools/precompress.py: the sidecars that it writes, keeps, removes and reports."""

import importlib.util
import json
import os
import random
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness import Nginx, fetch, gunzip, web_root
from test_coexist import unbrotli, unzstd

SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "precompress.py"
spec = importlib.util.spec_from_file_location("precompress", SCRIPT)
assert spec and spec.loader
precompress = importlib.util.module_from_spec(spec)
spec.loader.exec_module(precompress)

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(4000))
CHANGED = PAGE.replace(b"line", b"row")
NOISE = random.Random(93).randbytes(4096)
UNPACK = {"br": unbrotli, "zst": unzstd, "gz": gunzip}
MTIME = 1_600_000_000
# Groups that a file can be given besides the one it gets. root can give any.
OTHER_GROUPS = (set(os.getgroups()) | ({65534} if os.geteuid() == 0 else set())) - {os.getegid()}


class Case(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="precompress-"))
        self.addCleanup(shutil.rmtree, self.base)
        self.root = self.base / "root"
        self.root.mkdir()

    def put(self, name, data, mtime=MTIME):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (mtime, mtime))
        return path

    def run_command(self, *arguments, status=0, path=None, root=None):
        environment = dict(os.environ)
        if path:
            environment["PATH"] = f"{path}{os.pathsep}{environment['PATH']}"
        done = subprocess.run(
            [sys.executable, SCRIPT, *arguments, root or self.root],
            capture_output=True,
            text=True,
            env=environment,
        )
        self.assertEqual(done.returncode, status, done.stdout + done.stderr)
        return done.stderr

    def snapshot(self):
        """Every file of the tree with its bytes and inode."""
        return {
            str(path.relative_to(self.root)): (path.read_bytes(), path.stat().st_ino)
            for path in sorted(self.root.rglob("*"))
            if path.is_file() and not path.is_symlink()
        }

    def assert_sidecars(self, name, data):
        for suffix, unpack in UNPACK.items():
            side = self.root / f"{name}.{suffix}"
            self.assertEqual(unpack(side.read_bytes()), data, side)
            self.assertEqual(side.stat().st_mtime, (self.root / name).stat().st_mtime, side)

    def fake(self, program, body):
        """A program of this name that runs before the real one. $REAL is the real one."""
        directory = self.base / "fake"
        directory.mkdir(exist_ok=True)
        wrapper = directory / program
        wrapper.write_text(f"#!/bin/sh\nREAL={shutil.which(program)}\n{body}\n")
        wrapper.chmod(0o755)
        return directory


class Write(Case):
    def test_new_files_have_sidecars_and_growing_ones_none(self):
        self.put("a.html", PAGE).chmod(0o640)
        self.put("deep/er/b.css", CHANGED)
        self.put("noise.bin", NOISE)
        self.put("empty.js", b"")
        self.run_command("--check", status=1)
        self.run_command()
        self.assert_sidecars("a.html", PAGE)
        self.assert_sidecars("deep/er/b.css", CHANGED)
        self.assertEqual((self.root / "a.html.br").stat().st_mode & 0o777, 0o640)
        for name in ("noise.bin", "empty.js"):
            for suffix in UNPACK:
                self.assertFalse((self.root / f"{name}.{suffix}").exists())
        self.run_command("--check")

    def test_same_input_gives_same_bytes_and_no_rewrite(self):
        other = self.base / "other"
        for root in (self.root, other):
            root.mkdir(exist_ok=True)
            (root / "a.html").write_bytes(PAGE)
            os.utime(root / "a.html", (MTIME, MTIME))
        # Settings of the caller's environment do not count.
        with patch.dict(os.environ, {"ZSTD_CLEVEL": "1", "GZIP": "-1"}):
            self.run_command(root=other)
        self.run_command()
        for suffix in UNPACK:
            self.assertEqual(
                (self.root / f"a.html.{suffix}").read_bytes(),
                (other / f"a.html.{suffix}").read_bytes(),
            )
        before = self.snapshot()
        self.run_command()
        self.assertEqual(self.snapshot(), before)

    def test_changed_source(self):
        self.put("a.html", PAGE)
        self.run_command()
        self.put("a.html", CHANGED)
        report = self.run_command("--check", status=1)
        self.assertEqual(report.count(": stale"), 3, report)
        self.run_command()
        self.assert_sidecars("a.html", CHANGED)
        self.run_command("--check")

    def test_changed_modification_time(self):
        self.put("a.html", PAGE)
        self.run_command()
        self.put("a.html", PAGE, MTIME + 60)
        self.run_command("--check", status=1)
        self.run_command()
        self.assert_sidecars("a.html", PAGE)

    def test_missing_sidecar(self):
        self.put("a.html", PAGE)
        self.run_command()
        (self.root / "a.html.zst").unlink()
        report = self.run_command("--check", status=1)
        self.assertIn("'a.html.zst': missing", report)
        self.assertFalse((self.root / "a.html.zst").exists())
        self.run_command()
        self.assert_sidecars("a.html", PAGE)

    def test_source_that_no_longer_shrinks_or_is_gone(self):
        self.put("a.html", PAGE)
        self.put("gone/b.html", PAGE)
        self.put("c.html", PAGE)
        self.run_command()
        self.put("a.html", NOISE)
        (self.root / "gone/b.html").unlink()
        report = self.run_command("--check", status=1)
        self.assertIn("'gone/b.html.br': stale: its source is gone", report)
        self.run_command()
        self.assertEqual(
            sorted(self.snapshot()),
            [".precompress.json", "a.html", "c.html", "c.html.br", "c.html.gz", "c.html.zst"],
        )
        self.run_command("--check")
        shutil.rmtree(self.root / "gone")
        (self.root / "c.html").unlink()
        self.run_command()
        self.assertEqual(sorted(self.snapshot()), [".precompress.json", "a.html"])

    def test_manifest_outside_the_tree(self):
        self.put("a.html", PAGE)
        manifest = self.base / "record.json"
        self.run_command("--manifest", manifest)
        self.assertFalse((self.root / ".precompress.json").exists())
        self.run_command("--manifest", manifest, "--check")
        manifest.write_text("{}")
        before = self.snapshot()
        report = self.run_command("--manifest", manifest, status=2)
        self.assertIn("is not a manifest", report)
        self.assertEqual(manifest.read_text(), "{}")
        self.assertEqual(self.snapshot(), before)

    def test_changed_permissions(self):
        source = self.put("a.html", PAGE)
        source.chmod(0o644)
        self.run_command()
        source.chmod(0o600)
        self.run_command("--check", status=1)
        self.run_command()
        for suffix in UNPACK:
            self.assertEqual((self.root / f"a.html.{suffix}").stat().st_mode & 0o777, 0o600)

    @unittest.skipUnless(OTHER_GROUPS, "no second group")
    def test_group_of_a_restricted_source(self):
        group = min(OTHER_GROUPS)
        source = self.put("a.html", PAGE)
        source.chmod(0o640)
        self.run_command()
        os.chown(source, -1, group)
        self.run_command("--check", status=1)
        self.run_command()
        for suffix in UNPACK:
            self.assertEqual((self.root / f"a.html.{suffix}").stat().st_gid, group)

    def test_access_control_list(self):
        source = self.put("a.html", PAGE)
        source.chmod(0o644)
        self.run_command()
        # Version 2, then tag, permissions and id: owner rw, user 65534 nothing, group r,
        # mask r, others r.
        entries = [(1, 6, -1), (2, 0, 65534), (4, 4, -1), (16, 4, -1), (32, 4, -1)]
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *entry) for entry in entries)
        try:
            os.setxattr(source, precompress.ACL, acl)
        except OSError as error:
            self.skipTest(f"no access control lists here: {error}")
        self.run_command("--check", status=1)
        self.run_command()
        for suffix in UNPACK:
            self.assertEqual(os.getxattr(self.root / f"a.html.{suffix}", precompress.ACL), acl)
        self.run_command("--check")
        os.removexattr(source, precompress.ACL)
        self.run_command()
        for suffix in UNPACK:
            self.assertNotIn(precompress.ACL, os.listxattr(self.root / f"a.html.{suffix}"))

    def test_owner_of_the_source(self):
        self.put("a.html", PAGE)
        read = precompress.read
        other = os.getuid() + 1
        given = []

        def of_another_user(directory, name):
            found = read(directory, name)
            if str(name).endswith(".precompress.json") and found is not None:
                # The record is root's own in this story.
                return found[0], SimpleNamespace(st_uid=0), found[2]
            if name != "a.html":
                return found
            data, status, acl = found
            fields = ("st_ino", "st_size", "st_gid", "st_mtime", "st_atime_ns", "st_mtime_ns")
            fake = SimpleNamespace(**{field: getattr(status, field) for field in fields})
            fake.st_ctime_ns, fake.st_uid = status.st_ctime_ns, other
            fake.st_mode = stat.S_IFREG | 0o644
            return data, fake, acl

        with (
            patch.object(precompress, "read", of_another_user),
            patch.object(precompress.os, "fchown", lambda file, *ids: given.append(ids)),
            patch.object(precompress.os, "geteuid", lambda: 0),
        ):
            self.assertEqual(precompress.main([str(self.root)]), 0)
            self.assertEqual(given, [(other, os.getegid())] * 3)
            # The sidecars did not get that owner here: root has to report it.
            self.assertEqual(precompress.main(["--check", str(self.root)]), 1)

    @unittest.skipUnless(os.geteuid() == 0, "only root can give files away")
    def test_private_source_of_the_server_user(self):
        source = self.put("a.html", PAGE)
        source.chmod(0o600)
        os.chown(source, 65534, -1)
        self.base.chmod(0o755)
        self.root.chmod(0o755)
        self.run_command()
        for suffix in UNPACK:
            side = self.root / f"a.html.{suffix}"
            self.assertEqual(side.stat().st_uid, 65534)
            subprocess.run(["cat", side], user=65534, capture_output=True, check=True)
        self.run_command("--check")
        os.chown(self.root / "a.html.br", 0, -1)
        self.run_command("--check", status=1)
        self.run_command()
        self.assertEqual((self.root / "a.html.br").stat().st_uid, 65534)

    def test_owner_can_read_each_sidecar(self):
        # A source of somebody else that the command reads through its group.
        self.put("a.html", PAGE)
        read = precompress.read

        def group_only(directory, name):
            found = read(directory, name)
            if name != "a.html":
                return found
            data, status, acl = found
            fields = ("st_ino", "st_size", "st_gid", "st_mtime", "st_atime_ns", "st_mtime_ns")
            fake = SimpleNamespace(**{field: getattr(status, field) for field in fields})
            fake.st_ctime_ns, fake.st_mode = status.st_ctime_ns, stat.S_IFREG | 0o040
            fake.st_uid = status.st_uid
            return data, fake, acl

        with patch.object(precompress, "read", group_only):
            self.assertEqual(precompress.main([str(self.root)]), 0)
        for suffix in UNPACK:
            self.assertEqual((self.root / f"a.html.{suffix}").stat().st_mode & 0o777, 0o440)

    def test_owner_bits_of_an_access_control_list(self):
        self.put("a.html", PAGE)
        read = precompress.read
        # Owner nothing, user 65534 nothing, group, mask and others r.
        entries = [(1, 0, -1), (2, 0, 65534), (4, 4, -1), (16, 4, -1), (32, 4, -1)]
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *entry) for entry in entries)

        def unreadable_to_its_owner(directory, name):
            found = read(directory, name)
            if name != "a.html":
                return found
            data, status, _ = found
            fields = ("st_ino", "st_size", "st_gid", "st_mtime", "st_atime_ns", "st_mtime_ns")
            fake = SimpleNamespace(**{field: getattr(status, field) for field in fields})
            fake.st_ctime_ns, fake.st_mode = status.st_ctime_ns, stat.S_IFREG | 0o044
            fake.st_uid = status.st_uid
            return data, fake, acl

        try:
            os.setxattr(self.root / "a.html", precompress.ACL, acl)
        except OSError as error:
            self.skipTest(f"no access control lists here: {error}")
        os.removexattr(self.root / "a.html", precompress.ACL)
        # The list changed the permission bits of the file; give them back.
        (self.root / "a.html").chmod(0o644)
        with patch.object(precompress, "read", unreadable_to_its_owner):
            self.assertEqual(precompress.main([str(self.root)]), 0)
            self.assertEqual(precompress.main(["--check", str(self.root)]), 0)
        for suffix in UNPACK:
            self.assertEqual((self.root / f"a.html.{suffix}").stat().st_mode & 0o777, 0o444)

    def test_manifest_is_for_its_owner_only(self):
        self.put("a.html", PAGE)
        self.run_command()
        self.assertEqual((self.root / ".precompress.json").stat().st_mode & 0o777, 0o600)

    def test_manifest_of_another_user(self):
        self.put("a.html", PAGE)
        self.run_command()
        self.put("a.html", CHANGED)
        before = self.snapshot()
        read = precompress.read

        def of_another_user(directory, name):
            found = read(directory, name)
            if not str(name).endswith(".precompress.json"):
                return found
            data, _, acl = found
            return data, SimpleNamespace(st_uid=os.geteuid() + 1), acl

        with patch.object(precompress, "read", of_another_user):
            self.assertEqual(precompress.main([str(self.root)]), 2)
        self.assertEqual(self.snapshot(), before)

    def test_no_access_from_the_list_of_the_directory(self):
        self.put("a.html", PAGE).chmod(0o640)
        # Version 2, then tag, permissions and id: owner rw, user 65534 r, group r, mask r.
        entries = [(1, 6, -1), (2, 4, 65534), (4, 4, -1), (16, 4, -1), (32, 0, -1)]
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHi", *entry) for entry in entries)
        try:
            os.setxattr(self.root, "system.posix_acl_default", acl)
        except OSError as error:
            self.skipTest(f"no access control lists here: {error}")
        chmod = os.fchmod
        listed = []

        def watch(file, mode):
            listed.append(precompress.access_list(file))
            chmod(file, mode)

        with patch.object(precompress.os, "fchmod", watch):
            self.assertEqual(precompress.main([str(self.root)]), 0)
        # Three sidecars and the manifest, none with a list when its mode opens up.
        self.assertEqual(listed, [None] * 4)

    def test_manifest_with_the_name_of_a_sidecar(self):
        self.put("a.html", PAGE)
        self.run_command("--manifest", self.root / "a.html.br", status=2)
        self.assertEqual(sorted(self.snapshot()), ["a.html"])

    def test_record_that_the_command_cannot_have_written(self):
        asset = self.put("keep.html", PAGE)
        entry = {"source": "", "encoder": "", "previous": None}
        entry["sha256"] = precompress.digest(PAGE)
        for files in ([], {"keep.html": entry}, {".br": entry}, {"a.br": {}}, {"a.br": 1}):
            record = {"format": precompress.FORMAT, "files": files}
            (self.root / ".precompress.json").write_text(json.dumps(record))
            report = self.run_command(status=2)
            self.assertIn("is not a manifest", report)
            self.assertEqual(asset.read_bytes(), PAGE)

    def test_tree_at_the_filesystem_root(self):
        self.put("a.html", PAGE)
        self.run_command()
        # "/" is too large to walk: hand it the one directory.
        root = self.root.resolve()
        tree = precompress.Tree("/", precompress.Manifest(root / ".precompress.json"), True)
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, directory)
        tree.directory(directory, f"{root.relative_to('/')}/", sorted(os.listdir(root)))
        # Its own record is not a file to make sidecars for.
        self.assertEqual(tree.problems, 0)

    def test_window_of_a_large_file(self):
        # More than the 8 MiB that the static handler accepts as a window.
        data = PAGE * (9 * 1024 * 1024 // len(PAGE))
        self.put("big.html", data)
        self.run_command()
        subprocess.run(["zstd", "-qt", "--memory=8MB", self.root / "big.html.zst"], check=True)
        self.assert_sidecars("big.html", data)


class Others(Case):
    """Files that the command did not write, and symlinks."""

    def test_foreign_sidecar_is_never_replaced(self):
        self.put("a.html", PAGE)
        good = subprocess.run(["gzip", "-1nc"], input=PAGE, capture_output=True, check=True)
        self.put("a.html.gz", good.stdout)
        self.put("a.html.br", b"from somebody else")
        # Without a source it is none of this command's business.
        self.put("orphan.br", b"data")
        report = self.run_command(status=1)
        self.assertIn("'a.html.br': stale, and not written by this command", report)
        self.assertNotIn("a.html.gz", report)
        self.put("a.html", CHANGED)
        report = self.run_command(status=1)
        self.assertIn("a.html.gz", report)
        self.assertEqual((self.root / "a.html.gz").read_bytes(), good.stdout)
        self.assertEqual((self.root / "a.html.br").read_bytes(), b"from somebody else")
        self.assertEqual((self.root / "orphan.br").read_bytes(), b"data")
        self.assertEqual(unzstd((self.root / "a.html.zst").read_bytes()), CHANGED)

    def test_check_without_a_decoder(self):
        self.put("a.html", PAGE)
        good = subprocess.run(["brotli", "-c"], input=PAGE, capture_output=True, check=True)
        self.put("a.html.br", good.stdout)
        programs = self.base / "programs"
        programs.mkdir()
        for name in ("gzip", "zstd"):
            (programs / name).symlink_to(shutil.which(name))
        with patch.dict(os.environ, {"PATH": str(programs)}):
            self.assertEqual(precompress.main(["--check", str(self.root)]), 2)

    def test_sidecar_that_somebody_replaced_is_foreign(self):
        self.put("a.html", PAGE)
        self.run_command()
        self.put("a.html.br", b"replaced")
        self.put("a.html", CHANGED)
        self.run_command(status=1)
        self.assertEqual((self.root / "a.html.br").read_bytes(), b"replaced")
        (self.root / "a.html").unlink()
        self.run_command()
        self.assertEqual((self.root / "a.html.br").read_bytes(), b"replaced")

    def test_symlinks_are_not_followed(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret.html").write_bytes(PAGE)
        (outside / "target").write_bytes(b"keep")
        self.put("a.html", PAGE)
        (self.root / "dir").symlink_to(outside)
        (self.root / "file.html").symlink_to(outside / "secret.html")
        (self.root / "a.html.br").symlink_to(outside / "target")
        report = self.run_command(status=1)
        self.assertIn("'a.html.br': not a regular file", report)
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ["secret.html", "target"])
        self.assertEqual((outside / "target").read_bytes(), b"keep")
        self.assertTrue((self.root / "a.html.br").is_symlink())
        self.assertFalse((self.root / "file.html.br").exists())
        # The tree itself may be named through a symlink.
        (self.base / "current").symlink_to(self.root)
        (self.root / "a.html.br").unlink()
        self.run_command(root=self.base / "current")
        self.run_command("--check", root=self.base / "current")

    def test_manifest_that_is_a_symlink(self):
        self.put("a.html", PAGE)
        (self.base / "other").write_bytes(b"keep")
        (self.root / ".precompress.json").symlink_to(self.base / "other")
        self.run_command(status=2)
        self.assertEqual((self.base / "other").read_bytes(), b"keep")


class Meanwhile(Case):
    """Another program writes into the tree while the command runs."""

    def check_left_alone(self):
        pack = precompress.pack

        def intrude(suffix, data):
            if suffix == "br":
                (self.root / "a.html.br").write_bytes(b"from somebody else")
            return pack(suffix, data)

        with patch.object(precompress, "pack", intrude):
            self.assertEqual(precompress.main([str(self.root)]), 1)
        self.assertEqual((self.root / "a.html.br").read_bytes(), b"from somebody else")
        self.assertEqual(unzstd((self.root / "a.html.zst").read_bytes()), PAGE)

    def test_source_that_changes(self):
        source = self.put("a.html", PAGE)
        pack = precompress.pack

        def deploy(suffix, data):
            if suffix == "gz":
                source.write_bytes(CHANGED)
            return pack(suffix, data)

        with patch.object(precompress, "pack", deploy):
            self.assertEqual(precompress.main([str(self.root)]), 1)
        self.assertEqual(sorted(self.snapshot()), [".precompress.json", "a.html"])

    def test_source_that_changes_before_a_removal(self):
        self.put("a.html", PAGE)
        self.run_command()
        source = self.put("a.html", NOISE)
        pack = precompress.pack

        def deploy(suffix, data):
            if suffix == "gz":
                source.write_bytes(PAGE)
            return pack(suffix, data)

        with patch.object(precompress, "pack", deploy):
            self.assertEqual(precompress.main([str(self.root)]), 1)
        for suffix in UNPACK:
            self.assertTrue((self.root / f"a.html.{suffix}").exists())

    def test_source_that_returns_before_a_removal(self):
        source = self.put("a.html", PAGE)
        self.run_command()
        source.unlink()
        save = precompress.Manifest.save

        def deploy(manifest):
            source.write_bytes(PAGE)
            save(manifest)

        with patch.object(precompress.Manifest, "save", deploy):
            self.assertEqual(precompress.main([str(self.root)]), 1)
        for suffix in UNPACK:
            self.assertTrue((self.root / f"a.html.{suffix}").exists())
        self.run_command()
        self.assert_sidecars("a.html", PAGE)

    def test_at_a_free_name(self):
        self.put("a.html", PAGE)
        self.check_left_alone()

    def test_in_place_of_an_own_sidecar(self):
        self.put("a.html", CHANGED)
        self.run_command()
        self.put("a.html", PAGE)
        self.check_left_alone()


class Interrupted(Case):
    def setUp(self):
        super().setUp()
        self.put("a.html", PAGE)
        self.run_command()
        self.old = self.snapshot()
        self.put("a.html", CHANGED)

    def assert_old_sidecars(self):
        for suffix in UNPACK:
            name = f"a.html.{suffix}"
            self.assertEqual((self.root / name).read_bytes(), self.old[name][0])

    def recover(self):
        self.run_command("--check", status=1)
        self.run_command()
        self.assert_sidecars("a.html", CHANGED)
        self.run_command("--check")

    def test_killed_while_packing(self):
        # gzip is the last: two sidecars are ready, then the run is killed.
        path = self.fake("gzip", '[ "$1" = -nc ] && kill -KILL $PPID\nexec $REAL "$@"')
        self.run_command(status=-9, path=path)
        left = sorted(self.root.glob(".precompress.*.tmp"))
        self.assertEqual(len(left), 2)
        self.assert_old_sidecars()
        self.recover()
        # Reported, not removed: a name alone does not make a file the command's own.
        self.assertEqual(sorted(self.root.glob(".precompress.*.tmp")), left)
        self.assertIn("unfinished file", self.run_command())

    def test_stopped_before_a_removal(self):
        self.put("a.html", NOISE)

        def stop(directory, name):
            raise KeyboardInterrupt

        with patch.object(precompress, "remove", stop), self.assertRaises(KeyboardInterrupt):
            precompress.main([str(self.root)])
        self.assert_old_sidecars()
        self.run_command()
        self.assertEqual(sorted(self.snapshot()), [".precompress.json", "a.html"])

    def test_stopped_between_the_renames(self):
        publish = precompress.publish
        renames = []

        def stop(directory, temporary, name, replace=True):
            if name.startswith("a.html."):
                renames.append(name)
                if len(renames) == 2:
                    raise KeyboardInterrupt
            publish(directory, temporary, name, replace)

        with patch.object(precompress, "publish", stop), self.assertRaises(KeyboardInterrupt):
            precompress.main([str(self.root)])
        self.assertEqual(renames, ["a.html.br", "a.html.zst"])
        self.assertEqual(unbrotli((self.root / "a.html.br").read_bytes()), CHANGED)
        self.assertEqual((self.root / "a.html.zst").read_bytes(), self.old["a.html.zst"][0])
        # The sidecar that stayed is still this command's, also after another change.
        self.put("a.html", CHANGED + b"more")
        self.run_command()
        self.assert_sidecars("a.html", CHANGED + b"more")

    def test_encoder_that_names_no_version(self):
        path = self.fake("zstd", '[ "$1" = --version ] && exit 0\nexec $REAL "$@"')
        report = self.run_command(status=2, path=path)
        self.assertIn("zstd --version printed nothing", report)
        self.assert_old_sidecars()
        self.recover()

    def test_output_that_does_not_decode_to_the_source(self):
        path = self.fake("brotli", '[ "$1" = -c ] && exec $REAL -c </dev/null\nexec $REAL "$@"')
        report = self.run_command(status=2, path=path)
        self.assertIn("does not decode to its source", report)
        self.assert_old_sidecars()
        self.assertEqual(list(self.root.glob(".precompress.*.tmp")), [])
        self.recover()

    def test_encoder_that_fails(self):
        path = self.fake("zstd", '[ "$1" = -qc ] && exit 1\nexec $REAL "$@"')
        self.run_command(status=2, path=path)
        self.assert_old_sidecars()
        self.assertEqual(list(self.root.glob(".precompress.*.tmp")), [])
        self.recover()


class Served(Case):
    """The static handler and gzip_static serve what was written."""

    def test_each_coding(self):
        data = PAGE * (9 * 1024 * 1024 // len(PAGE))
        files = {"a.html": PAGE, "big.html": data}
        root = web_root(files, self.addCleanup)
        self.run_command(root=root)
        nginx = Nginx(
            f"location / {{ root {root}; zstd_static on; brotli_static on; gzip_static on; }}\n",
            root,
            self.addCleanup,
        )
        for name, body in files.items():
            for coding, suffix in (("zstd", "zst"), ("br", "br"), ("gzip", "gz")):
                response = fetch(nginx.port, f"/{name}", {"Accept-Encoding": coding})
                self.assertEqual(response.headers.get("content-encoding"), coding)
                self.assertTrue(response.body == (root / f"{name}.{suffix}").read_bytes())
                self.assertTrue(UNPACK[suffix](response.body) == body)


if __name__ == "__main__":
    unittest.main()
