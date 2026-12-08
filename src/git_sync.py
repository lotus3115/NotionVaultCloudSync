"""Git path/status validation plus owner-approved local-only P4-B trial operations."""

from __future__ import annotations

import re
import os
import subprocess
import stat
import hashlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from collections.abc import Iterable
from pathlib import Path

from .batch_publish import STATE_NAMES
from .config import load_projects
from .errors import SyncError
from .validator import checked_entry, project_key, validate_anchor

_PAGE = re.compile(r"vaults/([a-z0-9][a-z0-9-]{0,63})/_NotionSync/pages/([0-9a-f]{32})\.md\Z")
_INDEX = re.compile(r"vaults/([a-z0-9][a-z0-9-]{0,63})/_NotionSync/_Index\.md\Z")
_STATE = {f"state/{name}" for name in STATE_NAMES}
_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
_PORCELAIN_STATUSES = {"??", "A ", "AM", "M ", " M", "MM", "D ", " D"}


@dataclass(frozen=True)
class StatusEntry:
    staged: str
    unstaged: str
    path: str


@dataclass(frozen=True)
class GitSnapshot:
    branch: str
    head: str
    remote_identity: str


@dataclass(frozen=True)
class IndexEntry:
    mode: str
    object_id: str
    stage: int
    path: str


def configured_enabled_projects(config_path) -> frozenset[str]:
    """Load and validate the active project inventory using the normal config contract."""
    try:
        projects = load_projects(config_path)
    except SyncError:
        raise ValueError("project_inventory_invalid") from None
    keys = frozenset(project.key for project in projects)
    if not keys:
        raise ValueError("project_inventory_invalid")
    return _project_keys(keys)


def _project_keys(projects: Iterable[str]) -> frozenset[str]:
    if isinstance(projects, (str, bytes)):
        raise ValueError("project_inventory_invalid")
    try:
        keys = tuple(projects)
    except TypeError:
        raise ValueError("project_inventory_invalid") from None
    if any(not isinstance(key, str) or project_key(key) != key for key in keys):
        raise ValueError("project_inventory_invalid")
    if len({key.casefold() for key in keys}) != len(keys):
        raise ValueError("project_inventory_collision")
    return frozenset(keys)


def validate_managed_path(path: str, project_config) -> bool:
    """Accept only canonical generated Markdown/index files or the fixed state set."""
    try:
        projects = configured_enabled_projects(project_config)
    except ValueError:
        return False
    return _validate_managed_path(path, projects)


def _validate_managed_path(path: str, projects: frozenset[str]) -> bool:
    if not isinstance(path, str) or not path or "\\" in path or path.startswith("/"):
        return False
    if "\x00" in path or any(part in ("", ".", "..") for part in path.split("/")):
        return False
    if path in _STATE:
        return True
    match = _PAGE.fullmatch(path) or _INDEX.fullmatch(path)
    if match is None:
        return False
    key = match.group(1)
    try:
        return project_key(key) == key and key in projects
    except SyncError:
        return False


def parse_porcelain_v1_z(data: bytes, project_config) -> tuple[StatusEntry, ...]:
    """Parse conservative `status --porcelain=v1 -z`; reject rename/copy/odd rows."""
    if not isinstance(data, bytes):
        raise ValueError("git_status_invalid")
    if data == b"":
        return ()
    if not data.endswith(b"\0"):
        raise ValueError("git_status_invalid")
    projects = configured_enabled_projects(project_config)
    fields = data[:-1].split(b"\0")
    entries: list[StatusEntry] = []
    seen: set[str] = set()
    for field in fields:
        if len(field) < 4 or field[2:3] != b" ":
            raise ValueError("git_status_invalid")
        try:
            status = field[:2].decode("ascii")
            path = field[3:].decode("utf-8", "strict")
        except UnicodeDecodeError:
            raise ValueError("git_status_invalid") from None
        if status not in _PORCELAIN_STATUSES:
            raise ValueError("git_status_denied")
        if not path or path in seen or not _validate_managed_path(path, projects):
            raise ValueError("git_path_denied")
        seen.add(path)
        entries.append(StatusEntry(status[0], status[1], path))
    return tuple(entries)


def validate_untracked_candidates(
    entries: tuple[StatusEntry, ...], expected_paths: set[str], project_config,
) -> tuple[str, ...]:
    """Allow only preplanned, unique, managed untracked files as add candidates."""
    projects = configured_enabled_projects(project_config)
    if not expected_paths or any(not _validate_managed_path(path, projects) for path in expected_paths):
        raise ValueError("git_plan_denied")
    if len({entry.path for entry in entries}) != len(entries):
        raise ValueError("git_status_duplicate")
    if any(entry.staged + entry.unstaged != "??" or entry.path not in expected_paths for entry in entries):
        raise ValueError("git_untracked_denied")
    if {entry.path for entry in entries} != expected_paths:
        raise ValueError("git_plan_mismatch")
    return tuple(sorted(expected_paths))


def validate_staged_plan(
    entries: tuple[StatusEntry, ...], expected_paths: set[str], project_config,
) -> tuple[str, ...]:
    """Require exactly planned A/M additions, staged only and no deletions."""
    projects = configured_enabled_projects(project_config)
    if not expected_paths or any(not _validate_managed_path(path, projects) for path in expected_paths):
        raise ValueError("git_plan_denied")
    seen: set[str] = set()
    for entry in entries:
        if entry.path in seen or entry.path not in expected_paths:
            raise ValueError("git_plan_mismatch")
        seen.add(entry.path)
        if entry.unstaged != " " or entry.staged not in "AM":
            raise ValueError("git_worktree_dirty")
    if seen != expected_paths:
        raise ValueError("git_plan_mismatch")
    return tuple(sorted(seen))


def parse_index_entries(data: bytes, project_config) -> tuple[IndexEntry, ...]:
    """Parse `ls-files --stage -z`; allow only regular non-executable blobs at stage zero."""
    if not isinstance(data, bytes) or not data or not data.endswith(b"\0"):
        raise ValueError("git_index_invalid")
    entries: list[IndexEntry] = []
    seen: set[str] = set()
    for row in data[:-1].split(b"\0"):
        try:
            header, path_bytes = row.split(b"\t", 1)
            mode_bytes, object_bytes, stage_bytes = header.split(b" ")
            mode = mode_bytes.decode("ascii")
            object_id = object_bytes.decode("ascii")
            stage = int(stage_bytes.decode("ascii"))
            path = path_bytes.decode("utf-8", "strict")
        except (ValueError, UnicodeDecodeError):
            raise ValueError("git_index_invalid") from None
        if (mode != "100644" or not _OBJECT_ID.fullmatch(object_id) or stage != 0
                or path in seen or not validate_managed_path(path, project_config)):
            raise ValueError("git_index_denied")
        seen.add(path)
        entries.append(IndexEntry(mode, object_id, stage, path))
    return tuple(entries)


def validate_index_plan(
    entries: tuple[IndexEntry, ...], expected_content: dict[str, bytes], project_config,
) -> tuple[str, ...]:
    if (not expected_content or any(not validate_managed_path(path, project_config)
                                    or not isinstance(content, bytes)
                                    for path, content in expected_content.items())):
        raise ValueError("git_plan_denied")
    by_path = {entry.path: entry for entry in entries}
    if len(by_path) != len(entries) or set(by_path) != set(expected_content):
        raise ValueError("git_index_mismatch")
    for path, content in expected_content.items():
        header = f"blob {len(content)}\0".encode("ascii")
        expected_ids = {
            hashlib.sha1(header + content).hexdigest(),
            hashlib.sha256(header + content).hexdigest(),
        }
        if by_path[path].object_id not in expected_ids:
            raise ValueError("git_blob_mismatch")
    return tuple(sorted(by_path))


def plan_git_arguments(
    paths: tuple[str, ...], branch: str, expected_head: str, project_config,
) -> tuple[tuple[str, ...], ...]:
    """Build an inert argument plan. Callers must not execute it in P4-A."""
    projects = configured_enabled_projects(project_config)
    if (not paths or tuple(sorted(set(paths))) != paths
            or any(not _validate_managed_path(path, projects) for path in paths)):
        raise ValueError("git_plan_denied")
    if (not _BRANCH.fullmatch(branch)
            or ".." in branch or branch.endswith((".", ".lock"))):
        raise ValueError("git_branch_denied")
    if not _OBJECT_ID.fullmatch(expected_head):
        raise ValueError("git_head_invalid")
    add = ("git", "add", "--", *paths)
    verify = ("git", "diff", "--cached", "--name-status", "-z", "--")
    commit = ("git", "commit", "-m", "NotionVaultCloudSync sync batch")
    push = ("git", "push", "--porcelain", "origin", f"HEAD:refs/heads/{branch}")
    return add, verify, ("git", "write-tree"), commit, push


def verify_git_snapshot(expected: GitSnapshot, observed: GitSnapshot) -> None:
    """Require unchanged branch, HEAD, and exact remote identity before/after an operation."""
    if not isinstance(expected, GitSnapshot) or not isinstance(observed, GitSnapshot):
        raise ValueError("git_snapshot_invalid")
    if (not _BRANCH.fullmatch(expected.branch) or not _OBJECT_ID.fullmatch(expected.head)
            or not expected.remote_identity or expected.remote_identity != observed.remote_identity
            or expected.branch != observed.branch or expected.head != observed.head):
        raise ValueError("git_snapshot_changed")


def _repo_git_dir(repo: Path, trial_root: Path, *, bare_only: bool = False) -> tuple[Path, bool]:
    """Accept only a direct, non-worktree repository physically contained by the trial root."""
    try:
        raw_info = repo.lstat()
    except OSError:
        raise ValueError("git_repo_required") from None
    if (not stat.S_ISDIR(raw_info.st_mode)
            or getattr(raw_info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise ValueError("git_repo_boundary")
    validate_anchor(repo)
    resolved = repo.resolve(strict=True)
    root = trial_root.resolve(strict=True)
    if resolved == root:
        raise ValueError("git_repo_required")
    if not resolved.is_relative_to(root) or resolved.parent != root:
        raise ValueError("git_repo_boundary")
    validate_anchor(resolved)
    info = resolved.lstat()
    if not stat.S_ISDIR(info.st_mode) or (getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise ValueError("git_repo_boundary")
    dotgit = resolved / ".git"
    if dotgit.exists() or dotgit.is_symlink():
        dot_info = dotgit.lstat()
        if not stat.S_ISDIR(dot_info.st_mode) or (getattr(dot_info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValueError("git_worktree_denied")
        git_dir, bare = dotgit, False
    else:
        if not all((resolved / name).exists() for name in ("HEAD", "config", "objects", "refs")):
            raise ValueError("git_repo_required")
        git_dir, bare = resolved, True
    if bare_only and not bare:
        raise ValueError("git_bare_repo_required")
    for name in ("commondir", "objects/info/alternates", "objects/info/http-alternates"):
        candidate = git_dir / name
        if candidate.exists() or candidate.is_symlink():
            raise ValueError("git_external_storage_denied")
    config = git_dir / "config"
    config_info = config.lstat()
    if not stat.S_ISREG(config_info.st_mode) or (getattr(config_info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise ValueError("git_config_denied")
    for name, directory in (("HEAD", False), ("objects", True), ("refs", True), ("config", False)):
        item = git_dir / name
        item_info = item.lstat()
        if ((directory and not stat.S_ISDIR(item_info.st_mode))
                or (not directory and not stat.S_ISREG(item_info.st_mode))
                or (not directory and item_info.st_nlink != 1)
                or getattr(item_info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValueError("git_storage_identity_denied")
    for current, dirs, files in os.walk(git_dir, followlinks=False):
        base = Path(current)
        for name in dirs:
            entry = (base / name).lstat()
            if (not stat.S_ISDIR(entry.st_mode)
                    or getattr(entry, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                raise ValueError("git_storage_identity_denied")
            relative = (base / name).relative_to(git_dir).as_posix().lower()
            if relative == "refs/replace":
                raise ValueError("git_external_storage_denied")
        for name in files:
            entry = (base / name).lstat()
            if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1
                    or getattr(entry, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                raise ValueError("git_storage_identity_denied")
            relative = (base / name).relative_to(git_dir).as_posix().lower()
            if relative in {"info/attributes", "info/grafts", "config.worktree"} or relative.startswith("refs/replace/"):
                raise ValueError("git_external_storage_denied")
    # Attribute files can name clean/smudge commands. Keep this generated repo contract minimal.
    for current, dirs, files in os.walk(resolved, followlinks=False):
        current_path = Path(current)
        if current_path == git_dir:
            dirs.clear()
            continue
        for name in dirs:
            entry = (current_path / name).lstat()
            if (not stat.S_ISDIR(entry.st_mode)
                    or getattr(entry, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                raise ValueError("git_worktree_content_denied")
        for name in files:
            if name in {".gitattributes", ".gitmodules"}:
                raise ValueError("git_external_filter_denied")
            entry = (current_path / name).lstat()
            if (not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1
                    or getattr(entry, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                raise ValueError("git_worktree_content_denied")
    return git_dir, bare


def _parse_local_git_config(git_dir: Path) -> dict[str, tuple[str, ...]]:
    """Parse a deliberately small Git config subset; reject includes and unknown keys."""
    section = ""
    values: dict[str, list[str]] = {}
    section_re = re.compile(r'^\[([A-Za-z]+)(?: "([A-Za-z0-9._-]+)")?\]$')
    key_re = re.compile(r'^([A-Za-z][A-Za-z0-9.-]*)\s*=\s*(.*?)\s*$')
    allowed = {
        "core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
        "core.autocrlf", "user.name", "user.email", "remote.origin.url", "remote.origin.fetch",
        "remote.origin.pushurl", "branch.main.remote", "branch.main.merge",
    }
    try:
        lines = (git_dir / "config").read_text(encoding="utf-8", errors="strict").splitlines()
    except (OSError, UnicodeError):
        raise ValueError("git_config_denied") from None
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        section_match = section_re.fullmatch(line)
        if section_match:
            section = section_match.group(1).lower()
            subsection = section_match.group(2)
            if section not in {"core", "user", "remote", "branch"}:
                raise ValueError("git_config_denied")
            if section in {"remote", "branch"} and subsection not in {"origin", "main"}:
                raise ValueError("git_config_denied")
            if section in {"core", "user"} and subsection is not None:
                raise ValueError("git_config_denied")
            section = section if subsection is None else f"{section}.{subsection.lower()}"
            continue
        key_match = key_re.fullmatch(line)
        if not section or not key_match:
            raise ValueError("git_config_denied")
        key = f"{section}.{key_match.group(1).lower()}"
        value = key_match.group(2)
        if key not in allowed or any(ord(char) < 32 for char in value):
            raise ValueError("git_config_denied")
        if value.startswith('"') or value.endswith('"'):
            if len(value) < 2 or not (value.startswith('"') and value.endswith('"')):
                raise ValueError("git_config_denied")
            value = value[1:-1]
            if "\\" in value or '"' in value:
                raise ValueError("git_config_denied")
        values.setdefault(key, []).append(value)
    if any(len(items) != 1 for items in values.values()):
        raise ValueError("git_config_duplicate")
    return {key: tuple(items) for key, items in values.items()}


def _local_remote_path(value: str, trial_root: Path) -> Path:
    if value.startswith("file://"):
        value = value[7:]
    if not value or "://" in value or value.startswith(("-", "ssh:", "http:", "https:", "git:")):
        raise ValueError("git_remote_denied")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("git_remote_denied")
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(trial_root.resolve(strict=True)):
        raise ValueError("git_remote_denied")
    _repo_git_dir(resolved, trial_root, bare_only=True)
    return resolved


def _bare_identity(path: Path, trial_root: Path) -> tuple[int, int]:
    git_dir, bare = _repo_git_dir(path, trial_root, bare_only=True)
    config = _parse_local_git_config(git_dir)
    if (not bare or config.get("core.bare") != ("true",)
            or config.get("core.repositoryformatversion") != ("0",)
            or any(not key.startswith("core.") for key in config)):
        raise ValueError("git_bare_config_denied")
    info = path.lstat()
    return info.st_dev, info.st_ino


def _validate_repo_config(repo: Path, trial_root: Path, *, expected_remote: Path | None = None,
                          push: bool = False) -> tuple[Path, bool, dict[str, tuple[str, ...]]]:
    git_dir, bare = _repo_git_dir(repo, trial_root)
    config = _parse_local_git_config(git_dir)
    is_bare = config.get("core.bare", ("false",))[0].lower() == "true"
    if is_bare != bare or config.get("core.repositoryformatversion") != ("0",):
        raise ValueError("git_repo_config_invalid")
    if bare and any(not key.startswith("core.") for key in config):
        raise ValueError("git_bare_config_denied")
    urls = config.get("remote.origin.url", ())
    push_urls = config.get("remote.origin.pushurl", ())
    if len(urls) > 1 or len(push_urls) > 1:
        raise ValueError("git_remote_multiple_denied")
    if expected_remote is not None:
        approved = expected_remote.resolve(strict=True)
        if not approved.is_relative_to(trial_root.resolve(strict=True)):
            raise ValueError("git_remote_denied")
        try:
            fetch_path = _local_remote_path(urls[0], trial_root) if urls else None
            push_path = _local_remote_path(push_urls[0], trial_root) if push_urls else fetch_path
        except (OSError, ValueError):
            raise ValueError("git_remote_identity") from None
        actual = push_path if push else fetch_path
        if actual != approved or (push_path is not None and fetch_path != push_path):
            raise ValueError("git_remote_identity")
    elif push_urls:
        raise ValueError("git_remote_identity")
    return git_dir, bare, config


def _guard_file(path: Path, trial_root: Path, *, check_owner: bool = True) -> tuple[int, int, int, int, int]:
    """Create or validate an empty, single-link file used by the isolated Git env."""
    root = trial_root.resolve(strict=True)
    if not path.is_absolute() or path.parent.resolve(strict=True) != root:
        raise ValueError("git_guard_file_boundary")
    try:
        info = path.lstat()
    except FileNotFoundError:
        try:
            with path.open("xb") as stream:
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            raise ValueError("git_guard_file_identity") from None
        info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 0
            or getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            or path.resolve(strict=True) != path):
        raise ValueError("git_guard_file_invalid")
    try:
        content = path.read_bytes()
        after = path.lstat()
    except OSError:
        raise ValueError("git_guard_file_identity") from None
    before_identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    after_identity = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    if content != b"" or before_identity != after_identity:
        raise ValueError("git_guard_file_invalid")
    if check_owner and not hasattr(os, "geteuid"):
        raise ValueError("git_guard_owner_unavailable")
    if check_owner and info.st_uid != os.geteuid():
        raise ValueError("git_guard_file_owner")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _guard_hooks_dir(path: Path, trial_root: Path, *, check_owner: bool = True) -> tuple[int, int]:
    root = trial_root.resolve(strict=True)
    if not path.is_absolute() or path.parent.resolve(strict=True) != root:
        raise ValueError("git_hooks_path_invalid")
    try:
        path.mkdir()
    except FileExistsError:
        pass
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            or path.resolve(strict=True) != path):
        raise ValueError("git_hooks_path_invalid")
    try:
        if next(path.iterdir(), None) is not None:
            raise ValueError("git_hooks_path_invalid")
    except OSError:
        raise ValueError("git_hooks_path_invalid") from None
    if check_owner and not hasattr(os, "geteuid"):
        raise ValueError("git_guard_owner_unavailable")
    if check_owner and info.st_uid != os.geteuid():
        raise ValueError("git_hooks_path_owner")
    return info.st_dev, info.st_ino


def run_local_git_trial(
    git_executable: Path, trial_root: Path, cwd: Path, args: tuple[str, ...],
    project_config: Path, trial_identity: tuple[int, int], expected_paths: set[str] | None = None,
    expected_remote: Path | None = None, expected_remote_identity: tuple[int, int] | None = None,
):
    """Run one narrowly allowlisted local-file Git command inside a fresh P4-B trial.

    This is not an Actions/production publisher. It rejects external protocols,
    inherits no Git configuration or credential helpers, and never uses a shell.
    """
    project_root = Path(__file__).absolute().parents[1]
    if (not trial_root.is_absolute() or not trial_root.name.startswith(".p4b-fixture-")
            or trial_root.parent.resolve(strict=True) != project_root.resolve(strict=True)):
        raise ValueError("git_trial_boundary")
    validate_anchor(trial_root)
    root_stat = checked_entry(trial_root, directory=True)
    if root_stat is None or (root_stat.st_dev, root_stat.st_ino) != trial_identity:
        raise ValueError("git_trial_boundary")
    if (not cwd.is_absolute() or not cwd.is_relative_to(trial_root)
            or not cwd.resolve(strict=True).is_relative_to(trial_root.resolve(strict=True))):
        raise ValueError("git_trial_boundary")
    validate_anchor(cwd)
    try:
        executable_stat = git_executable.lstat()
        executable_resolved = git_executable.resolve(strict=True)
    except OSError:
        raise ValueError("git_executable_invalid") from None
    if (not git_executable.is_absolute() or executable_resolved != git_executable
            or git_executable.name.lower() not in {"git", "git.exe"}
            or not stat.S_ISREG(executable_stat.st_mode)
            or getattr(executable_stat, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise ValueError("git_executable_invalid")
    for ancestor in git_executable.parents:
        ancestor_info = ancestor.lstat()
        if (not stat.S_ISDIR(ancestor_info.st_mode)
                or getattr(ancestor_info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise ValueError("git_executable_invalid")
    if not args or any(not isinstance(part, str) or not part or "\x00" in part for part in args):
        raise ValueError("git_arguments_invalid")
    command = args[0]
    if command not in {"init", "clone", "config", "add", "status", "diff", "show", "write-tree",
                       "rev-parse", "symbolic-ref", "remote", "push", "fetch", "merge", "ls-tree",
                       "cat-file", "show-ref", "ls-files", "commit"}:
        raise ValueError("git_command_denied")
    if any("://" in part or part.startswith(("ssh:", "http:", "https:", "git:")) for part in args):
        raise ValueError("git_external_protocol_denied")
    repo_config = None
    if command not in {"init", "clone"}:
        _, _, repo_config = _validate_repo_config(cwd, trial_root,
                                                   expected_remote=expected_remote if command in {"push", "fetch"} else None,
                                                   push=command == "push")
    if command == "add":
        if (expected_paths is None or not expected_paths or len(args) < 3 or args[1] != "--"
                or set(args[2:]) != expected_paths
                or any(not validate_managed_path(path, project_config) for path in expected_paths)):
            raise ValueError("git_add_denied")
    elif command == "init":
        if len(args) < 2 or any(part not in {"--bare", "--initial-branch=main"} for part in args[1:-1]):
            raise ValueError("git_init_denied")
        target = Path(args[-1])
        if (not target.is_absolute() or target.parent.resolve(strict=True) != trial_root.resolve(strict=True)
                or target.exists() or target.name in (".", "..")):
            raise ValueError("git_trial_boundary")
        target.mkdir()
    elif command == "clone":
        if len(args) != 5 or args[1:3] != ("--no-hardlinks", "--"):
            raise ValueError("git_clone_denied")
        source, target = Path(args[3]), Path(args[4])
        if (not source.is_absolute() or not target.is_absolute()
                or not source.resolve(strict=True).is_relative_to(trial_root.resolve(strict=True))
                or target.parent.resolve(strict=True) != trial_root.resolve(strict=True)
                or target.exists() or expected_remote is None
                or source.resolve(strict=True) != expected_remote.resolve(strict=True)):
            raise ValueError("git_trial_boundary")
        validate_anchor(source)
        _validate_repo_config(source, trial_root)
        target.mkdir()
    elif command == "config":
        if (len(args) != 4 or args[1] != "--local" or args[2] not in
                {"user.name", "user.email", "core.autocrlf"}):
            raise ValueError("git_config_denied")
    elif command == "remote":
        if len(args) == 4 and args[:3] == ("remote", "add", "origin"):
            remote = Path(args[3])
            if (not remote.is_absolute() or not remote.resolve(strict=True).is_relative_to(trial_root.resolve(strict=True))
                    or not (remote / "HEAD").is_file()):
                raise ValueError("git_remote_denied")
            validate_anchor(remote)
            _repo_git_dir(remote, trial_root, bare_only=True)
        else:
            raise ValueError("git_remote_denied")
    elif command == "push":
        if (len(args) != 4 or args[1] != "--porcelain" or args[2] != "origin"
                or not re.fullmatch(r"HEAD:refs/heads/[A-Za-z0-9][A-Za-z0-9._-]{0,99}", args[3])):
            raise ValueError("git_push_denied")
        if expected_remote is None:
            raise ValueError("git_remote_denied")
    elif command == "fetch":
        if (len(args) != 4 or args[1] != "--no-recurse-submodules" or args[2] != "origin"
                or not re.fullmatch(r"refs/heads/[A-Za-z0-9][A-Za-z0-9._-]{0,99}", args[3])):
            raise ValueError("git_fetch_denied")
        if expected_remote is None:
            raise ValueError("git_remote_denied")
    elif command == "merge":
        if len(args) != 3 or args[1] != "--ff-only" or not _OBJECT_ID.fullmatch(args[2]):
            raise ValueError("git_merge_denied")
    elif command == "commit":
        if args != ("commit", "-m", "NotionVaultCloudSync synthetic trial"):
            raise ValueError("git_commit_denied")
    elif command == "status":
        if args != ("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"):
            raise ValueError("git_status_denied")
    elif command == "diff":
        if args != ("diff", "--cached", "--name-status", "-z", "--no-renames", "--"):
            raise ValueError("git_diff_denied")
    elif command == "show":
        if (len(args) != 2 or not (args[1].startswith(":") or args[1].startswith("HEAD:"))
                or not validate_managed_path(args[1].split(":", 1)[1], project_config)):
            raise ValueError("git_show_denied")
    elif command == "rev-parse":
        if args not in (("rev-parse", "HEAD"), ("rev-parse", "HEAD^{tree}"),
                        ("rev-parse", "FETCH_HEAD"), ("rev-parse", "refs/heads/main")):
            raise ValueError("git_rev_parse_denied")
    elif command == "symbolic-ref":
        if args not in (("symbolic-ref", "--short", "HEAD"), ("symbolic-ref", "HEAD")):
            raise ValueError("git_symbolic_ref_denied")
    elif command == "write-tree":
        if args != ("write-tree",):
            raise ValueError("git_write_tree_denied")
    elif command == "ls-tree":
        if args not in (("ls-tree", "-r", "--name-only", "HEAD"),):
            raise ValueError("git_ls_tree_denied")
    elif command == "show-ref":
        if args != ("show-ref", "--verify", "--hash", "refs/heads/main"):
            raise ValueError("git_show_ref_denied")
    elif command == "ls-files":
        if (expected_paths is None or not expected_paths
                or args != ("ls-files", "--stage", "-z", "--", *sorted(expected_paths))):
            raise ValueError("git_index_denied")
        if any(not validate_managed_path(path, project_config) for path in expected_paths):
            raise ValueError("git_index_denied")
    elif command == "cat-file":
        if len(args) != 3 or args[1] != "blob" or not _OBJECT_ID.fullmatch(args[2]):
            raise ValueError("git_cat_file_denied")

    if command in {"push", "fetch"}:
        if expected_remote_identity is None or _bare_identity(expected_remote, trial_root) != expected_remote_identity:
            raise ValueError("git_remote_identity")
        _validate_repo_config(cwd, trial_root, expected_remote=expected_remote, push=command == "push")
    elif command == "clone" and expected_remote is not None:
        if expected_remote_identity is None or _bare_identity(expected_remote, trial_root) != expected_remote_identity:
            raise ValueError("git_remote_identity")

    env_keys = ("SYSTEMROOT", "WINDIR", "COMSPEC")
    env = {key: os.environ[key] for key in env_keys if key in os.environ}
    if os.name == "nt":
        git_root = git_executable.parent.parent
        path_parts = (git_executable.parent, git_root / "mingw64" / "bin", git_root / "usr" / "bin",
                      Path(os.environ.get("SYSTEMROOT", "C:/Windows")) / "System32")
    else:
        path_parts = (git_executable.parent, Path("/usr/bin"), Path("/bin"))
    env["PATH"] = os.pathsep.join(str(part) for part in path_parts)
    env.update({
        "HOME": str(trial_root), "USERPROFILE": str(trial_root),
        "TMP": str(trial_root), "TEMP": str(trial_root),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(trial_root / ".no-global-gitconfig"),
        "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "file",
        "GIT_OPTIONAL_LOCKS": "0",
    })
    hooks = trial_root / ".disabled-hooks"
    global_config = trial_root / ".no-global-gitconfig"
    global_identity = _guard_file(global_config, trial_root, check_owner=False)
    hooks_identity = _guard_hooks_dir(hooks, trial_root, check_owner=False)
    _guard_file(global_config, trial_root)
    _guard_hooks_dir(hooks, trial_root)
    if command in {"clone", "push", "fetch"} and expected_remote is not None:
        _bare_identity(expected_remote, trial_root)
    # Recheck guard objects immediately before invoking Git. This narrows, but
    # cannot eliminate, races from non-cooperating same-UID processes.
    if _guard_file(global_config, trial_root) != global_identity:
        raise ValueError("git_guard_file_identity")
    if _guard_hooks_dir(hooks, trial_root) != hooks_identity:
        raise ValueError("git_hooks_path_identity")
    root_before_exec = checked_entry(trial_root, directory=True)
    if (root_before_exec is None or (root_before_exec.st_dev, root_before_exec.st_ino) != trial_identity):
        raise ValueError("git_trial_boundary")
    command_line = (str(git_executable), "-c", f"core.hooksPath={hooks}", *args)
    try:
        result = subprocess.run(command_line, cwd=cwd, env=env, shell=False, check=False,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    except subprocess.TimeoutExpired:
        raise ValueError("git_timeout") from None
    except OSError:
        raise ValueError("git_unavailable") from None
    if result.returncode != 0:
        raise ValueError("git_operation_failed")
    if command == "init":
        target = Path(args[-1])
        _validate_repo_config(target, trial_root)
    elif command == "clone":
        _validate_repo_config(Path(args[-1]), trial_root, expected_remote=source, push=False)
    elif command in {"config", "remote"}:
        _validate_repo_config(cwd, trial_root)
    if command in {"push", "fetch", "clone"} and expected_remote is not None:
        if _bare_identity(expected_remote, trial_root) != expected_remote_identity:
            raise ValueError("git_remote_identity")
    if _guard_file(global_config, trial_root) != global_identity:
        raise ValueError("git_guard_file_identity")
    if _guard_hooks_dir(hooks, trial_root) != hooks_identity:
        raise ValueError("git_hooks_path_identity")
    return result.stdout


def inspect_local_git_snapshot(
    git_executable: Path, trial_root: Path, trial_identity: tuple[int, int], repo: Path,
    project_config: Path, expected_remote: Path, expected_remote_identity: tuple[int, int],
) -> GitSnapshot:
    branch = run_local_git_trial(git_executable, trial_root, repo,
                                 ("symbolic-ref", "--short", "HEAD"), project_config,
                                 trial_identity).decode("ascii", "strict").strip()
    head = run_local_git_trial(git_executable, trial_root, repo,
                               ("rev-parse", "HEAD"), project_config,
                               trial_identity).decode("ascii", "strict").strip()
    if _bare_identity(expected_remote, trial_root) != expected_remote_identity:
        raise ValueError("git_remote_identity")
    _, _, config = _validate_repo_config(repo, trial_root, expected_remote=expected_remote)
    if (not _BRANCH.fullmatch(branch) or not _OBJECT_ID.fullmatch(head)
            or not config.get("remote.origin.url")):
        raise ValueError("git_snapshot_invalid")
    return GitSnapshot(branch, head, str(expected_remote.resolve(strict=True)))


def validate_windows_incoming(
    paths: tuple[str, ...], protected: set[str], project_config,
) -> None:
    """Reject deletions/unsafe paths and case-insensitive collisions for pull planning."""
    seen: set[str] = set()
    projects = configured_enabled_projects(project_config)
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10))}
    for raw in paths:
        if not _validate_managed_path(raw, projects):
            raise ValueError("incoming_path_denied")
        folded = raw.casefold()
        if folded in seen or folded in {item.casefold() for item in protected}:
            raise ValueError("incoming_collision")
        seen.add(folded)
        for segment in PurePosixPath(raw).parts:
            stem = segment.split(".", 1)[0].upper()
            if segment.endswith((".", " ")) or stem in reserved:
                raise ValueError("incoming_path_denied")
