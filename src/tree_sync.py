from pathlib import Path
from uuid import UUID

from .config import Project, Settings
from .errors import SyncError
from .link_resolver import label, resolve
from .markdown_processor import parse_markdown, parse_metadata, render
from .page_discovery import Node, Source, Tree, discover, response
from .sync_engine import _PAGE_NAME, _read_managed
from .validator import Deadline, checked_entry, project_key, validate_output_path


def index_header(key: str) -> bytes:
    return f'---\nsource: "notion-index"\nproject: "{key}"\n---\n'.encode("ascii")


def render_index(project: Project, tree: Tree, legacy: int) -> bytes:
    children: dict[Node | None, list[Node]] = {}
    for node, parent in tree.nodes.items():
        children.setdefault(parent, []).append(node)
    lines = [f"# {label(project.display_name)}", "", "今回の完全探索で確認したページ",
             f"索引外に保持する旧ページ {legacy} 件", "", "## 設定ルート"]
    for root in sorted(project.root_ids):
        lines.append(f"- [[pages/{root.hex}|{label(tree.pages[root].title)}]]")
    lines.extend(("", "## 階層"))

    def walk(parent: Node | None, depth: int) -> None:
        for node in sorted(children.get(parent, [])):
            kind, identifier = node
            if kind == "page":
                text = f"[[pages/{identifier.hex}|{label(tree.pages[identifier].title)}]]"
            else:
                text = f"{kind} {identifier.hex}"
            lines.append("  " * depth + "- " + text)
            walk(node, depth + 1)

    walk(None, 0)
    return index_header(project.key) + ("\n" + "\n".join(lines) + "\n").encode("utf-8")


def current_outputs(root: Path, deadline: Deadline, settings: Settings,
                    *, transient: frozenset[Path] = frozenset()) -> dict[Path, bytes]:
    vaults = root / "vaults"
    validate_output_path(root, vaults / "placeholder" / "_NotionSync" / "_Index.md")
    current = {}
    total = 0

    def read(target: Path, data: bytes | None) -> None:
        nonlocal total
        if data is None:
            raise SyncError("output_changed")
        total += len(data)
        if total > settings.max_current_bytes:
            raise SyncError("current_size")
        current[target] = data

    if not vaults.exists():
        return current
    for directory in vaults.iterdir():
        deadline.remaining()
        # Validate the vault entry before inspecting any generated descendants.
        if checked_entry(directory, directory=True) is None:
            raise SyncError("output_changed")
        key = project_key(directory.name)
        managed = directory / "_NotionSync"
        index = managed / "_Index.md"
        validate_output_path(root, index)
        info = checked_entry(index, directory=False)
        if info is not None:
            if info.st_size > settings.max_markdown_bytes:
                raise SyncError("markdown_size")
            with index.open("rb") as file:
                data = file.read(settings.max_markdown_bytes + 1)
            if len(data) > settings.max_markdown_bytes or not data.startswith(index_header(key)):
                raise SyncError("output_not_managed")
            read(index, data)
        pages = managed / "pages"
        validate_output_path(root, pages / ("0" * 32 + ".md"))
        if not pages.exists():
            continue
        for target in pages.iterdir():
            deadline.remaining()
            if target in transient:
                continue
            if not _PAGE_NAME.fullmatch(target.name) or target.name != target.name.lower():
                raise SyncError("output_not_managed")
            validate_output_path(root, target)
            read(target, _read_managed(target, key, UUID(target.stem), settings.max_markdown_bytes))
    return current


def prepare(
    root: Path, projects: tuple[Project, ...], selected: str | None, settings: Settings,
    deadline: Deadline, source: Source,
) -> tuple[dict[Path, bytes], dict[Path, bytes], int, int]:
    current = current_outputs(root, deadline, settings)
    trees = discover(projects, source, deadline)
    if selected is not None and selected not in trees:
        raise SyncError("config_project_disabled")
    owners = {identifier: key for key, tree in trees.items() for identifier in tree.pages}
    for existing in current:
        if existing.parent.name == "pages":
            expected = owners.get(UUID(existing.stem))
            if expected is not None and existing.relative_to(root).parts[1] != expected:
                raise SyncError("project_move_pending")
    planned: dict[Path, bytes] = {}
    indexes: dict[Path, bytes] = {}
    page_count = 0
    for project in projects:
        tree = trees[project.key]
        ids = set(tree.pages)
        if selected is not None and project.key != selected:
            continue
        directory = root / "vaults" / project.key / "_NotionSync"
        for identifier, metadata in sorted(tree.pages.items()):
            deadline.remaining()
            before, markdown, after = source.read(str(identifier))
            if any(parse_metadata(response(value), identifier) != metadata for value in (before, after)):
                raise SyncError("page_changed")
            body = parse_markdown(markdown, identifier)
            output = render(project.key, identifier, metadata, resolve(body, ids),
                            settings.max_markdown_bytes)
            planned[directory / "pages" / f"{identifier.hex}.md"] = output
            page_count += 1
        legacy = sum(path.parent == directory / "pages" and path not in planned for path in current)
        indexes[directory / "_Index.md"] = render_index(project, tree, legacy)
    if discover(projects, source, deadline) != trees:
        raise SyncError("discovery_changed")
    if current_outputs(root, deadline, settings) != current:
        raise SyncError("output_changed")
    planned.update(indexes)
    total = sum(len(data) for data in current.values())
    for target, data in planned.items():
        deadline.remaining()
        validate_output_path(root, target)
        if len(data) > settings.max_markdown_bytes:
            raise SyncError("markdown_size")
        total += len(data) - len(current.get(target, b""))
    if total > settings.max_current_bytes:
        raise SyncError("current_size")
    changes = {target: data for target, data in planned.items() if current.get(target) != data}
    return changes, current, page_count, sum(tree.duplicates for tree in trees.values())
