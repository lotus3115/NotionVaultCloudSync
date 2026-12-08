import html
import json
import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from .errors import SyncError
from .validator import page_id

_UNKNOWN = re.compile(r"<\s*/?\s*unknown\b", re.IGNORECASE)
_URL_QUERY = re.compile(r"(?:https?:)?//[^\s<>\"']*\?", re.IGNORECASE)
_EDITED_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", re.ASCII)
_PARENT_TYPES = {"page_id", "block_id", "database_id", "data_source_id"}


@dataclass(frozen=True)
class Metadata:
    title: str
    last_edited_time: str
    parent_kind: str
    parent_id: UUID | None


def _object(value: object, category: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SyncError(category)
    return value


def _title(page: dict[str, object]) -> str:
    properties = _object(page.get("properties"), "api_metadata")
    titles = [
        value.get("title") for value in properties.values()
        if isinstance(value, dict) and value.get("type") == "title"
    ]
    if len(titles) != 1 or not isinstance(titles[0], list):
        raise SyncError("api_metadata")
    parts: list[str] = []
    for item in titles[0]:
        value = _object(item, "api_metadata").get("plain_text")
        if not isinstance(value, str):
            raise SyncError("api_metadata")
        parts.append(value)
    return "".join(parts)


def parse_metadata(value: object, identifier: UUID) -> Metadata:
    page = _object(value, "api_metadata")
    if page.get("object") != "page" or page_id(page.get("id"), "api_metadata") != identifier:
        raise SyncError("api_metadata")
    for field in ("archived", "in_trash"):
        if page.get(field, False) is not False:
            raise SyncError("api_page_unavailable")
    edited = page.get("last_edited_time")
    if not isinstance(edited, str) or not _EDITED_TIME.fullmatch(edited):
        raise SyncError("api_metadata")
    try:
        datetime.fromisoformat(edited)
    except ValueError:
        raise SyncError("api_metadata") from None

    parent = _object(page.get("parent"), "api_metadata")
    kind = parent.get("type")
    if kind == "workspace" and parent.get("workspace") is True:
        parent_id = None
    elif isinstance(kind, str) and kind in _PARENT_TYPES:
        parent_id = page_id(parent.get(kind), "api_metadata")
    else:
        raise SyncError("api_metadata")
    return Metadata(_title(page), edited, kind, parent_id)


def parse_markdown(value: object, identifier: UUID) -> str:
    response = _object(value, "api_response")
    if response.get("object") != "page_markdown" or page_id(response.get("id"), "api_response") != identifier:
        raise SyncError("api_response")
    body = response.get("markdown")
    truncated = response.get("truncated")
    unknown = response.get("unknown_block_ids")
    warnings = response.get("warnings", [])
    if not isinstance(body, str) or type(truncated) is not bool or not isinstance(unknown, list):
        raise SyncError("api_response")
    if truncated or unknown or warnings != [] or _UNKNOWN.search(html.unescape(body)):
        raise SyncError("api_incomplete")
    return body


def render(project: str, identifier: UUID, metadata: Metadata, body: str, limit: int) -> bytes:
    # Hold back query URLs in P1 until attachments can be converted safely.
    for value in (metadata.title, body):
        if _URL_QUERY.search(html.unescape(value).replace(r"\?", "?")):
            raise SyncError("url_query")
        if "\0" in value:
            raise SyncError("markdown_invalid")
    quoted = {
        "title": metadata.title,
        "project": project,
        "notion_id": str(identifier),
        "notion_url": f"https://www.notion.so/{identifier.hex}",
        "notion_last_edited_time": metadata.last_edited_time,
        "parent_notion_id": str(metadata.parent_id) if metadata.parent_id is not None else None,
        "source": "notion",
    }
    # Escape characters YAML treats as line separators even inside quotes.
    lines = [
        f"{name}: " + json.dumps(value, ensure_ascii=False).replace("\x85", r"\u0085")
        .replace("\u2028", r"\u2028").replace("\u2029", r"\u2029")
        for name, value in quoted.items()
    ]
    frontmatter = "---\n" + "\n".join(lines) + "\n---\n"
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    text = frontmatter + ("\n" + normalized + ("" if normalized.endswith("\n") else "\n") if normalized else "")
    try:
        output = text.encode("utf-8")
    except UnicodeEncodeError:
        raise SyncError("markdown_invalid") from None
    if len(output) > limit:
        raise SyncError("markdown_size")
    return output
