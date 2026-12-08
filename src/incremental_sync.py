"""Offline P3 planning and local batch verification."""

from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from .batch_publish import publish, validate_targets
from .config import Project, Settings
from .discovery_checkpoint import Pass, restore, snapshot, verified_trees
from .errors import SyncError
from .fixture_source import FixtureSource
from .link_resolver import resolve
from .markdown_processor import parse_markdown, parse_metadata, render
from .page_discovery import Source, Tree, response
from .state_manager import (INTENT, STATE_PATHS, canonical, checksum, decode, digest,
                            fields, file_stamp, idle, integer, output_path, read_bytes, safe_title, state_json, timestamp,
                            verify_outputs)
from .tree_sync import current_outputs, render_index
from .validator import Deadline, checked_entry, validate_output_path

CONVERTER = 1
MIB = 1024 * 1024
BATCH_PAGES = 5
BATCH_PAYLOAD = 20 * MIB
STAGING_LIMIT = 64 * MIB


def fits_payload(current: int, candidate: int) -> bool:
    return current + candidate <= BATCH_PAYLOAD


def check_staging(payload_bytes: int, intent_bytes: int, targets: int) -> None:
    """Reserve space for both copies and all transient versions of the intent."""
    evidence_bytes = 512 * targets
    if 2 * payload_bytes + 3 * (intent_bytes + evidence_bytes) > STAGING_LIMIT:
        raise SyncError("staging_size")


def _publication_plan(root, state, planned, actual, raw, old_intent, config, fixture,
                      deadline, settings):
    """Build and fully budget one candidate publication without touching disk."""
    proposed_outputs = actual | planned
    verify_outputs(root, state, proposed_outputs)
    if (any(len(data) > settings.max_markdown_bytes for data in proposed_outputs.values())
            or sum(map(len, proposed_outputs.values())) > settings.max_current_bytes):
        raise SyncError("current_size")
    revised = state.revision + 1
    payload = state.encode(revised)
    intended = planned | {root / path: data for path, data in payload.items()}
    current = actual | {root / path: data for path, data in raw.items()}
    finished = canonical(idle(revised))
    if old_intent is not None:
        current[root / INTENT] = old_intent
    before_after = {}
    for path, value in intended.items():
        info = checked_entry(path, directory=False)
        if (info is None) != (path not in current):
            raise SyncError("output_changed")
        before_after[path.relative_to(root).as_posix()] = {
            "before": None if path not in current else digest(current[path]), "after": digest(value),
            "identity": None if info is None else file_stamp(info), "after_identity": None,
        }
    prepared = canonical({"schema_version": 1, "status": "prepared", "base_revision": state.revision,
                          "target_revision": revised, "config": config, "fixture": fixture,
                          "root": root_identity(root), "files": before_after})
    check_staging(sum(len(value) + len(current.get(path, b"")) for path, value in intended.items()),
                  len(prepared) + len(finished) + len(raw.get(INTENT, b"")), len(before_after))
    return revised, payload, intended, current, prepared, finished


def _fingerprint(projects: tuple[Project, ...], settings: Settings) -> str:
    return digest(canonical({
        "projects": [[p.key, p.display_name, sorted(str(root) for root in p.root_ids)] for p in projects],
        "settings": asdict(settings),
    }))


def root_identity(root: Path) -> str:
    info = root.stat()
    return digest(canonical([str(root), info.st_dev, info.st_ino]))


def _structure(tree: Tree, page: UUID) -> str:
    items = []
    for (kind, identifier), parent in tree.nodes.items():
        ancestor = parent
        while ancestor is not None and ancestor[0] != "page":
            ancestor = tree.nodes[ancestor]
        if identifier == page or (ancestor is not None and ancestor[1] == page):
            items.append([kind, str(identifier), None if parent is None else [parent[0], str(parent[1])],
                          tree.blocks.get(identifier)])
    return digest(canonical(items))


def _read_markdown(source, identifier, metadata, project, links, settings):
    before, markdown, after = source.read(str(identifier))
    if any(parse_metadata(response(value), identifier) != metadata for value in (before, after)):
        raise SyncError("page_changed")
    body = parse_markdown(markdown, identifier).replace("\r\n", "\n").replace("\r", "\n")
    output = render(project, identifier, metadata, resolve(body, links), settings.max_markdown_bytes)
    return digest(body.encode("utf-8")), output


def _inventory(root, settings, deadline):
    directory = root / "state"
    validate_output_path(root, root / INTENT)
    if checked_entry(directory, directory=True) is not None:
        for item in directory.iterdir():
            if item.relative_to(root) not in STATE_PATHS:
                raise SyncError("recovery_required")
    validate_output_path(root, root / "vaults" / "placeholder" / "_NotionSync" / "_Index.md")
    for project in (root / "vaults").iterdir() if (root / "vaults").is_dir() else ():
        managed = project / "_NotionSync"
        validate_output_path(root, managed / "_Index.md")
        validate_output_path(root, managed / "pages" / ("0" * 32 + ".md"))
        for directory in (managed, managed / "pages"):
            if directory.is_dir() and any(entry.name.startswith(".notion-vault-") for entry in directory.iterdir()):
                raise SyncError("recovery_required")
    raw = {relative: value for relative in STATE_PATHS if (value := read_bytes(root, relative)) is not None}
    return raw, current_outputs(root, deadline, settings)


def _recover(root, raw, actual, intent, config, fixture, publisher, deadline, dry_run, settings):
    entry = fields(intent, "schema_version status base_revision target_revision config fixture root files")
    base = integer(entry["base_revision"])
    if (integer(entry["schema_version"]) != 1 or integer(entry["target_revision"]) != base + 1
            or checksum(entry["config"]) != config or checksum(entry["fixture"]) != fixture
            or checksum(entry["root"]) != root_identity(root)):
        raise SyncError("recovery_required")
    ledger = entry["files"]
    if (not isinstance(ledger, dict)
            or not {path.as_posix() for path in STATE_PATHS if path != INTENT} <= set(ledger)):
        raise SyncError("state_schema")
    current = actual | {root / path: data for path, data in raw.items()}
    before = after = True
    for name, record in ledger.items():
        relative = Path(name)
        path = root / relative
        validate_targets(root, {path: b""}, state=True)
        if relative.as_posix() != name or relative == INTENT:
            raise SyncError("state_schema")
        match = fields(record, "before after identity after_identity")
        info = checked_entry(path, directory=False)
        after &= (info is not None and path in current and checksum(match["after"]) == digest(current[path])
                  and match["after_identity"] == file_stamp(info))
        if match["before"] is None:
            before &= match["identity"] is None and path not in current and info is None
        else:
            before &= (info is not None and path in current and checksum(match["before"]) == digest(current[path])
                       and match["identity"] == file_stamp(info))
    if before == after:
        raise SyncError("recovery_required")
    revision = base if before else base + 1
    restored = canonical(idle(revision))
    old_pair = {path: data for path, data in raw.items() if path != INTENT}
    if old_pair:
        state = decode(old_pair | {INTENT: restored}, config)
        verify_outputs(root, state, actual)
    elif revision != 0 or actual:
        raise SyncError("recovery_required")
    if dry_run:
        return "would_write", 0, 0

    def confirm(transient, _):
        if read_bytes(root, INTENT) != restored:
            raise SyncError("recovery_required")
        for path, data in old_pair.items():
            if read_bytes(root, path) != data:
                raise SyncError("recovery_required")
        if current_outputs(root, deadline, settings, transient=transient) != actual:
            raise SyncError("recovery_required")
        for name, record in ledger.items():
            info = checked_entry(root / name, directory=False)
            if (None if info is None else file_stamp(info)) != record["identity" if before else "after_identity"]:
                raise SyncError("recovery_required")

    publisher(root, {root / INTENT: restored}, current, deadline, recover=True, verify=confirm)
    return "partial", 0, 0


class _Pause(Exception):
    pass


class Exploration:
    """Count newly issued fixture requests and stop before spending the write reserve."""

    def __init__(self, source: Source, offset: int, deadline: Deadline):
        self.source = source
        self.offset = offset
        self.deadline = deadline
        self.visited = offset
        self.requests = 0

    def _entry(self, method, *args):
        if self.deadline.remaining() <= 15:
            raise _Pause
        self.requests += 1
        result = getattr(self.source, method)(*args)
        self.visited += 1
        return result


def run(
    root: Path, projects: tuple[Project, ...], selected: str | None, settings: Settings,
    deadline: Deadline, source: FixtureSource, fixture: str, *, dry_run: bool,
    publisher: Callable = publish, now: Callable[[], datetime] = lambda: datetime.now(UTC),
    summary: dict[str, int] | None = None,
) -> tuple[str, int, int]:
    config = _fingerprint(projects, settings)
    raw, actual = _inventory(root, settings, deadline)
    saved = state_json(raw[INTENT]) if INTENT in raw else {}
    if saved.get("status") == "prepared":
        return _recover(root, raw, actual, saved, config, fixture, publisher, deadline, dry_run, settings)
    empty_baseline = not actual and raw == {INTENT: canonical(idle(0))}
    if empty_baseline:
        old_intent = raw[INTENT]
        raw = {}
    else:
        old_intent = None
    state = decode(raw, config)
    if raw:
        verify_outputs(root, state, actual)
        keys = {project.key for project in projects}
        if (any(rec["project"] not in keys for rec in state.records.values())
                or not (state.indexes.keys() | state.projects.keys() | state.queues.keys()) <= keys):
            raise SyncError("state_config_changed")
    selected_keys = {project.key for project in projects if selected is None or project.key == selected}
    if not selected_keys:
        raise SyncError("config_project_disabled")
    progress = state.progress
    offset = 0
    started_revision = state.revision
    first, second = Pass(projects), None
    accounted: set[str] = set()
    if progress is not None:
        old_schema = "fixture selected offset worklist started_revision generation"
        legacy_checkpoint = isinstance(progress, dict) and set(progress) == set(old_schema.split())
        fields(progress, old_schema if legacy_checkpoint else old_schema + " phase missing_accounted")
        previous = integer(progress["offset"], 20_020_000)
        if progress["selected"] is not None:
            from .validator import project_key
            project_key(progress["selected"])
        loaded_first, loaded_second = restore(projects, progress["worklist"])
        loaded_phase = ("discover" if loaded_second is None else "verify") if legacy_checkpoint else progress["phase"]
        completed_phases = ("plan", "apply", "reconcile")
        if loaded_phase == "discover":
            if not loaded_first.tasks or loaded_second is not None:
                raise SyncError("state_checkpoint_invalid")
        elif loaded_phase == "verify":
            if loaded_second is None or not loaded_second.tasks:
                raise SyncError("state_checkpoint_invalid")
        elif loaded_phase in completed_phases:
            verified_trees(loaded_first, loaded_second)
        else:
            raise SyncError("state_checkpoint_invalid")
        saved_accounted = [] if legacy_checkpoint else progress["missing_accounted"]
        eligible_keys = ({project.key for project in projects} if progress["selected"] is None
                         else {progress["selected"]})
        if (not isinstance(saved_accounted, list)
                or any(not isinstance(key, str) or key not in eligible_keys for key in saved_accounted)
                or saved_accounted != sorted(set(saved_accounted))
                or (loaded_phase not in completed_phases and saved_accounted)):
            raise SyncError("state_checkpoint_invalid")
        if previous != loaded_first.requests + (loaded_second.requests if loaded_second else 0):
            raise SyncError("state_checkpoint_invalid")
        saved_fixture = checksum(progress["fixture"])
        start = integer(progress["started_revision"], state.revision)
        if checksum(progress["generation"]) != digest(canonical([config, saved_fixture, progress["selected"], start])):
            raise SyncError("state_checkpoint_invalid")
        if saved_fixture == fixture and progress["selected"] == selected:
            offset = previous
            first, second = loaded_first, loaded_second
            started_revision = start
            accounted = set(saved_accounted)
    exploration = Exploration(source, offset, deadline)
    generation = digest(canonical([config, fixture, selected, started_revision]))

    def checkpoint(phase):
        return {"fixture": fixture, "selected": selected, "offset": exploration.visited,
                "worklist": snapshot(first, second), "started_revision": started_revision,
                "generation": generation, "phase": phase, "missing_accounted": sorted(accounted)}

    requested = 0
    planned = {}
    staged_pages = []
    original_records = {uid: dict(record) for uid, record in state.records.items()}
    original_projects = {key: dict(value) for key, value in state.projects.items()}
    partial = False
    date = now().astimezone(UTC).replace(microsecond=0)
    stamp = date.isoformat().replace("+00:00", "Z")
    try:
        while first.tasks:
            if deadline.remaining() <= 15:
                raise _Pause
            start = exploration.requests
            first.step(exploration._entry)
            first.requests += exploration.requests - start
        if second is None:
            first.verify_graph()
            second = Pass(projects)
        needs_verification = bool(second.tasks)
        while second.tasks:
            if deadline.remaining() <= 15:
                raise _Pause
            start = exploration.requests
            second.step(exploration._entry)
            second.requests += exploration.requests - start
        if needs_verification:
            second.verify_graph()
        trees = verified_trees(first, second)
        if deadline.remaining() <= 15:
            raise _Pause
    except _Pause:
        phase = "discover" if second is None else ("verify" if second.tasks else "plan")
        if actual and not raw:
            raise SyncError("deadline") from None
        if exploration.visited == 0:
            raise SyncError("deadline") from None
        already_planned = (progress is not None and offset > 0 and exploration.requests == 0
                           and progress.get("phase") in ("plan", "apply", "reconcile"))
        state.progress = progress if already_planned else checkpoint(phase)
        partial = True
    else:
        state.progress = None
        owners = {str(uid): key for key, tree in trees.items() for uid in tree.pages}
        for uid, rec in state.records.items():
            if uid in owners and owners[uid] != rec["project"]:
                raise SyncError("project_move_pending")
        baseline = bool(actual) and not raw
        if baseline and selected is not None:
            raise SyncError("baseline_mismatch")
        target_count = 0
        payload_size = 0
        payload_blocked = False
        baseline_outputs = {}
        applying = False
        for project in projects:
            if project.key not in selected_keys:
                continue
            key = project.key
            tree = trees[key]
            project_state = dict(state.projects.get(key, {
                "generation": None, "completed": None, "reconciled": None, "reconciliation_started": None,
            }))
            original_project_state = dict(project_state)
            observing_due = any(
                str(uid) not in state.records
                or not timedelta(0) <= date - timestamp(state.records[str(uid)]["verified"])
                < timedelta(days=settings.reconciliation_days)
                for uid in tree.pages
            )
            if observing_due and project_state["reconciliation_started"] is None:
                project_state["reconciliation_started"] = stamp
            links = set(tree.pages) if baseline else {
                uid for uid in tree.pages if str(uid) in state.records
            }
            materializing = len(links) != len(tree.pages)
            applying |= materializing
            project_requests = requested
            link_hash = digest(canonical(sorted(str(uid) for uid in links)))
            pending = False
            queue = []
            page_entries = sorted(tree.pages.items(), key=lambda pair: (
                str(pair[0]) in state.records, state.records.get(str(pair[0]), {}).get("verified", ""), pair[0]))
            for uid, metadata in page_entries:
                key_id = str(uid)
                existing = state.records.get(key_id)
                fingerprint = _structure(tree, uid)
                values = (metadata.last_edited_time, metadata.parent_kind,
                          str(metadata.parent_id) if metadata.parent_id else None,
                          safe_title(metadata.title), fingerprint, CONVERTER, link_hash, 0)
                names = ("edited", "parent_kind", "parent_id", "title", "structure", "converter", "links", "missing")
                if existing is not None:
                    verified = timestamp(existing["verified"])
                    if (tuple(existing[name] for name in names) == values
                            and timedelta(0) <= date - verified < timedelta(days=settings.reconciliation_days)):
                        continue
                    if materializing:
                        pending = True
                        queue.append(key_id)
                        continue
                if not baseline and (target_count == BATCH_PAGES or payload_blocked or deadline.remaining() <= 15):
                    pending = True
                    queue.append(key_id)
                    continue
                body_hash, output = _read_markdown(source, uid, metadata, key, links, settings)
                requested += 1
                if not baseline and not fits_payload(payload_size, len(output)):
                    pending = True
                    payload_blocked = True
                    queue.append(key_id)
                    continue
                path = output_path(key, uid)
                if baseline:
                    baseline_outputs[root / path] = output
                elif actual.get(root / path) != output:
                    planned[root / path] = output
                payload_size += len(output)
                target_count += 1
                updated_record = dict(zip(names, values)) | {
                    "project": key, "path": path.as_posix(), "content": body_hash, "rendered": digest(output),
                    "verified": stamp, "status": "active",
                    "applied": existing["applied"] if existing and actual.get(root / path) == output else stamp,
                }
                if not baseline:
                    staged_pages.append((key, uid, path, output, original_records.get(key_id),
                                         original_project_state))
                state.records[key_id] = updated_record
            current_ids = {uid for uid in tree.pages if str(uid) in state.records}
            complete_graph = len(current_ids) == len(tree.pages)
            legacy = 0
            missing_changed = False
            count_missing = not pending and links == current_ids and key not in accounted
            for uid, rec in state.records.items():
                if rec["project"] == key and uid not in owners:
                    legacy += 1
                    if count_missing:
                        missing_changed |= rec["missing"] < 2
                        rec["missing"] = min(2, rec["missing"] + 1)
                        if rec["missing"] == 2:
                            rec["status"] = "missing_candidate"
            if complete_graph:
                index = render_index(project, tree, legacy)
            else:
                index = _partial_index(project, current_ids, pending_count=len(tree.pages) - len(current_ids))
            path = root / output_path(key)
            if baseline:
                baseline_outputs[path] = index
            elif actual.get(path) != index:
                planned[path] = index
            state.indexes[key] = digest(index)
            if links != current_ids:
                queue.extend(str(uid) for uid in current_ids)
            if queue:
                state.queues[key] = sorted(set(queue))
            else:
                state.queues.pop(key, None)
            pending |= links != current_ids
            partial |= pending or not complete_graph
            if not pending and complete_graph:
                accounted.add(key)
                if requested != project_requests or missing_changed or project_state["completed"] is None:
                    project_state["generation"] = generation
                    project_state["completed"] = stamp
                if project_state["reconciliation_started"] is not None:
                    project_state["reconciled"] = stamp
                    project_state["reconciliation_started"] = None
            state.projects[key] = project_state
        if baseline and baseline_outputs != actual:
            raise SyncError("baseline_mismatch")
        if partial:
            state.progress = checkpoint("apply" if applying else "reconcile")
    source.verify_fingerprint()
    while True:
        try:
            verify_outputs(root, state, actual | planned)
            revised, payload, intended, current, prepared, finished = _publication_plan(
                root, state, planned, actual, raw, old_intent, config, fixture, deadline, settings)
            break
        except SyncError as exc:
            if (str(exc) not in ("staging_size", "state_size", "current_size")
                    or baseline or len(staged_pages) <= 1):
                raise
            if deadline.remaining() <= 15:
                raise SyncError("deadline") from None
            key, uid, path, _output, old_record, old_project = staged_pages.pop()
            key_id = str(uid)
            if old_record is None:
                state.records.pop(key_id, None)
            else:
                state.records[key_id] = dict(old_record)
            planned.pop(root / path, None)
            for existing_id, original in original_records.items():
                if original["project"] == key and existing_id in state.records:
                    state.records[existing_id]["missing"] = original["missing"]
                    state.records[existing_id]["status"] = original["status"]
            state.projects[key] = dict(old_project)
            queue = set(state.queues.get(key, ()))
            queue.add(key_id)
            state.queues[key] = sorted(queue)
            accounted.discard(key)
            tree = trees[key]
            project = next(item for item in projects if item.key == key)
            current_ids = {page for page in tree.pages if str(page) in state.records}
            index = _partial_index(project, current_ids, pending_count=len(queue))
            index_path = root / output_path(key)
            if actual.get(index_path) == index:
                planned.pop(index_path, None)
            else:
                planned[index_path] = index
            state.indexes[key] = digest(index)
            state.progress = checkpoint("apply")
            partial = True
    try:
        current_encoded = state.encode(state.revision)
        same = raw and all(raw.get(path) == data for path, data in current_encoded.items())
    except SyncError as exc:
        if str(exc) != "state_size":
            raise
        same = False
    if same and not planned:
        return ("partial" if partial else "unchanged"), requested, exploration.requests
    if summary is not None:
        summary.update(pending=sum(len(queue) for key, queue in state.queues.items() if key in selected_keys),
                       planned_pages=sum(path.parent.name == "pages" for path in planned),
                       missing_candidates=sum(rec["status"] == "missing_candidate" for rec in state.records.values()
                                              if rec["project"] in selected_keys))
    if dry_run:
        return "would_write", requested, exploration.requests

    def verify(transient, expected_intent):
        source.verify_fingerprint()
        if read_bytes(root, INTENT) != expected_intent:
            raise SyncError("recovery_required")
        if any(read_bytes(root, path) != data for path, data in payload.items()):
            raise SyncError("state_revision")
        verify_outputs(root, state, current_outputs(root, deadline, settings, transient=transient))

    publisher(root, intended, current, deadline, intent=(prepared, finished), verify=verify)
    return ("partial" if partial else "written"), requested, exploration.requests


def _partial_index(project: Project, ids: set[UUID], *, pending_count: int) -> bytes:
    from .tree_sync import index_header

    rows = [f"# {project.key}", "", f"Pending {pending_count}", ""]
    rows.extend(f"- [[pages/{uid.hex}]]" for uid in sorted(ids))
    return index_header(project.key) + ("\n" + "\n".join(rows) + "\n").encode("utf-8")
