import os
import json
import random
import time
from collections.abc import Callable, Mapping
from datetime import UTC
from email.message import Message
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from typing import BinaryIO, NoReturn, Protocol
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, OpenerDirector, ProxyHandler, Request
from urllib.request import build_opener as _urllib_opener

from .config import NOTION_VERSION, Settings
from .errors import SyncError
from .validator import Deadline, json_object, page_id

_BASE_URL = "https://api.notion.com/v1"
_ALLOWED_SUFFIXES = ("", "/markdown")
_ENDPOINTS = {
    "page": ("GET", "pages", ""),
    "markdown": ("GET", "pages", "/markdown"),
    "children": ("GET", "blocks", "/children"),
    "database": ("GET", "databases", ""),
    "data_source": ("GET", "data_sources", ""),
    "query": ("POST", "data_sources", "/query"),
}


class Opener(Protocol):
    def open(self, request: Request, timeout: float) -> BinaryIO: ...


class RejectRedirects(HTTPRedirectHandler):
    def http_error_302(
        self, req: Request, fp: BinaryIO, code: int, msg: str, headers: Message,
    ) -> NoReturn:
        raise HTTPError(req.full_url, code, "redirect refused", headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def build_opener() -> OpenerDirector:
    return _urllib_opener(ProxyHandler({}), RejectRedirects())


class NotionClient:
    """Sequential, read-only transport. The offline CLI does not instantiate it."""

    def __init__(
        self,
        settings: Settings,
        deadline: Deadline,
        *,
        opener: Opener | None = None,
        environ: Mapping[str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        wall_time: Callable[[], float] = time.time,
    ) -> None:
        token = (os.environ if environ is None else environ).get("NOTION_TOKEN", "")
        if not token or not token.isascii() or not token.isprintable() or any(char.isspace() for char in token):
            raise SyncError("notion_token")
        if settings.notion_version != NOTION_VERSION:
            raise SyncError("config_notion_version")
        self._token = token
        self._opener = build_opener() if opener is None else opener
        self._settings = settings
        self._deadline = deadline
        self._sleep = sleep
        self._jitter = jitter
        self._wall_time = wall_time
        self._next_request = deadline.now()

    def get_page(self, identifier: str) -> dict[str, object]:
        return self._get(identifier, "")

    def get_markdown(self, identifier: str) -> dict[str, object]:
        return self._get(identifier, "/markdown")

    def get_children(self, identifier: str, cursor: str | None = None) -> dict[str, object]:
        return self._request("children", identifier, cursor)

    def get_database(self, identifier: str) -> dict[str, object]:
        return self._request("database", identifier)

    def get_data_source(self, identifier: str) -> dict[str, object]:
        return self._request("data_source", identifier)

    def query_data_source(self, identifier: str, cursor: str | None = None) -> dict[str, object]:
        return self._request("query", identifier, cursor)

    def read(self, identifier: str) -> tuple[object, object, object]:
        before = self.get_page(identifier)
        markdown = self.get_markdown(identifier)
        after = self.get_page(identifier)
        return before, markdown, after

    def _pause(self, seconds: float) -> None:
        if seconds > 0:
            if seconds >= self._deadline.remaining():
                raise SyncError("deadline")
            self._sleep(seconds)

    def _retry_after(self, value: str | None) -> float:
        if not value:
            return 0.0
        value = value.strip()
        if value.isascii() and value.isdecimal():
            return float(value)
        try:
            timestamp = parsedate_to_datetime(value)
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
            return max(0.0, timestamp.timestamp() - self._wall_time())
        except (TypeError, ValueError, OverflowError, OSError):
            return 0.0

    def _check_response_deadline(self, request_end: float) -> None:
        self._deadline.remaining()
        if self._deadline.now() >= request_end:
            raise TimeoutError

    def _read_response(self, response: BinaryIO, request_end: float) -> dict[str, object]:
        limit = self._settings.response_limit
        contents = bytearray()
        while len(contents) <= limit:
            self._check_response_deadline(request_end)
            chunk = response.read1(min(65536, limit + 1 - len(contents)))
            self._check_response_deadline(request_end)
            if not chunk:
                if getattr(response, "length", None) not in (None, 0):
                    raise HTTPException
                result = json_object(bytes(contents), "api_response")
                self._check_response_deadline(request_end)
                return result
            contents.extend(chunk)
        raise SyncError("api_response_size")

    def _get(self, identifier: str, suffix: str) -> dict[str, object]:
        if suffix not in _ALLOWED_SUFFIXES:
            raise SyncError("api_endpoint")
        return self._request("markdown" if suffix else "page", identifier)

    def _request(self, endpoint: str, identifier: str, cursor: str | None = None) -> dict[str, object]:
        if endpoint not in _ENDPOINTS or (cursor is not None and endpoint not in ("children", "query")):
            raise SyncError("api_endpoint")
        method, collection, suffix = _ENDPOINTS[endpoint]
        canonical_id = page_id(identifier, "config_page_id")
        url = f"{_BASE_URL}/{collection}/{canonical_id}{suffix}"
        parameters: dict[str, int | str] = {"page_size": 100}
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor or not cursor.isprintable() or any(c.isspace() for c in cursor):
                raise SyncError("api_cursor")
            parameters["start_cursor"] = cursor
        data = None
        if endpoint == "children":
            url += "?" + urlencode(parameters)
        elif endpoint == "query":
            data = json.dumps(parameters).encode("utf-8")
        request = Request(url, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        request.add_unredirected_header("Authorization", f"Bearer {self._token}")
        request.add_header("Notion-Version", NOTION_VERSION)
        request.add_header("Accept", "application/json")
        for attempt in range(self._settings.max_retries + 1):
            self._pause(self._next_request - self._deadline.now())
            timeout = min(self._deadline.remaining(), self._settings.request_timeout_seconds)
            started = self._deadline.now()
            self._next_request = started + 1 / self._settings.requests_per_second
            retry_after = 0.0
            try:
                with self._opener.open(request, timeout=timeout) as response:
                    return self._read_response(response, started + timeout)
            except HTTPError as error:
                with error:
                    status = error.code
                    if status in (401, 403, 404):
                        raise SyncError(f"api_{status}") from None
                    if 300 <= status < 400:
                        raise SyncError("api_redirect") from None
                    if status in (429, 529):
                        category = "api_rate_limit"
                        retry_after = self._retry_after(error.headers.get("Retry-After"))
                    elif 500 <= status < 600:
                        category = "api_unavailable"
                    else:
                        raise SyncError("api_http") from None
            except (OSError, HTTPException):
                category = "api_unavailable"
            if attempt == self._settings.max_retries:
                raise SyncError(category)
            self._pause(max(retry_after, 2**attempt + self._jitter()))
        raise SyncError("api_unavailable")
