"""Windows guarded replacement via the local transactional filesystem."""

import ctypes as ct
import os
import hashlib
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as wt
from pathlib import Path

from .errors import SyncError
from .validator import checked_entry

_INVALID = ct.c_void_p(-1).value


@contextmanager
def workspace_lock(root: Path):
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    create = _bind(kernel, "CreateMutexW", wt.HANDLE, wt.LPVOID, wt.BOOL, wt.LPCWSTR)
    wait = _bind(kernel, "WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
    release = _bind(kernel, "ReleaseMutex", wt.BOOL, wt.HANDLE)
    close = _bind(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
    canonical = os.path.normcase(str(root.resolve(strict=True)))
    lock = create(None, False, "Global\\NotionVaultCloudSync-" + hashlib.sha256(canonical.encode()).hexdigest())
    if not lock:
        raise SyncError("output_lock")
    try:
        acquired = wait(lock, 0)
        if acquired not in (0, 128):
            raise SyncError("output_busy")
        try:
            yield
        finally:
            release(lock)
    finally:
        close(lock)


def _bind(library, name, result, *arguments):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments
    return function


class WindowsFiles:
    def __init__(self) -> None:
        if os.name != "nt":
            raise SyncError("transaction_unavailable")
        try:
            kernel = ct.WinDLL("kernel32", use_last_error=True)
            manager = ct.WinDLL("KtmW32", use_last_error=True)
            handle, dword, pointer, string = wt.HANDLE, wt.DWORD, wt.LPVOID, wt.LPCWSTR
            self.close = _bind(kernel, "CloseHandle", wt.BOOL, handle)
            self.set_file_time = _bind(kernel, "SetFileTime", wt.BOOL, handle, pointer, pointer, pointer)
            self.open_directory = _bind(kernel, "CreateFileW", handle, string, dword, dword,
                                        pointer, dword, dword, handle)
            self.begin = _bind(manager, "CreateTransaction", handle, pointer, pointer, dword,
                               dword, dword, dword, string)
            self.commit = _bind(manager, "CommitTransaction", wt.BOOL, handle)
            self.rollback = _bind(manager, "RollbackTransaction", wt.BOOL, handle)
            self.open_file = _bind(kernel, "CreateFileTransactedW", handle, string, dword, dword,
                                   pointer, dword, dword, handle, handle, pointer, pointer)
            self.move_file = _bind(kernel, "MoveFileTransactedW", wt.BOOL, string, string,
                                   pointer, pointer, dword, handle)
            self.delete_file = _bind(kernel, "DeleteFileTransactedW", wt.BOOL, string, handle)
        except (AttributeError, OSError):
            raise SyncError("transaction_unavailable") from None

    @contextmanager
    def transaction(self):
        handle = self.begin(None, None, 0, 0, 0, 0, None)
        if handle == _INVALID:
            raise SyncError("transaction_unavailable")
        try:
            yield handle
            if not self.commit(handle):
                raise SyncError("transaction_commit")
        except BaseException:
            if not self.rollback(handle):
                raise SyncError("transaction_rollback") from None
            raise
        finally:
            self.close(handle)

    @contextmanager
    def lock_directories(self, path: Path):
        # Prevent ancestor renames and open reparse entries themselves.
        with ExitStack() as stack:
            for directory in (*reversed(path.parents), path):
                opened = self.open_directory(str(directory), 0x80, 1, None, 3, 0x02200000, None)
                if opened == _INVALID:
                    raise SyncError("output_lock")
                stack.callback(self.close, opened)
                if checked_entry(directory, directory=True) is None:
                    raise SyncError("unsafe_output_path")
            yield

    @contextmanager
    def claim(self, transaction, path: Path):
        import msvcrt

        opened = self.open_file(str(path), 0xC0000000, 7, None, 3, 0x00200000, None,
                                transaction, None, None)
        if opened == _INVALID:
            raise SyncError("output_lock")
        try:
            descriptor = msvcrt.open_osfhandle(opened, os.O_BINARY)
        except OSError:
            self.close(opened)
            raise SyncError("output_lock") from None
        with os.fdopen(descriptor, "rb") as file:
            yield file

    def move(self, transaction, source: Path, target: Path, *, replace: bool) -> None:
        if not self.move_file(str(source), str(target), None, None, int(replace), transaction):
            raise SyncError("output_replace")

    def delete(self, transaction, target: Path) -> None:
        if not self.delete_file(str(target), transaction):
            raise SyncError("output_remove")

    def set_mtime(self, descriptor: int, timestamp: int) -> None:
        import msvcrt

        ticks = timestamp // 100 + 116_444_736_000_000_000
        value = wt.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
        if not self.set_file_time(msvcrt.get_osfhandle(descriptor), None, None, ct.byref(value)):
            raise SyncError("staging_mtime")
