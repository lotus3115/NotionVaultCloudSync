from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from .errors import SyncError
from .validator import page_id, project_key, read_json

NOTION_VERSION = "2026-03-11"
_MIB = 1024 * 1024


@dataclass(frozen=True)
class Settings:
    notion_version: str = NOTION_VERSION
    max_runtime_seconds: int = 120
    request_timeout_seconds: int = 15
    max_retries: int = 2
    requests_per_second: int = 1
    reconciliation_days: int = 7
    max_markdown_bytes: int = 5 * _MIB
    max_current_bytes: int = 100 * _MIB

    @property
    def response_limit(self) -> int:
        # Reserve room for JSON escapes, metadata and error framing.
        return 6 * self.max_markdown_bytes + _MIB


@dataclass(frozen=True)
class Project:
    key: str
    root_ids: tuple[UUID, ...]
    enabled: bool
    display_name: str = ""


def _read_config(path: Path) -> dict[str, object]:
    try:
        data = read_json(path, _MIB, "config_json")
    except OSError:
        raise SyncError("config_read") from None
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise SyncError("config_schema")
    return data


def load_settings(path: Path) -> Settings:
    data = _read_config(path)
    data.pop("schema_version")
    if data.pop("notion_version", None) != NOTION_VERSION:
        raise SyncError("config_notion_version")
    bounds = {
        "max_runtime_seconds": (1, 120),
        "request_timeout_seconds": (1, 15),
        "max_retries": (0, 2),
        "requests_per_second": (1, 1),
        "reconciliation_days": (7, 7),
        "max_markdown_bytes": (1, 5 * _MIB),
        "max_current_bytes": (1, 100 * _MIB),
    }
    if set(data) != set(bounds):
        raise SyncError("config_settings")
    values: dict[str, int] = {}
    for name, (minimum, maximum) in bounds.items():
        value = data[name]
        if type(value) is not int or not minimum <= value <= maximum:
            raise SyncError("config_settings")
        values[name] = value
    return Settings(**values)


def _load_projects(path: Path) -> dict[str, Project]:
    data = _read_config(path)
    entries = data.get("projects")
    if set(data) != {"schema_version", "projects"} or not isinstance(entries, list):
        raise SyncError("config_projects")
    projects: dict[str, Project] = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"key", "display_name", "root_page_ids", "enabled"}:
            raise SyncError("config_projects")
        key = project_key(entry["key"])
        if key in projects:
            raise SyncError("config_duplicate_project")
        if not isinstance(entry["display_name"], str) or not entry["display_name"].strip():
            raise SyncError("config_projects")
        if not isinstance(entry["root_page_ids"], list) or type(entry["enabled"]) is not bool:
            raise SyncError("config_projects")
        roots = tuple(page_id(item, "config_page_id") for item in entry["root_page_ids"])
        if len(roots) != len(set(roots)):
            raise SyncError("config_duplicate_root")
        projects[key] = Project(key, roots, entry["enabled"], entry["display_name"])
    return projects


def load_projects(path: Path) -> tuple[Project, ...]:
    projects = tuple(project for project in _load_projects(path).values() if project.enabled)
    if not projects or any(not project.root_ids for project in projects):
        raise SyncError("config_projects")
    roots = [root for project in projects for root in project.root_ids]
    if len(roots) != len(set(roots)):
        raise SyncError("config_duplicate_root")
    return tuple(sorted(projects, key=lambda project: project.key))


def load_project(path: Path, selected: str) -> Project:
    selected = project_key(selected)
    projects = _load_projects(path)
    enabled = [project for project in projects.values() if project.enabled]
    if len(enabled) > 1 or (enabled and len(enabled[0].root_ids) != 1):
        raise SyncError("config_single_page_only")
    if not enabled or enabled[0].key != selected:
        raise SyncError("config_project_disabled")
    return enabled[0]
