from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Protocol
from uuid import UUID

from .config import Project
from .errors import SyncError
from .markdown_processor import Metadata, parse_metadata
from .validator import Deadline, page_id

MAX_PAGES = 1_000
MAX_OBJECTS = 10_000
MAX_DEPTH = 64
MAX_LIST_REQUESTS = 1_000
_BLOCK_TYPES = frozenset("""
bookmark breadcrumb bulleted_list_item callout child_database child_page code column column_list
divider embed equation file heading_1 heading_2 heading_3 image link_preview link_to_page
numbered_list_item paragraph pdf quote synced_block table table_of_contents table_row
to_do toggle video audio
""".split())

Node = tuple[str, UUID]


class Source(Protocol):
    def get_page(self, identifier: str) -> object: ...
    def get_children(self, identifier: str, cursor: str | None = None) -> object: ...
    def get_database(self, identifier: str) -> object: ...
    def get_data_source(self, identifier: str) -> object: ...
    def query_data_source(self, identifier: str, cursor: str | None = None) -> object: ...
    def read(self, identifier: str) -> tuple[object, object, object]: ...


def response(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SyncError("discovery_response")
    status = value.get("request_status")
    if ("request_status" in value and (not isinstance(status, dict) or status.get("type") != "complete")
            or value.get("truncated", False) is not False
            or value.get("unknown_block_ids", []) != [] or value.get("warnings", []) != []):
        raise SyncError("discovery_incomplete")
    return value


def identity(value: object, kind: str) -> tuple[dict[str, object], UUID]:
    item = response(value)
    if item.get("object") != kind:
        raise SyncError("discovery_response")
    if item.get("archived", False) is not False or item.get("in_trash", False) is not False:
        raise SyncError("discovery_unavailable")
    return item, page_id(item.get("id"), "discovery_id")


def parent_of(item: dict[str, object]) -> Node:
    parent = response(item.get("parent"))
    kind = parent.get("type")
    if kind not in ("page_id", "block_id", "database_id", "data_source_id"):
        raise SyncError("discovery_parent")
    return kind.removesuffix("_id"), page_id(parent.get(kind), "discovery_parent")


@dataclass
class Tree:
    nodes: dict[Node, Node | None] = field(default_factory=dict)
    pages: dict[UUID, Metadata] = field(default_factory=dict)
    blocks: dict[UUID, tuple[str, bool]] = field(default_factory=dict)
    duplicates: int = 0


class Discovery:
    def __init__(self, source: Source, deadline: Deadline) -> None:
        self.source = source
        self.deadline = deadline
        self.owners: dict[UUID, tuple[str, str]] = {}
        self.active: set[Node] = set()
        self.page_count = 0

    def lists(self, node: Node, *, query: bool = False) -> Iterator[object]:
        cursor = None
        seen: set[str] = set()
        fetch = self.source.query_data_source if query else self.source.get_children
        for _ in range(MAX_LIST_REQUESTS):
            self.deadline.remaining()
            listing = response(fetch(str(node[1]), cursor))
            more, following, items = listing.get("has_more"), listing.get("next_cursor"), listing.get("results")
            if (listing.get("object") != "list" or type(more) is not bool
                    or "next_cursor" not in listing or not isinstance(items, list)):
                raise SyncError("discovery_response")
            if not more and following is not None:
                raise SyncError("discovery_cursor")
            if more and (not isinstance(following, str) or not following or not following.isprintable()
                         or any(c.isspace() for c in following) or following in seen or not items):
                raise SyncError("discovery_cursor")
            yield from items
            if not more:
                return
            seen.add(following)
            cursor = following
        raise SyncError("discovery_limit")

    def visit(self, project: Project, tree: Tree, node: Node, parent: Node | None, depth: int,
              *, block_children: bool = True, listed: Metadata | None = None) -> None:
        self.deadline.remaining()
        kind, identifier = node
        if depth > MAX_DEPTH:
            raise SyncError("discovery_limit")
        if node in self.active:
            raise SyncError("discovery_cycle")
        owner = self.owners.get(identifier)
        if owner is not None and owner != (project.key, kind):
            raise SyncError("discovery_ownership")
        if node in tree.nodes:
            known = tree.nodes[node]
            if parent is not None and known != parent:
                metadata = tree.pages.get(identifier)
                if known is not None or metadata is None or (metadata.parent_kind, metadata.parent_id) != (
                        parent[0] + "_id", parent[1]):
                    raise SyncError("discovery_parent")
                tree.nodes[node] = parent
            if listed is not None and listed != tree.pages.get(identifier):
                raise SyncError("page_changed")
            tree.duplicates += 1
            return
        if len(self.owners) >= MAX_OBJECTS:
            raise SyncError("discovery_limit")
        self.owners[identifier] = project.key, kind
        tree.nodes[node] = parent
        self.active.add(node)
        try:
            if kind == "page":
                self.page_count += 1
                if self.page_count > MAX_PAGES:
                    raise SyncError("discovery_limit")
                meta = parse_metadata(response(self.source.get_page(str(identifier))), identifier)
                if parent is not None and (meta.parent_kind, meta.parent_id) != (parent[0] + "_id", parent[1]):
                    raise SyncError("discovery_parent")
                if listed is not None and listed != meta:
                    raise SyncError("page_changed")
                tree.pages[identifier] = meta
            if kind == "database":
                self.database(project, tree, node, parent, depth)
            elif kind == "data_source":
                item, received = identity(self.source.get_data_source(str(identifier)), kind)
                if received != identifier or parent_of(item) != parent:
                    raise SyncError("discovery_parent")
                for value in self.lists(node, query=True):
                    page, pid = identity(value, "page")
                    self.visit(project, tree, ("page", pid), node, depth + 1, listed=parse_metadata(page, pid))
            elif block_children:
                for value in self.lists(node):
                    self.block(project, tree, value, node, depth + 1)
        finally:
            self.active.remove(node)

    def database(self, project: Project, tree: Tree, node: Node, parent: Node | None, depth: int) -> None:
        item, received = identity(self.source.get_database(str(node[1])), "database")
        if received != node[1] or parent_of(item) != parent:
            raise SyncError("discovery_parent")
        sources = item.get("data_sources")
        if not isinstance(sources, list) or not sources:
            raise SyncError("discovery_response")
        for value in sources:
            identifier = page_id(response(value).get("id"), "discovery_id")
            self.visit(project, tree, ("data_source", identifier), node, depth + 1)

    def block(self, project: Project, tree: Tree, value: object, parent: Node, depth: int) -> None:
        item, identifier = identity(value, "block")
        kind, children = item.get("type"), item.get("has_children")
        if not isinstance(kind, str) or not isinstance(item.get(kind), dict) or type(children) is not bool:
            raise SyncError("discovery_response")
        if parent_of(item) != parent:
            raise SyncError("discovery_parent")
        if kind not in _BLOCK_TYPES:
            raise SyncError("discovery_incomplete")
        shape = kind, children
        if tree.blocks.setdefault(identifier, shape) != shape:
            raise SyncError("discovery_changed")
        if kind in ("child_page", "child_database"):
            self.visit(project, tree, (kind.removeprefix("child_"), identifier), parent, depth)
            return
        if kind in ("link_to_page", "link_preview"):
            if children:
                raise SyncError("discovery_incomplete")
        if kind == "synced_block" and item[kind].get("synced_from") is not None:
            raise SyncError("discovery_incomplete")
        self.visit(project, tree, ("block", identifier), parent, depth, block_children=children)


def discover(projects: tuple[Project, ...], source: Source, deadline: Deadline) -> dict[str, Tree]:
    scan = Discovery(source, deadline)
    result = {}
    for project in projects:
        tree = Tree()
        for identifier in sorted(project.root_ids):
            scan.visit(project, tree, ("page", identifier), None, 0)
        for node in tree.nodes:
            visited: set[Node] = set()
            while node is not None:
                if node in visited:
                    raise SyncError("discovery_cycle")
                if len(visited) > MAX_DEPTH:
                    raise SyncError("discovery_limit")
                visited.add(node)
                node = tree.nodes[node]
        result[project.key] = tree
    return result
