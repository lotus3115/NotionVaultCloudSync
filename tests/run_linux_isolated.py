"""Run synthetic tests in a private workspace under an unused Linux UID."""

import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRIAL_DIRECTORIES = ("src", "config", "tests", "tests/fixtures", "docs")
TRIAL_FILES = (
    "tests/run_linux_isolated.py",
    "config/projects.json", "config/sync_settings.json",
    "tests/fixtures/page.json", "tests/fixtures/projects.json",
    "tests/fixtures/p2_tree.json", "tests/fixtures/p2_projects.json",
    "docs/05_P4_sync.yml.example",
)


def unused(uid: int) -> None:
    if uid < 1 or uid >= 2**31:
        raise SystemExit("Select two unused non-root UIDs")
    for status in Path("/proc").glob("[0-9]*/status"):
        try:
            lines = status.read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            if line.startswith("Uid:") and uid in map(int, line.split()[1:]):
                raise SystemExit("Selected UID already has a process")


def drop(uid: int) -> None:
    os.setgroups([])
    os.setresgid(uid, uid, uid)
    os.setresuid(uid, uid, uid)
    os.umask(0o077)


def wait(pid: int) -> int:
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


def fork_single_threaded() -> int:
    if threading.active_count() != 1 or len(list(Path("/proc/self/task").iterdir())) != 1:
        raise SystemExit("The Linux fixture supervisor must be single-threaded before fork")
    return os.fork()


def interrupt_p3(session, workspace: Path) -> bool:
    from unittest.mock import patch

    from src.linux_file_operations import LinuxFiles
    from src.main import main as sync

    trial = workspace / "p3-crash"
    trial.mkdir(mode=0o700)
    fixture = session.fixture_child(trial)
    apply = LinuxFiles._apply

    def stop_after_prepared(files, entry, scratch):
        apply(files, entry, scratch)
        if entry.target == trial / "state/pending_batch.json":
            os._exit(37)

    try:
        with patch.object(LinuxFiles, "_apply", stop_after_prepared):
            sync(["--incremental", "--all-projects", "--projects", "tests/fixtures/p2_projects.json",
                  "--settings", "config/sync_settings.json", "--tree-fixture", "tests/fixtures/p2_tree.json"],
                 repo_root=trial, linux_fixture=fixture)
    finally:
        fixture.close()
    return False


def run_suite(session, workspace: Path, git_executable: Path | None = None) -> bool:
    import test_linux_file_operations

    test_linux_file_operations.SESSION = session
    if git_executable is not None:
        os.environ["P4B_RUN_LOCAL_GIT"] = "1"
        os.environ["P4B_GIT_EXECUTABLE"] = str(git_executable)
    suite = unittest.defaultTestLoader.discover(str(workspace / "tests"))
    return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


def isolated_worker(workspace: Path, worker: int, entrypoint, git_executable: Path | None = None) -> int:
    info = workspace.stat()
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with sender, receiver:
        child = fork_single_threaded()
        if child == 0:
            sender.close()
            drop(worker)
            try:
                os.environ.clear()
                os.environ["TMPDIR"] = str(workspace)
                if git_executable is not None:
                    os.environ["P4B_RUN_LOCAL_GIT"] = "1"
                    os.environ["P4B_GIT_EXECUTABLE"] = str(git_executable)
                os.chdir(workspace)
                sys.path[:0] = [str(workspace), str(workspace / "tests")]
                from src.errors import SyncError
                from src.linux_file_operations import LinuxFiles
                try:
                    session = LinuxFiles(workspace, receiver)
                except SyncError as error:
                    print(f"Isolated worker initialization failed: {error}", file=sys.stderr, flush=True)
                    os._exit(1)
                try:
                    success = entrypoint(session, workspace)
                finally:
                    session.close()
            except BaseException as error:
                print(f"Isolated worker stopped: {type(error).__name__}", file=sys.stderr, flush=True)
                os._exit(1)
            os._exit(0 if success else 1)
        receiver.close()
        sender.sendall(json.dumps(["p21-synthetic-v1", child, worker, str(workspace),
                                   info.st_dev, info.st_ino]).encode("utf-8"))
        return wait(child)


def run(workspace: Path, worker: int, other: int, git_executable: Path | None = None) -> int:
    outsider = fork_single_threaded()
    if outsider == 0:
        drop(other)
        try:
            fd = os.open(workspace / "foreign", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except PermissionError:
            os._exit(0)
        os.close(fd)
        os._exit(1)
    if wait(outsider):
        raise SystemExit("Distinct UID could write to the private workspace")
    print("Distinct UID write denied", flush=True)
    if isolated_worker(workspace, worker, interrupt_p3) != 37:
        raise SystemExit("Isolated P3 worker did not reach the prepared interruption boundary")
    return isolated_worker(workspace, worker, run_suite, git_executable)


def main() -> int:
    if sys.platform != "linux" or sys.version_info[:2] != (3, 13) or os.geteuid() != 0:
        raise SystemExit("Run with Python 3.13 as the authorized Linux supervisor")
    if len(sys.argv) == 3:
        worker, other = map(int, sys.argv[1:])
        git_executable = None
    elif len(sys.argv) == 5 and sys.argv[3] == "--git-integration":
        worker, other = map(int, sys.argv[1:3])
        git_executable = Path(sys.argv[4])
        try:
            info = git_executable.lstat()
        except OSError:
            raise SystemExit("Explicit local Git executable is unavailable") from None
        if (not git_executable.is_absolute() or not stat.S_ISREG(info.st_mode)
                or not info.st_mode & 0o111 or git_executable.resolve(strict=True) != git_executable):
            raise SystemExit("Explicit local Git executable must be an absolute regular executable")
    else:
        raise SystemExit("Use UID UID [--git-integration /absolute/path/to/git]")
    if worker == other:
        raise SystemExit("The two UIDs must differ")
    unused(worker)
    unused(other)
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="notion-p21-") as temporary:
        container = Path(temporary).resolve()
        container.chmod(0o711)
        workspace = container / "fixture"
        workspace.mkdir(mode=0o700)
        for name in TRIAL_DIRECTORIES:
            if not stat.S_ISDIR((ROOT / name).lstat().st_mode):
                raise SystemExit("Trial input directory is not a regular directory")
            (workspace / name).mkdir()
        files = [*ROOT.glob("src/*.py"), *ROOT.glob("tests/test_*.py")]
        files.extend(ROOT / name for name in TRIAL_FILES)
        for source in files:
            if not stat.S_ISREG(source.lstat().st_mode):
                raise SystemExit("Trial input is not a regular file")
            shutil.copyfile(source, workspace / source.relative_to(ROOT), follow_symlinks=False)
        for path in (*workspace.rglob("*"), workspace):
            os.chown(path, worker, worker)
        return run(workspace, worker, other, git_executable)


if __name__ == "__main__":
    raise SystemExit(main())
