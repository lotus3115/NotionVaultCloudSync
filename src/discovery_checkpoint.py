"""Persistent DFS for fixture discovery. Requests are committed one task at a time."""

import re
from dataclasses import asdict, dataclass
from uuid import UUID

from . import page_discovery as rules
from .errors import SyncError
from .markdown_processor import Metadata, parse_metadata
from .state_manager import canonical, checksum, digest, fields, identifier, integer, safe_title
from .validator import page_id

CONTRACT = 1
KINDS = ("page", "block", "database", "data_source")


def _node(value):
    if not isinstance(value, list) or len(value) != 2 or value[0] not in KINDS:
        raise SyncError("state_checkpoint_invalid")
    return value[0], identifier(value[1])


def _pair(node):
    return None if node is None else [node[0], str(node[1])]


def _cursor(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._~+\-=]{1,512}", value):
        raise SyncError("discovery_cursor")
    return value


def _metadata(value):
    data = fields(value, "title last_edited_time parent_kind parent_id")
    if data["parent_kind"] == "workspace":
        if data["parent_id"] is not None:
            raise SyncError("state_checkpoint_invalid")
    else:
        identifier(data["parent_id"])
    return parse_metadata({
        "object": "page", "id": "00000000-0000-0000-0000-000000000001",
        "last_edited_time": data["last_edited_time"],
        "parent": {"type": data["parent_kind"], str(data["parent_kind"]): (
            True if data["parent_kind"] == "workspace" and data["parent_id"] is None else data["parent_id"])},
        "properties": {"Name": {"type": "title", "title": [{"plain_text": safe_title(data["title"])}]}},
    }, UUID(int=1))


def _meta_row(meta):
    return None if meta is None else asdict(meta) | {
        "parent_id": None if meta.parent_id is None else str(meta.parent_id),
    }


@dataclass(frozen=True)
class Task:
    project: str
    node: rules.Node
    parent: rules.Node | None
    depth: int
    stage: str = "visit"
    cursor: str | None = None
    seen: tuple[str, ...] = ()
    listed: Metadata | None = None
    shape: tuple[str, bool] | None = None

    def row(self):
        return [self.project, _pair(self.node), _pair(self.parent), self.depth, self.stage,
                self.cursor, list(self.seen), _meta_row(self.listed), self.shape]


def _shape(value):
    if (not isinstance(value, list) or len(value) != 2 or value[0] not in rules._BLOCK_TYPES
            or type(value[1]) is not bool):
        raise SyncError("state_checkpoint_invalid")
    return tuple(value)


def _task(row, keys):
    if (not isinstance(row, list) or len(row) != 9 or row[0] not in keys
            or row[4] not in ("visit", "exit", "list") or not isinstance(row[6], list)):
        raise SyncError("state_checkpoint_invalid")
    key, node, parent, depth, stage, cursor, seen, listed, shape = row
    kind, uid = _node(node)
    depth = integer(depth, rules.MAX_DEPTH + 1)
    remembered = tuple(_cursor(item) for item in seen)
    if (len(remembered) >= rules.MAX_LIST_REQUESTS or len(set(remembered)) != len(remembered)
            or cursor != (remembered[-1] if remembered else None)
            or (stage != "list" and (cursor is not None or remembered))
            or (stage != "visit" and (listed is not None or shape is not None))
            or (stage == "list" and kind == "database")
            or (listed is not None and kind != "page")
            or (stage == "visit" and kind == "block" and shape is None)):
        raise SyncError("state_checkpoint_invalid")
    return Task(key, (kind, uid), None if parent is None else _node(parent), depth, stage, cursor, remembered,
                None if listed is None else _metadata(listed), None if shape is None else _shape(shape))


class Pass:
    def __init__(self, projects):
        self.trees = {project.key: rules.Tree() for project in projects}
        self.roots = {(project.key, ("page", uid)) for project in projects for uid in project.root_ids}
        self.tasks = [Task(key, node, None, 0) for key, node in sorted(self.roots, reverse=True)]
        self.owners = {}
        self.active = []
        self.requests = 0
        self.pages = 0
        self.lists = {}

    def row(self):
        return {
            "tasks": [task.row() for task in self.tasks],
            "active": [[key, _pair(node)] for key, node in self.active],
            "owners": [[str(uid), key, kind] for uid, (key, kind) in sorted(self.owners.items())],
            "requests": self.requests, "pages": self.pages, "objects": len(self.owners),
            "lists": [[key, _pair(node), count] for (key, node), count in sorted(self.lists.items())],
            "trees": {key: {
                "nodes": [[_pair(node), _pair(parent)] for node, parent in tree.nodes.items()],
                "pages": [[str(uid), _meta_row(meta)] for uid, meta in tree.pages.items()],
                "blocks": [[str(uid), shape] for uid, shape in tree.blocks.items()],
                "duplicates": tree.duplicates,
            } for key, tree in self.trees.items()},
        }

    @classmethod
    def restore(cls, projects, value):
        scan = cls(projects)
        row = fields(value, "tasks active owners requests pages objects trees lists")
        keys = set(scan.trees)
        trees = fields(row["trees"], " ".join(keys))
        if not all(isinstance(row[key], list) for key in ("tasks", "active", "owners")):
            raise SyncError("state_checkpoint_invalid")
        if len(row["tasks"]) > 2 * rules.MAX_OBJECTS + 2 * rules.MAX_DEPTH:
            raise SyncError("state_checkpoint_invalid")
        for key, data in trees.items():
            source = fields(data, "nodes pages blocks duplicates")
            tree = scan.trees[key]
            for value, parent in source["nodes"]:
                node = _node(value)
                if node[1] in scan.owners:
                    raise SyncError("state_checkpoint_invalid")
                tree.nodes[node] = None if parent is None else _node(parent)
                scan.owners[node[1]] = (key, node[0])
            for uid, metadata in source["pages"]:
                uid = identifier(uid)
                if uid in tree.pages or ("page", uid) not in tree.nodes:
                    raise SyncError("state_checkpoint_invalid")
                tree.pages[uid] = _metadata(metadata)
            for uid, shape in source["blocks"]:
                uid = identifier(uid)
                if uid in tree.blocks or uid not in scan.owners or scan.owners[uid][0] != key:
                    raise SyncError("state_checkpoint_invalid")
                tree.blocks[uid] = _shape(shape)
            if {uid for kind, uid in tree.nodes if kind == "page"} != set(tree.pages):
                raise SyncError("state_checkpoint_invalid")
            for node, parent in tree.nodes.items():
                if parent is None and (key, node) not in scan.roots:
                    raise SyncError("state_checkpoint_invalid")
                if parent is not None and parent not in tree.nodes:
                    raise SyncError("state_checkpoint_invalid")
                if node[0] == "page" and parent is not None:
                    scan._parent(tree.pages[node[1]], parent)
            tree.duplicates = integer(source["duplicates"], 10_000_000)
        scan.tasks = [_task(task, keys) for task in row["tasks"]]
        scan.active = [(key, _node(node)) for key, node in row["active"]]
        exits = [task for task in scan.tasks if task.stage == "exit"]
        if scan.active != [(task.project, task.node) for task in exits]:
            raise SyncError("state_checkpoint_invalid")
        if len(set(scan.active)) != len(scan.active) or len(scan.active) > rules.MAX_DEPTH + 1:
            raise SyncError("state_checkpoint_invalid")
        for previous, child in zip(exits, exits[1:]):
            if child.project != previous.project or child.parent != previous.node or child.depth != previous.depth + 1:
                raise SyncError("state_checkpoint_invalid")
        for key, node, count in row["lists"]:
            node = _node(node)
            if (key not in keys or node not in scan.trees[key].nodes or node[0] == "database"
                    or (key, node) in scan.lists or integer(count, rules.MAX_LIST_REQUESTS) == 0):
                raise SyncError("state_checkpoint_invalid")
            scan.lists[key, node] = count
        for task in scan.tasks:
            tree = scan.trees[task.project]
            if (task.parent is None and (task.project, task.node) not in scan.roots
                    or task.parent is not None and task.parent not in tree.nodes
                    or task.stage != "visit" and (task.project, task.node) not in scan.active
                    or task.stage == "list" and len(task.seen) != scan.lists.get((task.project, task.node), 0)):
                raise SyncError("state_checkpoint_invalid")
        scan.pages = sum(len(tree.pages) for tree in scan.trees.values())
        scan.requests = integer(row["requests"], rules.MAX_OBJECTS * (rules.MAX_LIST_REQUESTS + 1))
        if (scan.pages != integer(row["pages"], rules.MAX_PAGES)
                or len(scan.owners) != integer(row["objects"], rules.MAX_OBJECTS)
                or row["owners"] != scan.row()["owners"]
                or scan.requests != sum(scan.lists.values()) + sum(kind != "block" for _, kind in scan.owners.values())):
            raise SyncError("state_checkpoint_invalid")
        scan._check_graph()
        return scan

    def verify_graph(self):
        self._check_graph()

    def _check_graph(self):
        for tree in self.trees.values():
            for node in tree.nodes:
                ancestry = set()
                while node is not None:
                    if node in ancestry:
                        raise SyncError("discovery_cycle")
                    if len(ancestry) >= rules.MAX_DEPTH:
                        raise SyncError("discovery_limit")
                    ancestry.add(node)
                    node = tree.nodes[node]


    @staticmethod
    def _parent(meta, parent):
        if parent is not None and (meta.parent_kind, meta.parent_id) != (parent[0] + "_id", parent[1]):
            raise SyncError("discovery_parent")

    def step(self, request):
        task = self.tasks[-1]
        project, node, parent, depth = task.project, task.node, task.parent, task.depth
        kind, uid = node
        tree = self.trees[project]
        if task.stage == "exit":
            if self.active.pop() != (project, node):
                raise SyncError("state_checkpoint_invalid")
            self.tasks.pop()
            return
        if task.stage == "list":
            if self.lists.get((project, node), 0) >= rules.MAX_LIST_REQUESTS:
                raise SyncError("discovery_limit")
            children = self.list_tasks(task, request)
            self.lists[project, node] = self.lists.get((project, node), 0) + 1
            self.tasks.pop()
            self.tasks.extend(reversed(children))
            return
        if depth > rules.MAX_DEPTH:
            raise SyncError("discovery_limit")
        if (project, node) in self.active:
            raise SyncError("discovery_cycle")
        owner = self.owners.get(uid)
        if owner is not None and owner != (project, kind):
            raise SyncError("discovery_ownership")
        if node in tree.nodes:
            if parent is not None and tree.nodes[node] != parent:
                if kind != "page" or tree.nodes[node] is not None:
                    raise SyncError("discovery_parent")
                self._parent(tree.pages[uid], parent)
                tree.nodes[node] = parent
            if task.listed is not None and task.listed != tree.pages.get(uid):
                raise SyncError("page_changed")
            if task.shape is not None and tree.blocks.setdefault(uid, task.shape) != task.shape:
                raise SyncError("discovery_changed")
            tree.duplicates += 1
            self.tasks.pop()
            return
        if len(self.owners) >= rules.MAX_OBJECTS or (kind == "page" and self.pages >= rules.MAX_PAGES):
            raise SyncError("discovery_limit")
        meta = None
        if kind == "page":
            meta = parse_metadata(rules.response(request("get_page", str(uid))), uid)
            safe_title(meta.title)
            self._parent(meta, parent)
            if task.listed is not None and task.listed != meta:
                raise SyncError("page_changed")
        children = []
        if kind in ("database", "data_source"):
            item, received = rules.identity(request("get_" + kind, str(uid)), kind)
            if received != uid or rules.parent_of(item) != parent:
                raise SyncError("discovery_parent")
            if kind == "database":
                sources = item.get("data_sources")
                if not isinstance(sources, list) or not sources:
                    raise SyncError("discovery_response")
                children = [Task(project, ("data_source", page_id(rules.response(entry).get("id"),
                                                                  "discovery_id")), node, depth + 1)
                            for entry in sources]
        if kind in ("page", "data_source") or (kind == "block" and task.shape[1]):
            children = [Task(project, node, parent, depth, "list")]
        tree.nodes[node] = parent
        self.owners[uid] = project, kind
        if meta is not None:
            self.pages += 1
            tree.pages[uid] = meta
        if task.shape is not None:
            tree.blocks[uid] = task.shape
        self.tasks.pop()
        if children:
            self.active.append((project, node))
            self.tasks.append(Task(project, node, parent, depth, "exit"))
            self.tasks.extend(reversed(children))

    def list_tasks(self, task, request):
        kind, uid = task.node
        query = kind == "data_source"
        listing = rules.response(request("query_data_source" if query else "get_children", str(uid), task.cursor))
        more, following, items = listing.get("has_more"), listing.get("next_cursor"), listing.get("results")
        if (listing.get("object") != "list" or type(more) is not bool
                or "next_cursor" not in listing or not isinstance(items, list)):
            raise SyncError("discovery_response")
        if (not more and following is not None) or (more and (_cursor(following) in task.seen or not items)):
            raise SyncError("discovery_cursor")
        if more and len(task.seen) + 1 >= rules.MAX_LIST_REQUESTS:
            raise SyncError("discovery_limit")
        result = []
        for value in items:
            item, uid = rules.identity(value, "page" if query else "block")
            if query:
                meta = parse_metadata(item, uid)
                safe_title(meta.title)
                self._parent(meta, task.node)
                child, shape = "page", None
            else:
                meta = None
                block, children = item.get("type"), item.get("has_children")
                if not isinstance(block, str) or not isinstance(item.get(block), dict) or type(children) is not bool:
                    raise SyncError("discovery_response")
                if rules.parent_of(item) != task.node:
                    raise SyncError("discovery_parent")
                if (block not in rules._BLOCK_TYPES or (block in ("link_to_page", "link_preview") and children)
                        or (block == "synced_block" and item[block].get("synced_from") is not None)):
                    raise SyncError("discovery_incomplete")
                child = block.removeprefix("child_") if block in ("child_page", "child_database") else "block"
                shape = block, children
            result.append(Task(task.project, (child, uid), task.node, task.depth + 1, listed=meta, shape=shape))
        if more:
            result.append(Task(task.project, task.node, task.parent, task.depth, "list",
                               following, task.seen + (following,)))
        return result


def verified_trees(first, second):
    if first.tasks or second is None or second.tasks:
        raise SyncError("state_checkpoint_invalid")
    if (first.trees != second.trees
            or any(list(tree.nodes) != list(second.trees[key].nodes) for key, tree in first.trees.items())):
        raise SyncError("discovery_changed")
    return first.trees


def snapshot(first, verify):
    value = {"contract": CONTRACT, "first": first.row(), "verify": None if verify is None else verify.row()}
    return value | {"integrity": digest(canonical(value))}


def restore(projects, value):
    try:
        row = fields(value, "contract first verify integrity")
        data = {key: item for key, item in row.items() if key != "integrity"}
        if integer(row["contract"]) != CONTRACT or checksum(row["integrity"]) != digest(canonical(data)):
            raise SyncError("state_checkpoint_invalid")
        first = Pass.restore(projects, row["first"])
        verify = None if row["verify"] is None else Pass.restore(projects, row["verify"])
        if verify is not None and first.tasks:
            raise SyncError("state_checkpoint_invalid")
        return first, verify
    except (TypeError, ValueError, KeyError, AttributeError, SyncError):
        raise SyncError("state_checkpoint_invalid") from None
