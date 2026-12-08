import json
import re
import stat
import time
from os import stat_result
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from .errors import SyncError

_PAGE_ID = re.compile(r"(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})", re.ASCII | re.IGNORECASE)
_PROJECT_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
_RESERVED = re.compile(r"con|prn|aux|nul|com[0-9]|lpt[0-9]")


def page_id(value: object, category: str) -> UUID:
    if not isinstance(value, str) or not _PAGE_ID.fullmatch(value):
        raise SyncError(category)
    result = UUID(value)
    if result.int == 0:
        raise SyncError(category)
    return result


def project_key(value: object) -> str:
    if not isinstance(value, str) or not _PROJECT_KEY.fullmatch(value) or _RESERVED.fullmatch(value):
        raise SyncError("config_project_key")
    return value


def json_object(contents: bytes, category: str) -> dict[str, object]:
    def unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    def reject_constant(_: str) -> object:
        raise ValueError

    try:
        result = json.loads(
            contents.decode("utf-8"), object_pairs_hook=unique_pairs, parse_constant=reject_constant,
        )
    except (ValueError, RecursionError):
        raise SyncError(category) from None
    if not isinstance(result, dict):
        raise SyncError(category)
    return result


def read_json(path: Path, limit: int, category: str) -> dict[str, object]:
    with path.open("rb") as source:
        contents = source.read(limit + 1)
    if len(contents) > limit:
        raise SyncError(category)
    return json_object(contents, category)


class Deadline:
    def __init__(
        self, seconds: float, *, clock: Callable[[], float] = time.monotonic, started: float | None = None,
    ) -> None:
        self.now = clock
        self.end = (clock() if started is None else started) + seconds

    def remaining(self) -> float:
        seconds = self.end - self.now()
        if seconds <= 0:
            raise SyncError("deadline")
        return seconds


def checked_entry(path: Path, *, directory: bool) -> stat_result | None:
    """Reject links, reparse points and special entries without following them."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not correct_type or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise SyncError("unsafe_output_path")
    if not directory and info.st_nlink != 1:
        raise SyncError("unsafe_output_path")
    return info


def validate_anchor(path: Path) -> None:
    if not path.is_absolute() or ".." in path.parts:
        raise SyncError("unsafe_output_path")
    for directory in (*reversed(path.parents), path):
        if checked_entry(directory, directory=True) is None:
            raise SyncError("unsafe_output_path")
    if path.resolve(strict=True) != path:
        raise SyncError("unsafe_output_path")


def validate_output_path(root: Path, target: Path) -> None:
    validate_anchor(root)
    parent = root
    if not target.is_relative_to(root):
        raise SyncError("unsafe_output_path")
    parts = target.relative_to(root).parts
    if not parts or ".." in parts:
        raise SyncError("unsafe_output_path")
    for position, name in enumerate(parts):
        if not parent.exists():
            # The rest of the fixed path cannot exist below a missing component.
            break
        for entry in parent.iterdir():
            if entry.name.casefold() == name.casefold() and entry.name != name:
                raise SyncError("output_case_collision")
        parent = parent / name
        checked_entry(parent, directory=position < len(parts) - 1)
    canonical = target.resolve()
    if not canonical.is_relative_to(root) or canonical.relative_to(root).parts != parts:
        raise SyncError("unsafe_output_path")
