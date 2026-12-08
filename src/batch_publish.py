import hashlib
import os
import stat
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from collections.abc import Callable

from .errors import SyncError
from .sync_engine import _PAGE_NAME, _digest, _write_synced
from .validator import Deadline, checked_entry, project_key, validate_anchor, validate_output_path
from .windows_file_transaction import WindowsFiles


@dataclass(frozen=True)
class Identity:
    device: int
    inode: int
    size: int
    modified: int
    created: int
    digest: bytes


def _identity(file: BinaryIO) -> Identity:
    start = os.fstat(file.fileno())
    if (not stat.S_ISREG(start.st_mode) or not start.st_ino or start.st_nlink != 1
            or getattr(start, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise SyncError("unsafe_output_path")
    if start.st_size > 5 * 1024 * 1024:
        raise SyncError("markdown_size")
    contents = file.read(start.st_size + 1)
    if len(contents) != start.st_size:
        raise SyncError("output_changed")
    digest = hashlib.sha256(contents).digest()
    end = os.fstat(file.fileno())
    if (start.st_size, start.st_mtime_ns, start.st_nlink) != (end.st_size, end.st_mtime_ns, end.st_nlink):
        raise SyncError("output_changed")
    return Identity(start.st_dev, start.st_ino, start.st_size, start.st_mtime_ns,
                    start.st_birthtime_ns, digest)


@dataclass(frozen=True)
class Staged:
    target: Path
    new: Path
    new_digest: bytes
    new_identifier: tuple[int, int]
    old: Path | None
    old_identity: Identity | None
    backup_identity: Identity | None


def _cleanup_scratch(files: WindowsFiles, path: Path, identifier: tuple[int, int]) -> None:
    with files.lock_directories(path.parent):
        if checked_entry(path, directory=False) is None:
            return
        with files.transaction() as txn:
            with files.claim(txn, path) as file:
                info = os.fstat(file.fileno())
                if (info.st_dev, info.st_ino) != identifier or info.st_nlink != 1:
                    raise SyncError("scratch_conflict")
            files.delete(txn, path)


def _scratch(files: WindowsFiles, stack: ExitStack, target: Path, data: bytes,
             timestamp: int | None = None) -> tuple[Path, tuple[int, int]]:
    with tempfile.NamedTemporaryFile(mode="wb", prefix=".notion-vault-", suffix=".tmp",
                                     dir=target.parent, delete=False) as file:
        path = Path(file.name)
        info = os.fstat(file.fileno())
        identifier = info.st_dev, info.st_ino
        stack.callback(_cleanup_scratch, files, path, identifier)
        _write_synced(file, data)
        if timestamp is not None:
            files.set_mtime(file.fileno(), timestamp)
    return path, identifier


def _make_parents(files: WindowsFiles, root: Path, target: Path) -> None:
    validate_output_path(root, target)
    parent = root
    for name in target.parent.relative_to(root).parts:
        with files.lock_directories(parent):
            child = parent / name
            if checked_entry(child, directory=True) is None:
                child.mkdir()
            parent = child


def _stage(
    files: WindowsFiles, root: Path, changes: dict[Path, bytes], current: dict[Path, bytes],
    deadline: Deadline, scratch: ExitStack,
) -> list[Staged]:
    temp_root = Path(tempfile.gettempdir()).resolve(strict=True)
    validate_anchor(temp_root)
    if temp_root.is_relative_to(root):
        raise SyncError("unsafe_staging_path")
    staged = []
    with tempfile.TemporaryDirectory(prefix="notion-vault-", dir=temp_root) as directory:
        for number, (target, contents) in enumerate(changes.items()):
            deadline.remaining()
            validate_output_path(root, target)
            _make_parents(files, root, target)
            planned = Path(directory) / f"{number}.new"
            with planned.open("xb") as file:
                _write_synced(file, contents)
            new_digest = hashlib.sha256(contents).digest()
            if _digest(planned) != new_digest:
                raise SyncError("staging_integrity")
            with files.lock_directories(target.parent):
                validate_output_path(root, target)
                new, new_identifier = _scratch(files, scratch, target, planned.read_bytes())
            old = None
            identity = None
            backup_identity = None
            previous = current.get(target)
            if previous is not None:
                with target.open("rb") as file:
                    identity = _identity(file)
                backup = Path(directory) / f"{number}.old"
                with backup.open("xb") as file:
                    _write_synced(file, previous)
                if _digest(backup) != identity.digest:
                    raise SyncError("output_changed")
                with files.lock_directories(target.parent):
                    validate_output_path(root, target)
                    old, backup_identifier = _scratch(files, scratch, target, backup.read_bytes(), identity.modified)
                    with old.open("rb") as file:
                        backup_identity = _identity(file)
                    if ((backup_identity.device, backup_identity.inode) != backup_identifier
                            or backup_identity.digest != identity.digest
                            or backup_identity.modified != identity.modified):
                        raise SyncError("staging_integrity")
            staged.append(Staged(target, new, new_digest, new_identifier, old, identity, backup_identity))
    return staged


def _apply(files: WindowsFiles, root: Path, staged: Staged, deadline: Deadline) -> Identity:
    with files.lock_directories(staged.target.parent), files.transaction() as txn:
        validate_output_path(root, staged.target)
        if staged.old_identity is not None:
            with files.claim(txn, staged.target) as file:
                if _identity(file) != staged.old_identity:
                    raise SyncError("output_changed")
        elif checked_entry(staged.target, directory=False) is not None:
            raise SyncError("output_changed")
        with files.claim(txn, staged.new) as file:
            identity = _identity(file)
            if (identity.digest != staged.new_digest
                    or (identity.device, identity.inode) != staged.new_identifier):
                raise SyncError("staging_integrity")
        deadline.remaining()
        files.move(txn, staged.new, staged.target, replace=staged.old_identity is not None)
    return identity


def _restore(files: WindowsFiles, root: Path, staged: Staged, applied: Identity) -> Identity | None:
    with files.lock_directories(staged.target.parent), files.transaction() as txn:
        validate_output_path(root, staged.target)
        with files.claim(txn, staged.target) as file:
            if _identity(file) != applied:
                raise SyncError("rollback_conflict")
        if staged.old is None:
            files.delete(txn, staged.target)
            return
        if staged.old_identity is None:
            raise SyncError("rollback_integrity")
        with files.claim(txn, staged.old) as file:
            old = _identity(file)
            if old != staged.backup_identity or (old.digest, old.modified, old.size) != (
                    staged.old_identity.digest, staged.old_identity.modified, staged.old_identity.size):
                raise SyncError("rollback_integrity")
        files.move(txn, staged.old, staged.target, replace=True)
    return staged.backup_identity


def _check_backups(files: WindowsFiles, staged: list[Staged], *, discard: bool = False) -> None:
    backups = [entry for entry in staged if entry.old is not None]
    if not backups:
        return
    with ExitStack() as locks:
        for parent in sorted({entry.old.parent for entry in backups}):
            locks.enter_context(files.lock_directories(parent))
        with files.transaction() as txn:
            for entry in backups:
                with files.claim(txn, entry.old) as file:
                    if _identity(file) != entry.backup_identity:
                        raise SyncError("scratch_conflict")
                if discard:
                    files.delete(txn, entry.old)


STATE_NAMES = frozenset({"page_index.json", "sync_state.json", "pending_batch.json"})


def validate_targets(root: Path, changes: dict[Path, bytes], *, state: bool = False) -> None:
    for target in changes:
        validate_output_path(root, target)
        parts = target.relative_to(root).parts
        if state and len(parts) == 2 and parts[0] == "state" and parts[1] in STATE_NAMES:
            continue
        if (len(parts) not in (4, 5) or parts[0] != "vaults" or parts[2] != "_NotionSync"
                or (parts[3:] != ("_Index.md",) and (
                    len(parts) != 5 or parts[3] != "pages" or not _PAGE_NAME.fullmatch(parts[4])
                    or parts[4] != parts[4].lower()))):
            raise SyncError("unsafe_output_path")
        project_key(parts[1])


def publish(root: Path, changes: dict[Path, bytes], current: dict[Path, bytes], deadline: Deadline,
            *, intent: tuple[bytes, bytes] | None = None,
            verify: Callable[[frozenset[Path], bytes | None], None] | None = None, recover: bool = False) -> None:
    sidecar = root / "state" / "pending_batch.json"
    if recover and (set(changes) != {sidecar} or intent is not None or sidecar not in current):
        raise SyncError("unsafe_output_path")
    validate_targets(root, changes, state=intent is not None or recover)
    files = WindowsFiles()
    journal: list[tuple[Staged, Identity]] = []
    with ExitStack() as scratch:
        staged = _stage(files, root, changes, current, deadline, scratch)
        prepared = []
        if intent is not None:
            if sidecar in changes:
                raise SyncError("unsafe_output_path")
            from .state_manager import canonical, file_stamp
            from .validator import json_object

            ledger = json_object(intent[0], "state_schema")
            for entry in staged:
                row = ledger["files"][entry.target.relative_to(root).as_posix()]
                old = entry.old_identity
                if row["identity"] != (None if old is None else [
                    old.device, old.inode, 1, old.size, old.modified, old.created,
                ]):
                    raise SyncError("output_changed")
                info = checked_entry(entry.new, directory=False)
                if info is None or (info.st_dev, info.st_ino) != entry.new_identifier:
                    raise SyncError("staging_integrity")
                row["after_identity"] = file_stamp(info)
            intent = canonical(ledger), intent[1]
            prepared = _stage(files, root, {sidecar: intent[0]}, current, deadline, scratch)
        try:
            for entry in prepared:
                applied = _apply(files, root, entry, deadline)
                journal.append((entry, applied))
                _verify_applied(files, root, entry, applied)
            for entry in staged:
                if deadline.remaining() <= 5:
                    raise SyncError("deadline")
                journal.append((entry, _apply(files, root, entry, deadline)))
            for entry, applied in journal:
                if deadline.remaining() <= 5:
                    raise SyncError("deadline")
                _verify_applied(files, root, entry, applied)
            _check_backups(files, staged + prepared)
            if deadline.remaining() <= 5:
                raise SyncError("deadline")
            if verify is not None:
                verify(frozenset(entry.old for entry in staged + prepared if entry.old is not None),
                       intent[0] if intent is not None else None)
            if intent is not None:
                final = _stage(files, root, {sidecar: intent[1]}, {sidecar: intent[0]}, deadline, scratch)
                entered = final[0]
                applied = _apply(files, root, entered, deadline)
                journal.append((entered, applied))
                _verify_applied(files, root, entered, applied)
                staged.extend(final)
        except (OSError, SyncError):
            failed = False
            restored_intent = None
            for entry, applied in reversed(journal):
                try:
                    if entry in prepared and restored_intent is not None:
                        applied = restored_intent
                    restored = _restore(files, root, entry, applied)
                    if entry.target == sidecar and entry not in prepared:
                        restored_intent = restored
                except (OSError, SyncError):
                    failed = True
            if failed:
                scratch.pop_all()
                raise SyncError("rollback_failed") from None
            raise
        try:
            _check_backups(files, staged + prepared, discard=True)
            scratch.close()
        except (OSError, SyncError):
            scratch.pop_all()
            raise SyncError("written_cleanup_failed") from None


def _verify_applied(files: WindowsFiles, root: Path, entry: Staged, applied: Identity) -> None:
    with files.lock_directories(entry.target.parent), files.transaction() as txn:
        validate_output_path(root, entry.target)
        with files.claim(txn, entry.target) as file:
            if _identity(file) != applied:
                raise SyncError("output_changed")
