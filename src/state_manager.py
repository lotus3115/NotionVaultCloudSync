"""Validation and deterministic storage for P3 fixture state."""

import hashlib
import html
import json
import os
import re
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from .errors import SyncError
from .validator import checked_entry, json_object, page_id, project_key, validate_output_path

LIMIT = 5 * 1024 * 1024
PAGE_INDEX = Path("state/page_index.json")
SYNC_STATE = Path("state/sync_state.json")
INTENT = Path("state/pending_batch.json")
STATE_PATHS = (PAGE_INDEX, SYNC_STATE, INTENT)
_HASH = re.compile(r"[0-9a-f]{64}")
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value: object) -> bytes:
    try:
        data = (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                           allow_nan=False) + "\n").encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise SyncError("state_schema") from None
    if len(data) > LIMIT:
        raise SyncError("state_size")
    return data


def fields(value: object, names: str) -> dict:
    if not isinstance(value, dict) or set(value) != set(names.split()):
        raise SyncError("state_schema")
    return value


def integer(value: object, maximum: int = 2**63 - 1) -> int:
    if type(value) is not int or not 0 <= value <= maximum:
        raise SyncError("state_schema")
    return value


def checksum(value: object) -> str:
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise SyncError("state_schema")
    return value


def state_json(data: bytes) -> dict:
    value = json_object(data, "state_schema")
    if canonical(value) != data:
        raise SyncError("state_schema")
    return value


def timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not _STAMP.fullmatch(value):
        raise SyncError("state_schema")
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        raise SyncError("state_schema") from None


def safe_title(value: object) -> str:
    if (not isinstance(value, str) or "\x00" in value or len(value) > 4096
            or re.search(r"(?:https?:)?//[^\s<>]*\?", html.unescape(value).replace(r"\?", "?"), re.I)):
        raise SyncError("state_schema")
    return value


def identifier(value: object) -> UUID:
    result = page_id(value, "state_schema")
    if value != str(result):
        raise SyncError("state_schema")
    return result


def output_path(key: str, page: UUID | None = None) -> Path:
    directory = Path("vaults") / project_key(key) / "_NotionSync"
    return directory / ("_Index.md" if page is None else f"pages/{page.hex}.md")


def idle(revision: int) -> dict:
    return {"schema_version": 1, "status": "idle", "revision": revision}


def read_bytes(root: Path, relative: Path) -> bytes | None:
    path = root / relative
    validate_output_path(root, path)
    info = checked_entry(path, directory=False)
    if info is None:
        return None
    if info.st_size > LIMIT:
        raise SyncError("state_size")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (file_stamp(opened) != file_stamp(info) or not stat.S_ISREG(opened.st_mode)
                or opened.st_nlink != 1):
            raise SyncError("output_changed")
        contents = stream.read(LIMIT + 1)
        if file_stamp(os.fstat(stream.fileno())) != file_stamp(opened):
            raise SyncError("output_changed")
    if len(contents) > LIMIT:
        raise SyncError("state_size")
    after = checked_entry(path, directory=False)
    if after is None or file_stamp(after) != file_stamp(info):
        raise SyncError("output_changed")
    return contents


def file_stamp(info: os.stat_result) -> list[int]:
    origin = info.st_birthtime_ns if os.name == "nt" else info.st_ctime_ns
    return [info.st_dev, info.st_ino, info.st_nlink, info.st_size, info.st_mtime_ns, origin]


@dataclass
class State:
    revision: int
    records: dict[str, dict]
    indexes: dict[str, str]
    config: str
    progress: dict | None
    projects: dict[str, dict]
    queues: dict[str, list[str]]

    def encode(self, revision: int) -> dict[Path, bytes]:
        return {
            PAGE_INDEX: canonical({"schema_version": 1, "revision": revision, "pages": self.records}),
            SYNC_STATE: canonical({"schema_version": 1, "revision": revision, "indexes": self.indexes,
                                   "config_fingerprint": self.config, "progress": self.progress,
                                   "projects": self.projects, "queues": self.queues}),
        }


def _record(page: str, value: object) -> dict:
    uid = identifier(page)
    rec = fields(value, "project path title edited parent_kind parent_id structure content rendered "
                 "converter links verified applied missing status")
    key = project_key(rec["project"])
    if rec["path"] != output_path(key, uid).as_posix():
        raise SyncError("state_schema")
    safe_title(rec["title"])
    if not isinstance(rec["edited"], str):
        raise SyncError("state_schema")
    try:
        if datetime.fromisoformat(rec["edited"]).utcoffset() is None:
            raise ValueError
    except ValueError:
        raise SyncError("state_schema") from None
    if rec["parent_kind"] == "workspace":
        if rec["parent_id"] is not None:
            raise SyncError("state_schema")
    elif rec["parent_kind"] in ("page_id", "block_id", "database_id", "data_source_id"):
        identifier(rec["parent_id"])
    else:
        raise SyncError("state_schema")
    for field in ("structure", "content", "rendered", "links"):
        checksum(rec[field])
    integer(rec["converter"])
    integer(rec["missing"], 2)
    if rec["status"] != ("missing_candidate" if rec["missing"] == 2 else "active"):
        raise SyncError("state_schema")
    timestamp(rec["verified"])
    timestamp(rec["applied"])
    return rec


def decode(raw: dict[Path, bytes], config: str) -> State:
    if not raw:
        return State(0, {}, {}, config, None, {}, {})
    if set(raw) != set(STATE_PATHS):
        raise SyncError("state_incomplete")
    intent = state_json(raw[INTENT])
    if intent.get("status") == "prepared":
        raise SyncError("recovery_required")
    fields(intent, "schema_version status revision")
    index = fields(state_json(raw[PAGE_INDEX]), "schema_version revision pages")
    sync = fields(state_json(raw[SYNC_STATE]),
                  "schema_version revision indexes config_fingerprint progress projects queues")
    revision = integer(index["revision"])
    for document in (index, sync, intent):
        if integer(document["schema_version"]) != 1 or integer(document["revision"]) != revision:
            raise SyncError("state_revision")
    if intent["status"] != "idle":
        raise SyncError("state_schema")
    if not all(isinstance(obj, dict) for obj in (index["pages"], sync["indexes"], sync["projects"], sync["queues"])):
        raise SyncError("state_schema")
    if len(index["pages"]) > 10_000:
        raise SyncError("state_size")
    for key, value in sync["indexes"].items():
        project_key(key)
        checksum(value)
    for key, value in sync["projects"].items():
        project_key(key)
        entry = fields(value, "generation completed reconciled reconciliation_started")
        if (entry["generation"] is None) != (entry["completed"] is None):
            raise SyncError("state_schema")
        if entry["generation"] is not None:
            checksum(entry["generation"])
        for name in ("completed", "reconciled", "reconciliation_started"):
            if entry[name] is not None:
                timestamp(entry[name])
    queued: set[UUID] = set()
    for key, queue in sync["queues"].items():
        project_key(key)
        if not isinstance(queue, list) or len(queue) > 1_000:
            raise SyncError("state_schema")
        for value in queue:
            uid = identifier(value)
            if uid in queued:
                raise SyncError("state_schema")
            queued.add(uid)
    if checksum(sync["config_fingerprint"]) != config:
        raise SyncError("state_config_changed")
    return State(revision, {page: _record(page, rec) for page, rec in index["pages"].items()},
                 sync["indexes"], config, sync["progress"], sync["projects"], sync["queues"])


def verify_outputs(root: Path, state: State, actual: dict[Path, bytes]) -> None:
    expected = {root / output_path(key): value for key, value in state.indexes.items()}
    expected.update({root / rec["path"]: rec["rendered"] for rec in state.records.values()})
    if expected != {path: digest(data) for path, data in actual.items()}:
        raise SyncError("state_output_mismatch")
