import contextlib
import io
import os
import socket
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

from src.errors import SyncError
from src.linux_file_operations import LinuxFiles
from src.main import main
from src.validator import Deadline

SESSION = None  # Set only by the authenticated Linux fixture launcher.
ROOT = Path(__file__).resolve().parents[1]


class LinuxDenialTest(unittest.TestCase):
    def test_linux_plain_cli_refuses_write_without_creating_vaults(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as directory:
            root = Path(directory)
            args = [
                "--all-projects", "--settings", str(ROOT / "config/sync_settings.json"),
                "--projects", str(ROOT / "tests/fixtures/p2_projects.json"),
                "--tree-fixture", str(ROOT / "tests/fixtures/p2_tree.json"),
            ]
            out = io.StringIO()
            unavailable = (patch("src.batch_publish.WindowsFiles", side_effect=SyncError("transaction_unavailable"))
                           if os.name == "nt" else contextlib.nullcontext())
            with unavailable, contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.assertEqual(main([*args, "--dry-run"], repo_root=root), 0)
                self.assertEqual(main(args, repo_root=root), 1)
            self.assertIn("would_write", out.getvalue())
            self.assertIn("transaction_unavailable", out.getvalue())
            self.assertFalse((root / "vaults").exists())

    def test_launcher_rejects_multiple_threads_before_fork(self):
        from run_linux_isolated import fork_single_threaded

        with patch("run_linux_isolated.threading.active_count", return_value=2):
            with self.assertRaisesRegex(SystemExit, "single-threaded"):
                fork_single_threaded()


@unittest.skipUnless(sys.platform == "linux", "Linux kernel and supervised private-UID fixture")
class LinuxPublishTest(unittest.TestCase):
    def setUp(self):
        if SESSION is None:
            self.skipTest("Run through the authorized Linux fixture launcher")
        directory = tempfile.TemporaryDirectory(dir=SESSION.root)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.files = SESSION.fixture_child(self.root)
        self.addCleanup(self.files.close)
        self.page = self.root / "vaults/sample/_NotionSync/pages" / (UUID(int=1).hex + ".md")
        self.new = self.page.with_name(UUID(int=2).hex + ".md")
        self.index = self.page.parent.parent / "_Index.md"
        self.page.parent.mkdir(parents=True)

    def publish(self, changes, current=None, deadline=None):
        deadline = deadline or Deadline(30)
        with self.files.locked(deadline):
            self.files.publish(changes, current or {}, deadline)

    def test_flock_only_protects_cooperating_handles(self):
        other = SESSION.fixture_child(self.root)
        self.addCleanup(other.close)
        with self.files.locked(Deadline(30)):
            with self.assertRaisesRegex(SyncError, "linux_output_busy"), other.locked(Deadline(30)):
                self.fail("second cooperating caller acquired lock")
            # A same-UID operation can ignore the advisory lock.
            self.page.write_bytes(b"uncooperative")
        self.assertEqual(self.page.read_bytes(), b"uncooperative")
        first, second = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with first, second, self.assertRaisesRegex(SyncError, "linux_isolation_required"):
            LinuxFiles(self.root, second)

    def test_root_permission_and_owner_checks(self):
        self.root.chmod(0o777)
        with self.assertRaisesRegex(SyncError, "linux_isolation_required"):
            self.files.preflight(Deadline(30))
        self.root.chmod(0o700)
        fd = self.files.root_fd
        info = os.fstat(fd)
        with patch("src.linux_file_operations.os.getuid", return_value=info.st_uid + 1):
            with self.assertRaisesRegex(SyncError, "linux_isolation_required"):
                self.files._validate_fd(fd)

    def test_new_competitor_is_preserved(self):
        rename = self.files.noreplace

        def race(fd, source, target):
            self.page.write_bytes(b"competitor")
            rename(fd, source, target)

        with patch.object(self.files, "noreplace", side_effect=race):
            with self.assertRaisesRegex(SyncError, "output_changed"):
                self.publish({self.page: b"new"})
        self.assertEqual(self.page.read_bytes(), b"competitor")

    def test_mixed_rollback_after_index_failure_records_new_ctime(self):
        self.page.write_bytes(b"old")
        initial_time = self.page.stat().st_mtime_ns
        apply = self.files._apply

        def fail_on_index(entry, scratch):
            if entry.target == self.index:
                raise SyncError("index_injected")
            apply(entry, scratch)
            self.assertEqual(entry.applied.changed, entry.target.stat().st_ctime_ns)
            self.assertEqual(entry.applied.modified, entry.target.stat().st_mtime_ns)

        with patch.object(self.files, "_apply", side_effect=fail_on_index):
            with self.assertRaisesRegex(SyncError, "index_injected"):
                self.publish({self.page: b"updated", self.new: b"new", self.index: b"index"}, {self.page: b"old"})
        self.assertEqual((self.page.read_bytes(), self.page.stat().st_mtime_ns), (b"old", initial_time))
        self.assertFalse(self.new.exists())
        self.assertFalse(self.index.exists())

    def test_replacement_same_content_and_damaged_backup_are_preserved(self):
        for interference in ("replacement", "backup"):
            with self.subTest(interference=interference):
                self.page.write_bytes(b"old")
                apply = self.files._apply

                def sabotage(entry, scratch):
                    if entry.target != self.index:
                        apply(entry, scratch)
                        return
                    if interference == "replacement":
                        replacement = self.page.with_suffix(".replacement")
                        replacement.write_bytes(b"updated")
                        os.utime(replacement, ns=(self.page.stat().st_atime_ns, self.page.stat().st_mtime_ns))
                        os.replace(replacement, self.page)
                    else:
                        target, name = next(iter(scratch))
                        (target.parent / name).write_bytes(b"tampered")
                    raise SyncError("index_injected")

                with patch.object(self.files, "_apply", side_effect=sabotage):
                    with self.assertRaisesRegex(SyncError, "rollback_failed"):
                        self.publish({self.page: b"updated", self.index: b"index"}, {self.page: b"old"})
                self.assertEqual(self.page.read_bytes(), b"updated")
                self.assertTrue(list(self.page.parent.glob(".notion-vault-*.tmp")))

    def test_cleanup_failure_after_commit(self):
        self.page.write_bytes(b"old")
        with patch.object(self.files, "_clean", side_effect=OSError):
            with self.assertRaisesRegex(SyncError, "written_cleanup_failed"):
                self.publish({self.page: b"new"}, {self.page: b"old"})
        self.assertEqual(self.page.read_bytes(), b"new")
        self.assertTrue(list(self.page.parent.glob(".notion-vault-*.tmp")))

    def test_link_ancestor_and_mount_identity_rejection(self):
        outside = self.root / "outside"
        outside.mkdir()
        marker = outside / "marker"
        marker.write_bytes(b"keep")
        self.page.symlink_to(marker)
        with self.assertRaises((OSError, SyncError)):
            self.publish({self.page: b"new"})
        self.page.unlink()
        os.link(marker, self.page)
        with self.assertRaisesRegex(SyncError, "unsafe_output_path"):
            self.publish({self.page: b"new"})
        self.page.unlink()
        self.page.parent.rmdir()
        self.page.parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaises((OSError, SyncError)):
            self.publish({self.page: b"new"})
        self.page.parent.unlink()
        self.page.parent.mkdir()
        # Even when st_dev has not changed, another mount ID is refused.
        with patch("src.linux_file_operations._mount", return_value=self.files.mount + 1):
            with self.assertRaisesRegex(SyncError, "linux_mount_boundary"):
                self.publish({self.page: b"new"})
        self.assertEqual(marker.read_bytes(), b"keep")

    def test_unavailable_noreplace_and_short_deadline(self):
        with patch.object(self.files, "rename", return_value=-1):
            with self.assertRaisesRegex(SyncError, "linux_noreplace_unavailable"):
                self.publish({self.page: b"new"})
        with self.assertRaisesRegex(SyncError, "deadline"):
            self.publish({self.page: b"new"}, deadline=Deadline(2))
        self.assertFalse(self.page.exists())

    def test_open_root_traverses_root_owned_0711_ancestor(self):
        ancestor = SESSION.root.parent
        self.assertEqual(ancestor.stat().st_uid, 0)
        self.assertEqual(stat.S_IMODE(ancestor.stat().st_mode), 0o711)
        with self.assertRaises(PermissionError):
            os.listdir(ancestor)
        fd = LinuxFiles._open_root(self.root)
        try:
            self.assertIn("vaults", os.listdir(fd))
        finally:
            os.close(fd)

    def test_open_root_rejects_missing_o_path(self):
        with patch("src.linux_file_operations.os", wraps=os) as platform_os:
            del platform_os.O_PATH
            with self.assertRaisesRegex(SyncError, "linux_opath_unavailable"):
                LinuxFiles._open_root(self.root)

    def test_staging_failures_remove_only_unchanged_same_run_scratch(self):
        self.page.write_bytes(b"old")
        initial = self.page.stat().st_mtime_ns
        write, fdopen, fsync = os.write, os.fdopen, os.fsync

        for phase in ("creation", "partial_write", "flush", "fsync", "verification"):
            with self.subTest(phase=phase):
                calls = 0

                def short_write(fd, data):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        return write(fd, data[:1])
                    raise OSError("partial_write")

                @contextlib.contextmanager
                def fail_flush(fd, *args, **kwargs):
                    with fdopen(fd, *args, **kwargs) as file:
                        if kwargs.get("buffering") == 0:
                            wrapper = Mock(wraps=file)
                            wrapper.flush.side_effect = OSError("flush")
                            yield wrapper
                        else:
                            yield file

                def fail_fsync(fd):
                    if stat.S_ISREG(os.fstat(fd).st_mode):
                        raise OSError("fsync")
                    fsync(fd)

                inspect = self.files.inspect

                @contextlib.contextmanager
                def fail_verification(fd, name):
                    nonlocal calls
                    with inspect(fd, name) as receipt:
                        if name.endswith(".tmp") and calls == 0:
                            calls += 1
                            raise SyncError("staging_integrity")
                        yield receipt

                patches = {
                    "creation": patch.object(self.files, "_fill_scratch", side_effect=OSError("creation")),
                    "partial_write": patch("src.linux_file_operations.os.write", side_effect=short_write),
                    "flush": patch("src.linux_file_operations.os.fdopen", side_effect=fail_flush),
                    "fsync": patch("src.linux_file_operations.os.fsync", side_effect=fail_fsync),
                    "verification": patch.object(self.files, "inspect", side_effect=fail_verification),
                }
                with patches[phase], self.assertRaises((OSError, SyncError)) as error:
                    self.publish({self.new: b"new page", self.page: b"changed"}, {self.page: b"old"})
                self.assertNotEqual(str(error.exception), "rollback_cleanup_failed")
                self.assertEqual((self.page.read_bytes(), self.page.stat().st_mtime_ns), (b"old", initial))
                self.assertFalse(self.new.exists())
                self.assertEqual(list(self.page.parent.glob(".notion-vault-*.tmp")), [])

    def test_uncertain_or_replaced_scratch_is_retained_and_reports_failure(self):
        self.page.write_bytes(b"old")
        old_mtime = self.page.stat().st_mtime_ns
        for interference in ("replacement", "edit", "unidentified"):
            with self.subTest(interference=interference):
                def fail_after_creation(item, data, mtime):
                    scratch = next(self.page.parent.glob(".notion-vault-*.tmp"))
                    if interference == "replacement":
                        replacement = scratch.with_suffix(".other")
                        replacement.write_bytes(b"")
                        os.replace(replacement, scratch)
                    else:
                        scratch.write_bytes(b"foreign change")
                    raise OSError("after creation")

                patcher = (patch.object(self.files, "_record_scratch", side_effect=OSError("identity"))
                           if interference == "unidentified"
                           else patch.object(self.files, "_fill_scratch", side_effect=fail_after_creation))
                with patcher, self.assertRaisesRegex(SyncError, "rollback_cleanup_failed"):
                    self.publish({self.new: b"new page"})
                leftovers = list(self.page.parent.glob(".notion-vault-*.tmp"))
                self.assertEqual(len(leftovers), 1)
                self.assertEqual(leftovers[0].read_bytes(), b"foreign change" if interference == "edit" else b"")
                self.assertEqual((self.page.read_bytes(), self.page.stat().st_mtime_ns), (b"old", old_mtime))
                self.assertFalse(self.new.exists())
                leftovers[0].unlink()  # Remove only this scenario's synthetic trial file.

    def test_linux_publisher_refuses_unmanaged_target(self):
        manual = self.page.with_name("manual.md")
        manual.write_bytes(b"untouched")
        with self.assertRaisesRegex(SyncError, "unsafe_output_path"):
            self.publish({manual: b"new"}, {manual: b"untouched"})
        self.assertEqual(manual.read_bytes(), b"untouched")
