import hashlib
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO, Literal
from uuid import UUID

from .config import Project, Settings
from .errors import SyncError
from .markdown_processor import parse_markdown, parse_metadata, render
from .validator import Deadline, checked_entry, project_key, read_json, validate_output_path

Outcome = Literal["written", "unchanged", "would_write"]
_PAGE_NAME = re.compile(r"[0-9a-f]{32}\.md", re.ASCII | re.IGNORECASE)


def read_fixture(path: Path, settings: Settings) -> tuple[object, object, object]:
    try:
        data = read_json(path, 3 * settings.response_limit, "fixture_json")
    except OSError:
        raise SyncError("fixture_read") from None
    if set(data) != {"before", "markdown", "after"}:
        raise SyncError("fixture_schema")
    return data["before"], data["markdown"], data["after"]


def _read_managed(target: Path, project: str, identifier: UUID, limit: int) -> bytes | None:
    info = checked_entry(target, directory=False)
    if info is None:
        return None
    if info.st_size > limit:
        raise SyncError("markdown_size")
    with target.open("rb") as source:
        contents = source.read(limit + 1)
    if len(contents) > limit:
        raise SyncError("markdown_size")
    lines = contents.split(b"\n", 9)
    owns_path = (
        len(lines) >= 9
        and lines[0] == lines[8] == b"---"
        and lines[1].startswith(b"title: ")
        and lines[2] == f'project: "{project}"'.encode("ascii")
        and lines[3] == f'notion_id: "{identifier}"'.encode("ascii")
        and lines[4] == f'notion_url: "https://www.notion.so/{identifier.hex}"'.encode("ascii")
        and lines[5].startswith(b"notion_last_edited_time: ")
        and lines[6].startswith(b"parent_notion_id: ")
        and lines[7] == b'source: "notion"'
    )
    if not owns_path:
        raise SyncError("output_not_managed")
    return contents


def _check_current_size(target: Path, output_size: int, limit: int, deadline: Deadline) -> None:
    total = output_size
    if total > limit:
        raise SyncError("current_size")
    if not target.parent.is_dir():
        return
    for sibling in target.parent.iterdir():
        deadline.remaining()
        if sibling == target or not _PAGE_NAME.fullmatch(sibling.name):
            continue
        if sibling.name != sibling.name.lower():
            raise SyncError("output_case_collision")
        info = checked_entry(sibling, directory=False)
        if info is None:
            raise SyncError("output_changed")
        total += info.st_size
        if total > limit:
            raise SyncError("current_size")


def _write_synced(file: BinaryIO, contents: bytes) -> None:
    file.write(contents)
    file.flush()
    os.fsync(file.fileno())


def _digest(path: Path) -> bytes:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").digest()


def _publish(
    root: Path,
    target: Path,
    project: Project,
    previous: bytes | None,
    contents: bytes,
    settings: Settings,
    deadline: Deadline,
) -> None:
    temp_root = Path(tempfile.gettempdir()).resolve(strict=True)
    if temp_root.is_relative_to(root):
        raise SyncError("unsafe_staging_path")

    expected = hashlib.sha256(contents).digest()
    scratch: Path | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="notion-vault-", dir=temp_root) as temporary:
            staged = Path(temporary) / target.name
            with staged.open("xb") as file:
                _write_synced(file, contents)
            if _digest(staged) != expected:
                raise SyncError("staging_integrity")

            deadline.remaining()
            validate_output_path(root, target)
            target.parent.mkdir(parents=True, exist_ok=True)
            validate_output_path(root, target)
            # Atomic replacement requires the temporary file to share the output volume.
            with tempfile.NamedTemporaryFile(
                mode="wb", prefix=".notion-vault-", suffix=".tmp", dir=target.parent, delete=False,
            ) as file:
                scratch = Path(file.name)
                with staged.open("rb") as source:
                    _write_synced(file, source.read(len(contents) + 1))
        if _digest(scratch) != expected:
            raise SyncError("staging_integrity")
        validate_output_path(root, target)
        _check_current_size(target, len(contents), settings.max_current_bytes, deadline)
        if _read_managed(target, project.key, project.root_ids[0], settings.max_markdown_bytes) != previous:
            raise SyncError("output_changed")
        deadline.remaining()
        os.replace(scratch, target)
        scratch = None
    finally:
        if scratch is not None:
            scratch.unlink(missing_ok=True)


def sync_page(
    root: Path,
    project: Project,
    settings: Settings,
    deadline: Deadline,
    source: Callable[[str], tuple[object, object, object]],
    *,
    dry_run: bool,
) -> Outcome:
    if not project.enabled or len(project.root_ids) != 1:
        raise SyncError("config_single_page_only")
    key = project_key(project.key)
    identifier = project.root_ids[0]
    target = root / "vaults" / key / "_NotionSync" / "pages" / f"{identifier.hex}.md"
    validate_output_path(root, target)
    previous = _read_managed(target, project.key, identifier, settings.max_markdown_bytes)
    deadline.remaining()
    before, markdown, after = source(str(identifier))
    metadata = parse_metadata(before, identifier)
    body = parse_markdown(markdown, identifier)
    if metadata != parse_metadata(after, identifier):
        raise SyncError("page_changed")
    contents = render(project.key, identifier, metadata, body, settings.max_markdown_bytes)
    deadline.remaining()
    _check_current_size(target, len(contents), settings.max_current_bytes, deadline)
    if previous == contents:
        return "unchanged"
    if dry_run:
        return "would_write"
    _publish(root, target, project, previous, contents, settings, deadline)
    return "written"
