from pathlib import Path

from .errors import SyncError
from .validator import json_object
from hashlib import sha256


class FixtureSource:
    def __init__(self, path: Path) -> None:
        self.path = path
        raw = self._read()
        data = json_object(raw, "fixture_json")
        self.fingerprint = sha256(raw).hexdigest()
        groups = {"pages", "children", "databases", "data_sources", "queries"}
        if (set(data) != groups | {"schema_version"} or type(data["schema_version"]) is not int
                or data["schema_version"] != 1 or any(not isinstance(data[group], dict) for group in groups)):
            raise SyncError("fixture_schema")
        self.data = data

    def _read(self) -> bytes:
        limit = 100 * 1024 * 1024
        with self.path.open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise SyncError("fixture_json")
        return raw

    def verify_fingerprint(self) -> None:
        if sha256(self._read()).hexdigest() != self.fingerprint:
            raise SyncError("fixture_changed")

    def _lookup(self, group: str, identifier: str, key: str | None = None) -> object:
        entry = self.data[group].get(identifier)
        if key is not None:
            entry = entry.get(key) if isinstance(entry, dict) else None
        if entry is None:
            raise SyncError("fixture_missing")
        if isinstance(entry, dict) and set(entry) == {"error"}:
            status = entry["error"]
            if type(status) is int and status in (401, 403, 404):
                raise SyncError(f"api_{status}")
            raise SyncError("fixture_schema")
        return entry

    def get_page(self, identifier: str) -> object:
        return self._lookup("pages", identifier, "discovery")

    def read(self, identifier: str) -> tuple[object, object, object]:
        return (
            self._lookup("pages", identifier, "before"),
            self._lookup("pages", identifier, "markdown"),
            self._lookup("pages", identifier, "after"),
        )

    def get_children(self, identifier: str, cursor: str | None = None) -> object:
        return self._lookup("children", identifier, cursor or "")

    def get_database(self, identifier: str) -> object:
        return self._lookup("databases", identifier)

    def get_data_source(self, identifier: str) -> object:
        return self._lookup("data_sources", identifier)

    def query_data_source(self, identifier: str, cursor: str | None = None) -> object:
        return self._lookup("queries", identifier, cursor or "")
