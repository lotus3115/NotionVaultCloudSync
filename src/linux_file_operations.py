"""File operations for the supervised, synthetic-fixture Linux test worker."""

import ctypes
import hashlib
import json
import os
import socket
import stat
import struct
import sys
import secrets
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .batch_publish import validate_targets
from .errors import SyncError
from .validator import Deadline, json_object, validate_output_path


@dataclass(frozen=True)
class Identity:
    device: int
    inode: int
    links: int
    size: int
    modified: int
    changed: int
    digest: bytes


@dataclass
class Staged:
    target: Path
    new: str
    original: Identity | None
    backup: str | None = None
    applied: Identity | None = None
    moved: bool = False


@dataclass
class Scratch:
    descriptor: int
    receipt: Identity | None = None


def _mount(fd: int) -> int:
    try:
        for line in Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="ascii").splitlines():
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    raise SyncError("linux_mount_unknown")


def _metadata(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def legacy_workspace_lock(root: Path):
    import fcntl

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError("linux_output_busy") from None
        yield
    finally:
        os.close(fd)


class LinuxFiles:
    def __init__(self, root: Path, authority: socket.socket) -> None:
        if sys.platform != "linux" or os.getuid() == 0 or os.getresuid() != (os.getuid(),) * 3:
            raise SyncError("linux_isolation_required")
        try:
            peer = authority.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            pid, uid, _ = struct.unpack("3i", peer)
            if uid != 0 or pid != os.getppid() or os.getgroups():
                raise SyncError("linux_isolation_required")
            self.supervisor = pid
            self._locked = False
            authority.settimeout(2)
            message = json.loads(authority.recv(4096))
            self.root = root
            self.root_fd = self._open_root(root)
            try:
                info = os.fstat(self.root_fd)
                if message != ["p21-synthetic-v1", os.getpid(), os.getuid(), str(root), info.st_dev, info.st_ino]:
                    raise SyncError("linux_isolation_required")
                if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                    raise SyncError("linux_isolation_required")
                self.mount = _mount(self.root_fd)
                mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
                records = [line.split(" - ", 1)[1].split()[0] for line in mounts.splitlines()
                           if line.split(" ", 1)[0] == str(self.mount) and " - " in line]
                if records not in (["ext4"], ["xfs"], ["tmpfs"], ["overlay"]):
                    raise SyncError("linux_filesystem_unsupported")
                if not hasattr(os, "memfd_create"):
                    raise SyncError("linux_filesystem_unsupported")
                rename = ctypes.CDLL(None, use_errno=True).renameat2
                rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
                rename.restype = ctypes.c_int
                self.rename = rename
            except BaseException:
                os.close(self.root_fd)
                raise
        except (AttributeError, OSError, ValueError):
            raise SyncError("linux_isolation_required") from None

    @staticmethod
    def _open_root(root: Path) -> int:
        if not root.is_absolute() or ".." in root.parts:
            raise SyncError("unsafe_output_path")
        if not hasattr(os, "O_PATH"):
            raise SyncError("linux_opath_unavailable")
        directory = os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open("/", os.O_PATH | directory)
        try:
            parts = root.parts[1:] or (".",)
            for position, name in enumerate(parts, start=1):
                access = os.O_RDONLY if position == len(parts) else os.O_PATH
                child = os.open(name, access | directory, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    def close(self) -> None:
        os.close(self.root_fd)

    def fixture_child(self, root: Path) -> "LinuxFiles":
        if root.parent != self.root:
            raise SyncError("linux_isolation_required")
        with self.parent(root / "placeholder") as (fd, _):
            if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
                raise SyncError("linux_isolation_required")
            child = object.__new__(LinuxFiles)
            child.root = root
            child.root_fd = os.dup(fd)
            child.mount = self.mount
            child.rename = self.rename
            child.supervisor = self.supervisor
            child._locked = False
            return child

    @contextmanager
    def locked(self, deadline: Deadline):
        import fcntl

        deadline.remaining()
        if self._locked or os.getppid() != self.supervisor:
            raise SyncError("linux_isolation_required")
        self._validate_fd(self.root_fd)
        if stat.S_IMODE(os.fstat(self.root_fd).st_mode) != 0o700:
            raise SyncError("linux_isolation_required")
        try:
            fcntl.flock(self.root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncError("linux_output_busy") from None
        try:
            self._locked = True
            yield
        finally:
            self._locked = False
            fcntl.flock(self.root_fd, fcntl.LOCK_UN)

    def _validate_fd(self, fd: int) -> None:
        info = os.fstat(fd)
        if _mount(fd) != self.mount:
            raise SyncError("linux_mount_boundary")
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise SyncError("linux_isolation_required")

    @contextmanager
    def parent(self, target: Path, *, create: bool = False):
        validate_output_path(self.root, target)
        parts = target.relative_to(self.root).parts
        fd = os.dup(self.root_fd)
        try:
            self._validate_fd(fd)
            for name in parts[:-1]:
                self._case(fd, name)
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                try:
                    child = os.open(name, flags, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(name, 0o700, dir_fd=fd)
                    child = os.open(name, flags, dir_fd=fd)
                os.close(fd)
                fd = child
                self._validate_fd(fd)
            self._case(fd, parts[-1])
            yield fd, parts[-1]
        finally:
            os.close(fd)

    @staticmethod
    def _case(fd: int, name: str) -> None:
        if any(other != name and other.casefold() == name.casefold() for other in os.listdir(fd)):
            raise SyncError("output_case_collision")

    @contextmanager
    def inspect(self, fd: int, name: str):
        opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            yield self._identify(opened)
        finally:
            os.close(opened)

    def _identify(self, opened: int) -> Identity:
        self._validate_fd(opened)
        before = os.fstat(opened)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or not before.st_ino:
            raise SyncError("unsafe_output_path")
        if before.st_size > 5 * 1024 * 1024:
            raise SyncError("markdown_size")
        data = os.pread(opened, before.st_size + 1, 0)
        metadata = _metadata(before)
        if len(data) != before.st_size or _metadata(os.fstat(opened)) != metadata:
            raise SyncError("output_changed")
        return Identity(*metadata, hashlib.sha256(data).digest())

    def noreplace(self, fd: int, source: str, target: str) -> None:
        ctypes.set_errno(0)
        if self.rename(fd, os.fsencode(source), fd, os.fsencode(target), 1):
            import errno

            category = "output_changed" if ctypes.get_errno() == errno.EEXIST else "linux_noreplace_unavailable"
            raise SyncError(category)

    def preflight(self, deadline: Deadline, *, state: bool = False) -> None:
        """Inspect the paths the common inventory will read before it opens any."""
        self._validate_fd(self.root_fd)

        def scan(fd: int, level: int) -> None:
            names = os.listdir(fd)
            for name in names:
                deadline.remaining()
                if level == 0 and name != "vaults":
                    continue
                if level == 2 and name != "_NotionSync":
                    continue
                if level == 3 and name not in ("pages", "_Index.md"):
                    continue
                directory = level < 3 or (level == 3 and name == "pages")
                if directory:
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    child = os.open(name, flags, dir_fd=fd)
                    try:
                        self._validate_fd(child)
                        scan(child, level + 1)
                    finally:
                        os.close(child)
                else:
                    with self.inspect(fd, name):
                        pass
        scan(self.root_fd, 0)
        if state:
            from .batch_publish import STATE_NAMES

            try:
                with self.parent(self.root / "state" / "page_index.json") as (fd, _):
                    for name in os.listdir(fd):
                        if name not in STATE_NAMES:
                            raise SyncError("recovery_required")
                        with self.inspect(fd, name):
                            pass
            except FileNotFoundError:
                pass

    @staticmethod
    def _enough(deadline: Deadline) -> None:
        # Stop initiating changes near the deadline and leave time for recovery.
        if deadline.remaining() <= 5:
            raise SyncError("deadline")

    def _probe_noreplace(self) -> None:
        names = [".notion-vault-probe-" + secrets.token_hex(16) for _ in range(3)]
        created: set[str] = set()
        try:
            for name in names[:2]:
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=self.root_fd)
                created.add(name)
                os.close(fd)
            try:
                LinuxFiles.noreplace(self, self.root_fd, names[0], names[1])
            except SyncError as error:
                if str(error) != "output_changed":
                    raise
            else:
                raise SyncError("linux_noreplace_unavailable")
            LinuxFiles.noreplace(self, self.root_fd, names[0], names[2])
            created.remove(names[0])
            created.add(names[2])
        finally:
            for name in created:
                try:
                    os.unlink(name, dir_fd=self.root_fd)
                except FileNotFoundError:
                    pass

    def _write(
        self, fd: int, data: bytes, scratch: dict[tuple[Path, str], Scratch], held: ExitStack, target: Path,
        mtime: int | None = None,
    ) -> str:
        with os.fdopen(os.memfd_create("notion-vault-stage"), "w+b") as staged:
            staged.write(data)
            staged.seek(0)
            verified = staged.read(len(data) + 1)
            if hashlib.sha256(verified).digest() != hashlib.sha256(data).digest():
                raise SyncError("staging_integrity")
        name = ".notion-vault-" + secrets.token_hex(16) + ".tmp"
        opened = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        item = Scratch(opened)
        scratch[target, name] = item
        held.callback(os.close, opened)
        self._record_scratch(item, b"")
        self._fill_scratch(item, verified, mtime)
        with self.inspect(fd, name) as receipt:
            if receipt != item.receipt:
                raise SyncError("staging_integrity")
        return name

    def _record_scratch(self, item: Scratch, expected: bytes, mtime: int | None = None) -> None:
        receipt = self._identify(item.descriptor)
        if (receipt.size != len(expected) or receipt.digest != hashlib.sha256(expected).digest()
                or (mtime is not None and receipt.modified != mtime)):
            raise SyncError("staging_integrity")
        item.receipt = receipt

    def _fill_scratch(self, item: Scratch, data: bytes, mtime: int | None) -> None:
        offset = 0
        while offset < len(data):
            count = os.write(item.descriptor, memoryview(data)[offset:])
            if count <= 0:
                raise SyncError("staging_write")
            offset += count
            self._record_scratch(item, data[:offset])
        with os.fdopen(os.dup(item.descriptor), "wb", buffering=0) as file:
            file.flush()
            if mtime is not None:
                if self._identify(item.descriptor) != item.receipt:
                    raise SyncError("staging_integrity")
                os.utime(item.descriptor, ns=(mtime, mtime))
                self._record_scratch(item, data, mtime)
            os.fsync(file.fileno())

    def _apply(self, entry: Staged, scratch: dict[tuple[Path, str], Scratch]) -> None:
        with self.parent(entry.target) as (fd, name):
            with self.inspect(fd, entry.new) as staged:
                if staged != scratch[entry.target, entry.new].receipt:
                    raise SyncError("staging_integrity")
                if entry.original is None:
                    self.noreplace(fd, entry.new, name)
                else:
                    with self.inspect(fd, name) as existing:
                        if existing != entry.original:
                            raise SyncError("output_changed")
                        os.replace(entry.new, name, src_dir_fd=fd, dst_dir_fd=fd)
                entry.moved = True
                del scratch[entry.target, entry.new]
                with self.inspect(fd, name) as applied:
                    if (applied.device, applied.inode, applied.digest, applied.modified) != (
                            staged.device, staged.inode, staged.digest, staged.modified):
                        raise SyncError("output_changed")
                    # ctime can change on rename. Use the identity observed at the destination.
                    entry.applied = applied
                os.fsync(fd)

    def _restore(self, entry: Staged, scratch: dict[tuple[Path, str], Scratch]) -> Identity | None:
        with self.parent(entry.target) as (fd, name):
            with self.inspect(fd, name) as observed:
                if entry.applied is None or observed != entry.applied:
                    raise SyncError("rollback_conflict")
                if entry.original is None:
                    os.unlink(name, dir_fd=fd)
                else:
                    if entry.backup is None:
                        raise SyncError("rollback_integrity")
                    with self.inspect(fd, entry.backup) as backup:
                        if backup != scratch[entry.target, entry.backup].receipt:
                            raise SyncError("rollback_integrity")
                        os.replace(entry.backup, name, src_dir_fd=fd, dst_dir_fd=fd)
                    del scratch[entry.target, entry.backup]
                os.fsync(fd)
                if entry.backup is not None:
                    with self.inspect(fd, name) as restored:
                        if (restored.device, restored.inode, restored.digest, restored.modified) != (
                                backup.device, backup.inode, backup.digest, backup.modified):
                            raise SyncError("rollback_conflict")
                        return restored
        return None

    def _clean(self, scratch: dict[tuple[Path, str], Scratch]) -> None:
        failed = False
        for (target, name), item in list(scratch.items()):
            try:
                self._remove_scratch(target, name, item)
            except (OSError, SyncError):
                failed = True
            else:
                del scratch[target, name]
        if failed:
            raise SyncError("scratch_conflict")

    def _remove_scratch(self, target: Path, name: str, item: Scratch) -> None:
        with self.parent(target) as (fd, _):
            with self.inspect(fd, name) as observed:
                if item.receipt is None or observed != item.receipt or self._identify(item.descriptor) != item.receipt:
                    raise SyncError("scratch_conflict")
                os.unlink(name, dir_fd=fd)
            os.fsync(fd)

    def publish(self, changes: dict[Path, bytes], current: dict[Path, bytes], deadline: Deadline,
                *, intent=None, verify=None, recover=False) -> None:
        if not self._locked:
            raise SyncError("linux_isolation_required")
        sidecar = self.root / "state" / "pending_batch.json"
        if recover and (set(changes) != {sidecar} or intent is not None or sidecar not in current):
            raise SyncError("unsafe_output_path")
        validate_targets(self.root, changes, state=intent is not None or recover)
        self._enough(deadline)
        self._probe_noreplace()
        with ExitStack() as held:
            self._publish(changes, current, deadline, held, intent=intent, verify=verify)

    def _publish(
        self, changes: dict[Path, bytes], current: dict[Path, bytes], deadline: Deadline, held: ExitStack,
        *, intent=None, verify=None,
    ) -> None:
        scratch: dict[tuple[Path, str], Scratch] = {}
        entries: list[Staged] = []
        def stage(target, data, previous):
            self._enough(deadline)
            with self.parent(target, create=True) as (fd, name):
                original = backup = None
                if previous is not None:
                    with self.inspect(fd, name) as original:
                        if original.digest != hashlib.sha256(previous).digest():
                            raise SyncError("output_changed")
                        backup = self._write(fd, previous, scratch, held, target, original.modified)
                return Staged(target, self._write(fd, data, scratch, held, target), original, backup)

        def check(entry):
            self._enough(deadline)
            with self.parent(entry.target) as (fd, name):
                with self.inspect(fd, name) as observed:
                    if observed != entry.applied:
                        raise SyncError("output_changed")

        sidecar = self.root / "state" / "pending_batch.json"
        try:
            if intent is not None and sidecar in changes:
                raise SyncError("unsafe_output_path")
            payload = [stage(target, data, current.get(target)) for target, data in changes.items()]
            if intent is not None:
                ledger = json_object(intent[0], "state_schema")
                for entry in payload:
                    row = ledger["files"][entry.target.relative_to(self.root).as_posix()]
                    old = entry.original
                    if row["identity"] != (None if old is None else [
                        old.device, old.inode, old.links, old.size, old.modified, old.changed,
                    ]):
                        raise SyncError("output_changed")
                first = stage(sidecar, intent[0], current.get(sidecar))
                entries.append(first)
                self._apply(first, scratch)
                check(first)
            entries.extend(payload)
            for entry in payload:
                self._enough(deadline)
                self._apply(entry, scratch)
            for entry in payload:
                check(entry)
            if verify is not None:
                verify(frozenset(target.parent / name for target, name in scratch),
                       intent[0] if intent is not None else None)
            if intent is not None:
                final = stage(sidecar, intent[1], intent[0])
                entries.append(final)
                self._apply(final, scratch)
                check(final)
        except (OSError, SyncError):
            failed = False
            restored_intent = None
            for entry in reversed(entries):
                if entry.moved:
                    try:
                        if intent is not None and entry is entries[0] and restored_intent is not None:
                            entry.applied = restored_intent
                        restored = self._restore(entry, scratch)
                        if intent is not None and entry.target == sidecar and entry is not entries[0]:
                            restored_intent = restored
                    except (OSError, SyncError):
                        failed = True
            if failed:
                # Keep any remaining recovery files on disk untouched.
                raise SyncError("rollback_failed") from None
            try:
                self._clean(scratch)
            except (OSError, SyncError):
                raise SyncError("rollback_cleanup_failed") from None
            raise
        # All destinations passed final verification. Cleanup errors cannot
        # trigger rollback after earlier backups might already be discarded.
        try:
            self._clean(scratch)
        except (OSError, SyncError):
            raise SyncError("written_cleanup_failed") from None
