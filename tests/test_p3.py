import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from src import batch_publish
from src.config import Project, Settings, load_projects
from src.errors import SyncError
from src.fixture_source import FixtureSource
from src.incremental_sync import (BATCH_PAYLOAD, MIB, Exploration, _Pause, _fingerprint, check_staging,
                                  fits_payload, root_identity, run)
from src.main import main
from src.state_manager import INTENT, PAGE_INDEX, SYNC_STATE, canonical
from src.validator import Deadline

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures"


class BudgetTest(unittest.TestCase):
    def test_exact_staging_and_state_size_boundaries(self):
        from src.state_manager import LIMIT

        self.assertEqual(BATCH_PAYLOAD, 20 * MIB)
        self.assertTrue(fits_payload(15 * MIB, 5 * MIB))
        self.assertFalse(fits_payload(15 * MIB + 1, 5 * MIB))
        check_staging(32 * MIB - 768, 0, 1)
        with self.assertRaisesRegex(SyncError, "staging_size"):
            check_staging(32 * MIB - 767, 0, 1)
        self.assertEqual(len(canonical("a" * (LIMIT - 3))), LIMIT)
        with self.assertRaisesRegex(SyncError, "state_size"):
            canonical("a" * (LIMIT - 2))


class P3Test(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=ROOT, prefix=".p3-fixture-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.fixture = self.root / "p2_tree.json"
        shutil.copyfile(FIXTURES / "p2_tree.json", self.fixture)
        self.projects = load_projects(FIXTURES / "p2_projects.json")
        self.date = datetime(2026, 12, 7, tzinfo=UTC)
        self.linux = None
        if os.name != "nt":
            from test_linux_file_operations import SESSION
            if SESSION is None:
                self.skipTest("P3 writes require the isolated Linux fixture launcher")
            self.linux = SESSION.fixture_child(self.root)
            self.addCleanup(self.linux.close)

    def cycle(self, *, dry_run=False, deadline=None, projects=None, selected=None, summary=None):
        source = FixtureSource(self.fixture)
        deadline = deadline or Deadline(120)
        with patch("socket.socket", side_effect=AssertionError("unexpected network")):
            arguments = (self.root, projects or self.projects, selected, Settings(), deadline, source, source.fingerprint)
            if self.linux is None:
                return run(*arguments, dry_run=dry_run, now=lambda: self.date, summary=summary)
            with self.linux.locked(deadline):
                self.linux.preflight(deadline, state=True)
                return run(*arguments, dry_run=dry_run, now=lambda: self.date,
                           publisher=lambda _, *args, **kwargs: self.linux.publish(*args, **kwargs),
                           summary=summary)

    def _large_fixture(self, character):
        data = json.loads(self.fixture.read_bytes())
        chosen = tuple(str(UUID(int=value)) for value in (1, 2, 4, 8))
        body = character * (int(4.5 * MIB))
        for page_id in chosen:
            page = data["pages"][page_id]
            page["markdown"]["markdown"] = body
            for version in ("before", "discovery", "after"):
                page[version]["last_edited_time"] = "2026-12-07T00:00:00Z"
        edited = "2026-12-07T00:00:00Z"

        def align_listed_pages(value):
            if isinstance(value, dict):
                if value.get("id") in chosen and "last_edited_time" in value:
                    value["last_edited_time"] = edited
                for child in value.values():
                    align_listed_pages(child)
            elif isinstance(value, list):
                for child in value:
                    align_listed_pages(child)

        align_listed_pages(data["children"])
        self.fixture.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":")), encoding="utf-8")
        return chosen

    def complete(self):
        for _ in range(8):
            if self.cycle()[0] in ("written", "unchanged"):
                return
        self.fail("fixture did not converge")

    def snapshot(self):
        return {path.relative_to(self.root): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.root.rglob("*") if path.is_file() and path != self.fixture}

    def test_local_success_needs_no_git_and_second_run_reads_no_body(self):
        self.complete()
        before = self.snapshot()
        self.assertFalse((self.root / ".git").exists())
        self.assertEqual(json.loads(before[INTENT][0])["status"], "idle")
        self.assertEqual(json.loads(before[PAGE_INDEX][0])["revision"], json.loads(before[SYNC_STATE][0])["revision"])
        self.assertEqual(self.cycle()[0:2], ("unchanged", 0))
        self.assertEqual(before, self.snapshot())
        self.assertNotIn(b"cloud", before[SYNC_STATE][0])

    def test_dry_run_has_no_persistent_effect(self):
        self.assertEqual(self.cycle(dry_run=True)[0], "would_write")
        self.assertEqual(self.snapshot(), {})
        self.assertFalse((self.root / "state").exists())

    def test_one_changed_page_and_unchanged_markdown_reconciliation(self):
        self.complete()
        fixture = json.loads(self.fixture.read_bytes())
        page = fixture["pages"][str(UUID(int=1))]
        for version in ("before", "discovery", "after"):
            page[version]["last_edited_time"] = "2026-12-07T01:00:00Z"
        self.fixture.write_bytes(canonical(fixture))
        self.assertEqual(self.cycle()[0:2], ("written", 1))
        before = {path: item for path, item in self.snapshot().items() if path.suffix == ".md"}
        self.date += timedelta(days=7)
        self.complete()
        after = {path: item for path, item in self.snapshot().items() if path.suffix == ".md"}
        self.assertEqual(before, after)

    def test_real_markdown_capacity_shrinks_and_resumes_batches(self):
        pages = self._large_fixture("a")
        initial_runs = []
        for _ in range(8):
            initial_summary = {}
            result = self.cycle(summary=initial_summary)
            initial_runs.append((result, initial_summary))
            if result[0] in ("written", "unchanged"):
                break
        self.assertIn(initial_runs[-1][0][0], ("written", "unchanged"))
        self.assertEqual(len(initial_runs), 4)
        self.assertEqual(sum(item[0][1] for item in initial_runs), 12)
        self.assertTrue(all(item[0][1] <= 5 for item in initial_runs))
        self.assertEqual(sum(item[1]["planned_pages"] for item in initial_runs), 6)
        self.assertEqual(initial_runs[-1][1]["pending"], 0)
        initial_records = json.loads((self.root / PAGE_INDEX).read_bytes())["pages"]
        files = {path.stem: path for path in self.root.glob("vaults/*/_NotionSync/pages/*.md")}
        self.assertEqual(len([page for page in pages if UUID(page).hex in files]), 4)
        self.assertTrue(all(4_700_000 < files[UUID(page).hex].stat().st_size < 5 * MIB for page in pages))

        self.date += timedelta(days=8)
        self._large_fixture("b")
        before = self.snapshot()
        dry_summary = {}
        self.assertEqual(self.cycle(dry_run=True, summary=dry_summary)[0], "would_write")
        self.assertEqual(dry_summary["planned_pages"], 3)
        self.assertEqual(before, self.snapshot())

        first_summary = {}
        first = self.cycle(summary=first_summary)
        self.assertEqual(first[0], "partial")
        self.assertEqual(first_summary["planned_pages"], 3)
        self.assertEqual(first_summary["pending"], 1)
        self.assertEqual(first[1], 5)
        state = json.loads((self.root / SYNC_STATE).read_bytes())
        records = json.loads((self.root / PAGE_INDEX).read_bytes())["pages"]
        changed = [value for value in pages
                   if records[str(UUID(value))]["content"] != initial_records[str(UUID(value))]["content"]]
        self.assertEqual(len(changed), 3)
        self.assertEqual(sum(map(len, state["queues"].values())), 1)

        next_summary = {}
        second = self.cycle(summary=next_summary)
        self.assertIn(second[0], ("partial", "written"))
        self.assertEqual(second[1], 1)
        self.assertEqual(next_summary["planned_pages"], 1)
        self.assertEqual(next_summary["pending"], 0)
        self.complete()
        complete_state = json.loads((self.root / PAGE_INDEX).read_bytes())["pages"]
        expected_hash = hashlib.sha256(("b" * int(4.5 * MIB)).encode()).hexdigest()
        self.assertTrue(all(complete_state[str(UUID(value))]["content"] == expected_hash for value in pages))
        before_noop = self.snapshot()
        self.assertEqual(self.cycle()[:2], ("unchanged", 0))
        self.assertEqual(before_noop, self.snapshot())

    def test_shrunk_batch_apply_failure_preserves_old_markdown_and_state(self):
        pages = self._large_fixture("a")
        self.complete()
        self.date += timedelta(days=8)
        self._large_fixture("b")
        before = self.snapshot()
        page_apply_count = 0
        injected_count = 0

        def fail_on_second_page(entry, apply_original):
            nonlocal page_apply_count, injected_count
            if entry.target.parent.name == "pages":
                page_apply_count += 1
                if page_apply_count == 2:
                    injected_count += 1
                    raise SyncError("injected_shrunk_batch_failure")
            return apply_original(entry)

        if self.linux is None:
            apply_original = batch_publish._apply

            def windows_apply(files, root, entry, deadline):
                return fail_on_second_page(entry, lambda item: apply_original(files, root, item, deadline))

            fault_hook = patch.object(batch_publish, "_apply", windows_apply)
        else:
            apply_original = self.linux._apply

            def linux_apply(entry, scratch):
                return fail_on_second_page(entry, lambda item: apply_original(item, scratch))

            fault_hook = patch.object(self.linux, "_apply", linux_apply)

        with fault_hook:
            with self.assertRaisesRegex(SyncError, "injected_shrunk_batch_failure"):
                self.cycle()
        self.assertEqual(page_apply_count, 2)
        self.assertEqual(injected_count, 1)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(len(pages), 4)

    def test_single_page_that_cannot_fit_staging_budget_is_refused(self):
        self.complete()
        data = json.loads(self.fixture.read_bytes())
        page = data["pages"][str(UUID(int=1))]
        for version in ("before", "discovery", "after"):
            page[version]["last_edited_time"] = "2026-12-07T02:00:00Z"
        self.fixture.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":")), encoding="utf-8")
        before = self.snapshot()
        with patch("src.incremental_sync.STAGING_LIMIT", 1):
            with self.assertRaisesRegex(SyncError, "staging_size"):
                self.cycle()
        self.assertEqual(before, self.snapshot())

    def test_prepared_and_revision_mismatch_refuse_changes(self):
        self.complete()
        intent = self.root / INTENT
        index = self.root / PAGE_INDEX
        old = intent.read_bytes()
        intent.write_bytes(canonical({"schema_version": 1, "status": "prepared"}))
        before = self.snapshot()
        with self.assertRaisesRegex(SyncError, "state_schema"):
            self.cycle()
        self.assertEqual(before, self.snapshot())
        intent.write_bytes(old)
        revised = json.loads(index.read_bytes())
        revised["revision"] += 1
        index.write_bytes(canonical(revised))
        before = self.snapshot()
        with self.assertRaisesRegex(SyncError, "state_revision"):
            self.cycle()
        self.assertEqual(before, self.snapshot())

    def test_modified_output_preserves_state_and_previous_file(self):
        self.complete()
        page = next(self.root.glob("vaults/*/_NotionSync/pages/*.md"))
        page.write_bytes(page.read_bytes() + b"local edit\n")
        before = self.snapshot()
        with self.assertRaisesRegex(SyncError, "state_output_mismatch"):
            self.cycle()
        self.assertEqual(before, self.snapshot())

    def test_checkpoint_saves_no_success_then_resumes(self):
        original = Exploration._entry

        def pause(scan, method, *args):
            if scan.visited == 3:
                raise _Pause
            return original(scan, method, *args)

        with patch.object(Exploration, "_entry", pause):
            self.assertEqual(self.cycle()[:2], ("partial", 0))
        self.assertEqual(json.loads((self.root / PAGE_INDEX).read_bytes())["pages"], {})
        self.assertEqual(json.loads((self.root / SYNC_STATE).read_bytes())["progress"]["offset"], 3)
        self.assertFalse((self.root / "vaults").exists())
        self.complete()
        self.assertEqual(self.cycle()[:2], ("unchanged", 0))

    def test_deadline_slices_advance_persisted_frontier_and_never_replay(self):
        original = Exploration._entry
        seen = []
        checkpoints = []
        wanted = []
        complete_source = FixtureSource(self.fixture)
        from src.page_discovery import discover
        with patch.object(complete_source, "get_page", wraps=complete_source.get_page) as get_page:
            discover(self.projects, complete_source, Deadline(120))
            wanted = [call.args for call in get_page.call_args_list] * 2
        for _ in range(20):
            clock = [0]
            run_requests = []

            def tick(scan, method, *args):
                answer = original(scan, method, *args)
                run_requests.append((method, args))
                if len(run_requests) == 5:
                    clock[0] = 106
                return answer

            with patch.object(Exploration, "_entry", tick):
                outcome, bodies, requests = self.cycle(deadline=Deadline(120, clock=lambda: clock[0]))
            self.assertEqual(requests, len(run_requests))
            seen.extend(run_requests)
            state = json.loads((self.root / SYNC_STATE).read_bytes())
            if state["progress"] is None or state["progress"].get("phase") in ("apply", "reconcile"):
                break
            self.assertEqual((outcome, bodies), ("partial", 0))
            checkpoints.append(state["progress"]["offset"])
            self.assertEqual(json.loads((self.root / PAGE_INDEX).read_bytes())["pages"], {})
        self.assertEqual(checkpoints, list(range(5, 41, 5)))
        self.assertEqual([args for method, args in seen if method == "get_page"], wanted)
        self.assertEqual(len(seen), 40)
        self.complete()

    def test_verified_graph_survives_body_deadline_and_reuses_only_unfinished_work(self):
        from collections import Counter
        from src.discovery_checkpoint import Pass

        clock = [0]
        finished = []
        verify = Pass.verify_graph

        def expire_after_verification(scan):
            verify(scan)
            finished.append(scan.requests)
            if len(finished) == 2:
                clock[0] = 106

        with patch.object(Pass, "verify_graph", expire_after_verification):
            self.assertEqual(self.cycle(deadline=Deadline(120, clock=lambda: clock[0])), ("partial", 0, 40))
        self.assertEqual(len(finished), 2)
        progress = json.loads((self.root / SYNC_STATE).read_bytes())["progress"]
        self.assertEqual(progress["phase"], "plan")
        self.assertEqual(json.loads((self.root / PAGE_INDEX).read_bytes())["pages"], {})
        fetches = Counter()
        original = FixtureSource.read
        results = []
        for _ in range(15):
            clock[0] = 0

            def one_body(source, uid):
                fetches[uid] += 1
                data = original(source, uid)
                clock[0] = 106
                return data

            with patch.object(FixtureSource, "read", one_body):
                result = self.cycle(deadline=Deadline(120, clock=lambda: clock[0]))
            self.assertEqual(result[2], 0)
            results.append(result)
            if result[0] == "written":
                break
        self.assertEqual(results[-1][0], "written")
        self.assertEqual(sum(item[1] for item in results), 12)
        self.assertTrue(all(reads == 2 for reads in fetches.values()))
        self.assertEqual(len(fetches), 6)
        snapshot = self.snapshot()
        self.assertEqual(self.cycle()[:2], ("unchanged", 0))
        self.assertEqual(self.snapshot(), snapshot)

    def test_new_fixture_invalidates_body_phase_but_preserves_success_records(self):
        first = self.cycle()
        self.assertEqual(first, ("partial", 5, 40))
        snapshot = self.snapshot()
        edited = json.loads(self.fixture.read_bytes())
        item = edited["pages"][str(UUID(int=4))]
        item["markdown"].update(markdown="new selected fixture")
        self.fixture.write_bytes(canonical(edited))
        old_progress = json.loads(snapshot[SYNC_STATE][0])["progress"]
        from src.discovery_checkpoint import Pass
        verify = Pass.verify_graph
        clock = [0]
        traversals = []

        def finish(scan):
            verify(scan)
            traversals.append(scan)
            if len(traversals) == 2:
                clock[0] = 106

        with patch.object(Pass, "verify_graph", finish):
            self.assertEqual(self.cycle(deadline=Deadline(120, clock=lambda: clock[0])), ("partial", 0, 40))
        progress = json.loads((self.root / SYNC_STATE).read_bytes())["progress"]
        self.assertNotEqual(progress["generation"], old_progress["generation"])
        for name, (data, mtime) in snapshot.items():
            if name.parent.name == "pages":
                path = self.root / name
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (data, mtime))
        self.complete()

    @staticmethod
    def add_children(fixture, template, parent, numbers):
        identifier = str(UUID(int=parent))
        listing = fixture["children"][identifier][""]
        for number in numbers:
            uid = str(UUID(int=number))
            entry = deepcopy(fixture["pages"][str(UUID(int=template))])
            parent_data = {"type": "page_id", "page_id": identifier}
            for name in ("before", "after", "discovery"):
                entry[name].update(id=uid, parent=parent_data)
            entry["markdown"].update(id=uid, markdown="synthetic fixture page")
            fixture["pages"][uid] = entry
            listing["results"].append({"object": "block", "id": uid, "type": "child_page",
                                       "child_page": {}, "has_children": True, "parent": parent_data})
            fixture["children"][uid] = {"": {"object": "list", "results": [], "has_more": False,
                                           "next_cursor": None}}

    def test_hundred_pages_resume_exploration_then_materialization_and_match_one_pass(self):
        from src.tree_sync import prepare

        raw = json.loads(self.fixture.read_bytes())
        uid = str(UUID(int=1))
        fixture = raw | {
            "pages": {uid: raw["pages"][uid]}, "children": {
                uid: {"": {"object": "list", "results": [], "has_more": False, "next_cursor": None}}},
            "databases": {}, "data_sources": {}, "queries": {},
        }
        fixture["pages"][uid]["markdown"]["markdown"] = f"[last](https://www.notion.so/{UUID(int=100).hex})"
        self.add_children(fixture, 1, 1, range(2, 101))
        self.fixture.write_bytes(canonical(fixture))
        projects = (Project("sample", (UUID(int=1),), True, "試験作品"),)
        clocks = [0]
        exploration_slots = []
        original = Exploration._entry

        def short_scan(scan, method, *args):
            result = original(scan, method, *args)
            if scan.requests == 125:
                clocks[0] = 106
            return result

        fetches = Counter()
        reader = FixtureSource.read

        def count_body(source, page):
            fetches[page] += 1
            return reader(source, page)

        totals = Counter()
        for _ in range(50):
            clocks[0] = 0
            with patch.object(Exploration, "_entry", short_scan), patch.object(FixtureSource, "read", count_body):
                outcome, bodies, requests = self.cycle(deadline=Deadline(120, clock=lambda: clocks[0]), projects=projects)
            totals.update(body=bodies, explore=requests)
            if requests:
                exploration_slots.append(requests)
            if outcome == "written":
                break
        self.assertEqual(outcome, "written")
        self.assertEqual(exploration_slots, [125, 125, 125, 25])
        self.assertEqual(totals, {"explore": 400, "body": 200})
        self.assertEqual(set(fetches.values()), {2})
        self.assertEqual(len(fetches), 100)
        self.assertEqual(len(list(self.root.glob("vaults/*/_NotionSync/pages/*.md"))), 100)
        self.assertEqual(prepare(self.root, projects, None, Settings(), Deadline(120), FixtureSource(self.fixture))[0], {})
        saved = self.snapshot()
        self.assertEqual(self.cycle(projects=projects)[:2], ("unchanged", 0))
        self.assertEqual(saved, self.snapshot())

    def test_missing_once_per_generation_while_other_project_finishes_batches(self):
        self.complete()
        item = str(UUID(int=10))
        fixture = json.loads(self.fixture.read_bytes())
        fixture["queries"][str(UUID(int=6))]["second"]["results"] = []
        self.add_children(fixture, 4, 4, range(21, 28))
        self.fixture.write_bytes(canonical(fixture))
        observations = []
        for _ in range(10):
            status, _, requests = self.cycle()
            entry = json.loads((self.root / PAGE_INDEX).read_bytes())["pages"][item]
            observations.append((entry["missing"], requests))
            if status == "written":
                break
        self.assertEqual(status, "written")
        self.assertGreater(len(observations), 2)
        self.assertEqual({count for count, _ in observations}, {1})
        self.assertEqual([requests for _, requests in observations[1:]], [0] * (len(observations) - 1))
        self.assertEqual(self.cycle()[0], "written")
        self.assertEqual(json.loads((self.root / PAGE_INDEX).read_bytes())["pages"][item]["missing"], 2)

    def test_fixture_change_resets_only_checkpoint_and_config_change_stops(self):
        from dataclasses import replace

        self.complete()
        before = self.snapshot()
        original = Exploration._entry

        def pause(scan, method, *args):
            if scan.visited == 4:
                raise _Pause
            return original(scan, method, *args)

        with patch.object(Exploration, "_entry", pause):
            self.assertEqual(self.cycle()[:2], ("partial", 0))
        snapshot = self.snapshot()
        self.assertEqual(json.loads(snapshot[PAGE_INDEX][0])["pages"], json.loads(before[PAGE_INDEX][0])["pages"])
        self.assertEqual({p: v for p, v in snapshot.items() if p.suffix == ".md"},
                         {p: v for p, v in before.items() if p.suffix == ".md"})
        with self.assertRaisesRegex(SyncError, "state_config_changed"):
            self.cycle(projects=(replace(self.projects[0], display_name="Changed"), self.projects[1]))
        self.assertEqual(snapshot, self.snapshot())
        altered = json.loads(self.fixture.read_bytes())
        altered["queries"][str(UUID(int=6))]["second"]["results"] = []
        self.fixture.write_bytes(canonical(altered))
        old_progress = json.loads(snapshot[SYNC_STATE][0])["progress"]
        with patch.object(Exploration, "_entry", pause):
            self.assertEqual(self.cycle(dry_run=True)[:2], ("would_write", 0))
            self.assertEqual(snapshot, self.snapshot())
            self.assertEqual(self.cycle()[:2], ("partial", 0))
        saved = json.loads((self.root / SYNC_STATE).read_bytes())["progress"]
        self.assertNotEqual(saved["generation"], old_progress["generation"])
        self.assertEqual(saved["offset"], 4)
        self.assertEqual(json.loads((self.root / PAGE_INDEX).read_bytes())["pages"],
                         json.loads(before[PAGE_INDEX][0])["pages"])

    def test_second_pass_difference_blocks_success(self):
        from src.discovery_checkpoint import Pass

        original = Pass.step

        def alter(scan, request):
            original(scan, request)
            if not scan.tasks and scan is second[0]:
                scan.trees["sample"].duplicates += 1

        def identify(scan, request):
            if not second and scan.requests == 0:
                second.append(scan)
            elif len(second) == 1 and scan is not second[0]:
                second[0] = scan
                second.append(scan)
            return alter(scan, request) if len(second) == 2 else original(scan, request)

        second = []
        with patch.object(Pass, "step", identify), self.assertRaisesRegex(SyncError, "discovery_changed"):
            self.cycle()
        self.assertEqual(self.snapshot(), {})

    def test_oversized_checkpoint_does_not_create_state(self):
        original = Exploration._entry

        def pause(scan, method, *args):
            if scan.visited == 8:
                raise _Pause
            return original(scan, method, *args)

        with patch("src.state_manager.LIMIT", 1024), patch.object(Exploration, "_entry", pause):
            with self.assertRaisesRegex(SyncError, "state_size"):
                self.cycle()
        self.assertEqual(self.snapshot(), {})

    def test_pending_weekly_reconciliation_preserves_last_completion(self):
        self.complete()
        initial = json.loads((self.root / SYNC_STATE).read_bytes())["projects"]["second"]["reconciled"]
        self.date += timedelta(days=7)
        self.assertEqual(self.cycle()[:2], ("partial", 5))
        waiting = json.loads((self.root / SYNC_STATE).read_bytes())["projects"]["second"]
        self.assertEqual(waiting["reconciled"], initial)
        self.assertIsNotNone(waiting["reconciliation_started"])
        self.complete()
        final = json.loads((self.root / SYNC_STATE).read_bytes())["projects"]["second"]
        self.assertNotEqual(final["reconciled"], initial)
        self.assertIsNone(final["reconciliation_started"])

    def test_state_hardlink_and_duplicate_json_are_rejected_without_repair(self):
        self.assertEqual(self.cycle()[0], "partial")
        index = self.root / PAGE_INDEX
        before = index.read_bytes()
        alias = self.root / "state-alias.json"
        os.link(index, alias)
        saved = self.snapshot()
        with self.assertRaisesRegex(SyncError, "unsafe_output_path"):
            self.cycle()
        self.assertEqual(saved, self.snapshot())
        alias.unlink()
        index.write_bytes(b'{"schema_version":1,"schema_version":1}\n')
        saved = self.snapshot()
        with self.assertRaisesRegex(SyncError, "state_schema"):
            self.cycle()
        self.assertEqual(saved, self.snapshot())
        self.assertTrue(before)

    def test_missing_state_and_unknown_schema_remain_untouched(self):
        self.assertEqual(self.cycle()[0], "partial")
        index = self.root / PAGE_INDEX
        original = index.read_bytes()
        index.unlink()
        before = self.snapshot()
        with self.assertRaisesRegex(SyncError, "state_incomplete"):
            self.cycle()
        self.assertEqual(before, self.snapshot())
        invalid = json.loads(original)
        invalid["schema_version"] = 999
        index.write_bytes(canonical(invalid))
        before = self.snapshot()
        with self.assertRaisesRegex(SyncError, "state_revision"):
            self.cycle()
        self.assertEqual(before, self.snapshot())

    def test_missing_and_unmanaged_outputs_stop(self):
        self.assertEqual(self.cycle()[0], "partial")
        page = next(self.root.glob("vaults/*/_NotionSync/pages/*.md"))
        original = page.read_bytes()
        page.unlink()
        before = self.snapshot()
        with self.assertRaisesRegex(SyncError, "state_output_mismatch"):
            self.cycle()
        self.assertEqual(before, self.snapshot())
        page.write_bytes(original)
        manual = page.with_name("manual.md")
        manual.write_bytes(b"unmanaged")
        before = self.snapshot()
        with self.assertRaisesRegex(SyncError, "output_not_managed"):
            self.cycle()
        self.assertEqual(before, self.snapshot())

    def test_p2_adoption_requires_exact_output_and_no_orphans(self):
        from src.tree_sync import prepare

        deadline = Deadline(120)
        expected, current, _, _ = prepare(self.root, self.projects, None, Settings(), deadline,
                                          FixtureSource(self.fixture))
        if self.linux is None:
            batch_publish.publish(self.root, expected, current, deadline)
        else:
            with self.linux.locked(deadline):
                self.linux.publish(expected, current, deadline)
        before = self.snapshot()
        page = next(self.root.glob("vaults/*/_NotionSync/pages/*.md"))
        old = page.read_bytes()
        page.write_bytes(old + b"manual edit\n")
        self.assertRaisesRegex(SyncError, "baseline_mismatch", self.cycle)
        page.write_bytes(old)
        orphan_id = UUID(int=56)
        original_id = UUID(page.stem)
        orphan = page.with_name(f"{orphan_id.hex}.md")
        orphan.write_bytes(old.replace(str(original_id).encode(), str(orphan_id).encode())
                           .replace(original_id.hex.encode(), orphan_id.hex.encode()))
        self.assertRaisesRegex(SyncError, "baseline_mismatch", self.cycle)
        orphan.unlink()
        untouched = self.snapshot()
        self.assertEqual(self.cycle()[:2], ("written", 6))
        for name in before:
            self.assertEqual(self.snapshot()[name], untouched[name])

    def test_failure_at_each_apply_boundary_rolls_back(self):
        names = ("prepared", "page", "index", PAGE_INDEX.name, SYNC_STATE.name, "idle")
        for fault in names:
            with self.subTest(fault=fault):
                sidecars = 0

                def inject(entry):
                    nonlocal sidecars
                    path = entry.target
                    if path.name == INTENT.name:
                        sidecars += 1
                        label = "prepared" if sidecars == 1 else "idle"
                    elif path.parent.name == "pages":
                        label = "page"
                    elif path.name == "_Index.md":
                        label = "index"
                    else:
                        label = path.name
                    if label == fault:
                        raise SyncError("injected_boundary")

                if self.linux is None:
                    original = batch_publish._apply

                    def patched(files, root, entry, deadline):
                        inject(entry)
                        return original(files, root, entry, deadline)

                    fault_hook = patch.object(batch_publish, "_apply", patched)
                else:
                    original = self.linux._apply

                    def patched(entry, scratch):
                        inject(entry)
                        return original(entry, scratch)

                    fault_hook = patch.object(self.linux, "_apply", patched)
                with fault_hook, self.assertRaisesRegex(SyncError, "injected_boundary"):
                    self.cycle()
                self.assertEqual(self.snapshot(), {})

    @unittest.skipUnless(sys.platform == "linux", "Independent Linux supervisor interruption boundary")
    def test_authenticated_linux_crash_leaves_prepared(self):
        from test_linux_file_operations import SESSION

        root = SESSION.root / "p3-crash"
        linux = SESSION.fixture_child(root)
        self.addCleanup(linux.close)
        files = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
        self.assertEqual(json.loads(files[root / INTENT])["status"], "prepared")
        self.assertNotIn(root / PAGE_INDEX, files)
        self.assertTrue(any(path.suffix == ".tmp" for path in files))
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            status = main(["--incremental", "--all-projects", "--projects", str(FIXTURES / "p2_projects.json"),
                           "--settings", str(ROOT / "config/sync_settings.json"), "--tree-fixture",
                           str(FIXTURES / "p2_tree.json")], repo_root=root, linux_fixture=linux)
        self.assertEqual(status, 1)
        self.assertIn("recovery_required", log.getvalue())
        self.assertEqual(files, {path: path.read_bytes() for path in root.rglob("*") if path.is_file()})

    @unittest.skipUnless(sys.platform == "linux", "Native Linux CLI must fail closed without supervisor authority")
    def test_normal_linux_incremental_cli_cannot_write_state(self):
        args = ["--incremental", "--all-projects", "--tree-fixture", str(self.fixture),
                "--projects", str(FIXTURES / "p2_projects.json"),
                "--settings", str(ROOT / "config/sync_settings.json")]
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertEqual(main(args, repo_root=self.root), 1)
        self.assertIn("linux_isolation_required", log.getvalue())
        self.assertEqual(self.snapshot(), {})

    def test_title_and_body_reverification_handles_clock_reversal_and_converter_version(self):
        self.complete()
        fixture = json.loads(self.fixture.read_bytes())
        uid = str(UUID(int=10))
        fixture["pages"][uid]["markdown"].update(markdown="synthetic change at identical edited time")
        self.fixture.write_bytes(canonical(fixture))
        self.assertEqual(self.cycle()[:2], ("unchanged", 0))
        self.date += timedelta(days=7)
        self.complete()
        file = self.root / "vaults/sample/_NotionSync/pages" / f"{UUID(uid).hex}.md"
        self.assertIn(b"synthetic change at identical edited time", file.read_bytes())
        self.date -= timedelta(days=8)
        self.assertEqual(self.cycle()[:2], ("partial", 5))
        self.complete()
        with patch("src.incremental_sync.CONVERTER", 2):
            self.assertEqual(self.cycle()[:2], ("partial", 5))
            self.complete()
            records = json.loads((self.root / PAGE_INDEX).read_bytes())["pages"]
            self.assertEqual({entry["converter"] for entry in records.values()}, {2})

    def test_parent_move_keeps_uuid_path_and_cross_project_move_is_refused(self):
        self.complete()
        fixture = json.loads(self.fixture.read_bytes())
        uid = str(UUID(int=10))
        fixture["queries"][str(UUID(int=6))]["second"]["results"] = []
        path = self.root / "vaults/sample/_NotionSync/pages" / f"{UUID(uid).hex}.md"

        def reparent(parent):
            key = str(UUID(int=parent))
            relation = {"type": "page_id", "page_id": key}
            for stage in ("discovery", "before", "after"):
                fixture["pages"][uid][stage]["parent"] = relation
            fixture["children"][key][""]["results"].append(
                {"id": uid, "object": "block", "type": "child_page", "child_page": {},
                 "has_children": True, "parent": relation})
            self.fixture.write_bytes(canonical(fixture))

        reparent(9)
        self.complete()
        self.assertTrue(path.exists())
        entry = json.loads((self.root / PAGE_INDEX).read_bytes())["pages"][uid]
        self.assertEqual(entry["parent_id"], str(UUID(int=9)))
        fixture["children"][str(UUID(int=9))][""]["results"] = []
        reparent(4)
        before = self.snapshot()
        with self.assertRaisesRegex(SyncError, "project_move_pending"):
            self.cycle()
        self.assertEqual(self.snapshot(), before)

    def test_incomplete_or_denied_exploration_cannot_count_missing_or_publish(self):
        self.complete()
        saved = self.snapshot()
        for fault in ({"request_status": {"type": "incomplete"}}, {"error": 403}):
            graph = json.loads((FIXTURES / "p2_tree.json").read_bytes())
            query = graph["queries"][str(UUID(int=6))]
            if "error" in fault:
                query["second"] = fault
            else:
                query["second"].update(fault)
            self.fixture.write_bytes(canonical(graph))
            with self.assertRaises(SyncError):
                self.cycle()
            self.assertEqual(self.snapshot(), saved)

    def test_competing_cli_denied_before_state_read_or_write(self):
        args = ["--incremental", "--all-projects", "--tree-fixture", str(self.fixture),
                "--projects", str(FIXTURES / "p2_projects.json"),
                "--settings", str(ROOT / "config/sync_settings.json")]
        if self.linux is None:
            from src.windows_file_transaction import workspace_lock

            program = ("import sys; from pathlib import Path; from src.main import main; "
                       "raise SystemExit(main(sys.argv[2:], repo_root=Path(sys.argv[1])))")
            with workspace_lock(self.root):
                result = subprocess.run([sys.executable, "-B", "-c", program, str(self.root), *args],
                                        cwd=ROOT, capture_output=True, check=False, timeout=30)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b"output_busy", result.stderr)
        else:
            from test_linux_file_operations import SESSION

            competing = SESSION.fixture_child(self.root)
            self.addCleanup(competing.close)
            log = io.StringIO()
            with self.linux.locked(Deadline(120)), contextlib.redirect_stderr(log):
                self.assertEqual(main(args, repo_root=self.root, linux_fixture=competing), 1)
            self.assertIn("linux_output_busy", log.getvalue())
        self.assertEqual(self.snapshot(), {})

    @unittest.skipUnless(sys.platform == "linux", "Authorized Linux fixed-state cleanup injection")
    def test_linux_p3_cleanup_failure_keeps_fixed_state_and_recovery_material(self):
        self.complete()
        old_revision = json.loads((self.root / INTENT).read_bytes())["revision"]
        self.date += timedelta(days=7)
        with patch.object(self.linux, "_clean", side_effect=SyncError("injected_cleanup")):
            with self.assertRaisesRegex(SyncError, "written_cleanup_failed"):
                self.cycle()
        intent = json.loads((self.root / INTENT).read_bytes())
        self.assertEqual((intent["status"], intent["revision"]), ("idle", old_revision + 1))
        self.assertTrue(list((self.root / "state").glob("*.tmp")))
        saved = self.snapshot()
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            self.cycle()
        self.assertEqual(self.snapshot(), saved)

    def test_failure_restoring_existing_state_keeps_the_recovery_material(self):
        self.complete()
        self.date += timedelta(days=7)
        sidecars = 0
        if self.linux is None:
            host = batch_publish
        else:
            host = self.linux
        original_apply = host._apply
        original_restore = host._restore

        def apply(*args):
            nonlocal sidecars
            entry = args[2 if self.linux is None else 0]
            if entry.target.name == INTENT.name:
                sidecars += 1
                if sidecars == 2:
                    raise SyncError("injected_idle")
            return original_apply(*args)

        def restore(*args):
            entry = args[2 if self.linux is None else 0]
            if entry.target.name == SYNC_STATE.name:
                raise SyncError("injected_restore")
            return original_restore(*args)

        with patch.object(host, "_apply", apply), patch.object(host, "_restore", restore):
            with self.assertRaisesRegex(SyncError, "rollback_failed"):
                self.cycle()
        self.assertTrue((self.root / SYNC_STATE).exists())
        self.assertTrue(list((self.root / "state").glob("*.tmp")))
        saved = self.snapshot()
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            self.cycle()
        self.assertEqual(self.snapshot(), saved)

    def test_fixed_state_case_collision_and_indirection_are_rejected(self):
        state = self.root / "state"
        state.mkdir()
        collision = state / "PAGE_INDEX.JSON"
        collision.write_bytes(b"keep")
        with self.assertRaisesRegex(SyncError, "recovery_required|output_case_collision"):
            self.cycle()
        self.assertEqual(collision.read_bytes(), b"keep")
        collision.unlink()
        if os.name == "nt":
            state.rmdir()
            destination = self.root / "elsewhere"
            destination.mkdir()
            result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(state), str(destination)],
                                    capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.addCleanup(state.rmdir)
            self.assertRaises(SyncError, self.cycle)
            self.assertEqual(list(destination.iterdir()), [])
        else:
            secret = self.root / "unmanaged"
            secret.write_bytes(b"kept")
            entry = self.root / PAGE_INDEX
            entry.symlink_to(secret)
            self.addCleanup(lambda: entry.unlink(missing_ok=True))
            self.assertRaises((SyncError, OSError), self.cycle)
            entry.unlink()
            os.mkfifo(entry)
            self.assertRaises((SyncError, OSError), self.cycle)
            self.assertEqual(secret.read_bytes(), b"kept")

    def test_unselected_project_does_not_accrue_missing_observations(self):
        self.complete()
        candidate = str(UUID(int=10))
        fixture = json.loads(self.fixture.read_bytes())
        fixture["queries"][str(UUID(int=6))]["second"]["results"] = []
        self.fixture.write_bytes(canonical(fixture))
        saved = self.snapshot()
        for _ in range(2):
            self.assertEqual(self.cycle(selected="second")[:2], ("unchanged", 0))
        self.assertEqual(saved, self.snapshot())
        self.assertEqual(self.cycle(selected="sample")[0], "written")
        self.assertEqual(json.loads((self.root / PAGE_INDEX).read_bytes())["pages"][candidate]["missing"], 1)

    def test_fixture_body_and_auth_fields_are_not_copied_to_state(self):
        fixture = json.loads(self.fixture.read_bytes())
        item = fixture["pages"][str(UUID(int=1))]
        item["markdown"]["markdown"] = "synthetic unique creation body"
        for stage in ("before", "after", "discovery"):
            item[stage]["authorization"] = "Bearer synthetic-private-fixture-token"
        self.fixture.write_bytes(canonical(fixture))
        self.assertEqual(self.cycle()[0], "partial")
        for path in (PAGE_INDEX, SYNC_STATE, INTENT):
            state = (self.root / path).read_bytes()
            self.assertNotIn(b"synthetic unique creation body", state)
            self.assertNotIn(b"synthetic-private-fixture-token", state)

    def test_prepared_with_mixed_or_unknown_identity_cannot_be_finalized(self):
        from src.state_manager import digest, file_stamp

        intent_path = self.root / INTENT
        intent_path.parent.mkdir()
        source = FixtureSource(self.fixture)
        after = canonical({"schema_version": 1, "revision": 1, "pages": {}})
        page_index = self.root / PAGE_INDEX
        page_index.write_bytes(after)
        entry = {"schema_version": 1, "status": "prepared", "base_revision": 0, "target_revision": 1,
                 "config": _fingerprint(self.projects, Settings()), "fixture": source.fingerprint,
                 "root": root_identity(self.root), "files": {
                     PAGE_INDEX.as_posix(): {"before": None, "after": digest(after), "identity": None,
                                            "after_identity": file_stamp(page_index.stat())},
                     SYNC_STATE.as_posix(): {"before": None, "after": digest(after), "identity": None,
                                            "after_identity": None},
                 }}
        intent_path.write_bytes(canonical(entry))
        saved = self.snapshot()
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            self.cycle()
        self.assertEqual(self.snapshot(), saved)

        # Both hashes can agree while identity is absent. This must still stop.
        (self.root / SYNC_STATE).write_bytes(after)
        saved = self.snapshot()
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            self.cycle()
        self.assertEqual(self.snapshot(), saved)

    def test_missing_candidate_requires_two_observations_and_keeps_old_page(self):
        self.complete()
        original = self.fixture.read_bytes()
        fixture = json.loads(self.fixture.read_bytes())
        fixture["queries"][str(UUID(int=6))]["second"]["results"] = []
        self.fixture.write_bytes(canonical(fixture))
        uid = UUID(int=10)
        page = self.root / "vaults/sample/_NotionSync/pages" / f"{uid.hex}.md"
        previous = page.read_bytes(), page.stat().st_mtime_ns
        for expected in (1, 2):
            self.complete()
            records = json.loads((self.root / PAGE_INDEX).read_bytes())["pages"]
            self.assertEqual(records[str(uid)]["missing"], expected)
        self.assertEqual(records[str(uid)]["status"], "missing_candidate")
        self.assertEqual((page.read_bytes(), page.stat().st_mtime_ns), previous)
        self.assertEqual(self.cycle()[:2], ("unchanged", 0))
        self.fixture.write_bytes(original)
        self.complete()
        records = json.loads((self.root / PAGE_INDEX).read_bytes())["pages"]
        self.assertEqual((records[str(uid)]["status"], records[str(uid)]["missing"]), ("active", 0))

    @unittest.skipUnless(os.name == "nt", "Windows TxF persisted after-identity proof")
    def test_recovery_rejects_same_bytes_with_replaced_identity(self):
        saved = []
        verify = batch_publish._verify_applied

        def capture(files, root, entry, identity):
            verify(files, root, entry, identity)
            if entry.target == self.root / INTENT:
                data = entry.target.read_bytes()
                if json.loads(data)["status"] == "prepared":
                    saved.append(data)

        with patch("src.batch_publish._verify_applied", side_effect=capture):
            self.assertEqual(self.cycle()[0], "partial")
        intent = self.root / INTENT
        intent.write_bytes(saved[-1])
        self.assertEqual(self.cycle(dry_run=True)[0], "would_write")
        path = self.root / PAGE_INDEX
        replacement = self.root / "replacement.json"
        replacement.write_bytes(path.read_bytes())
        info = path.stat()
        os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.replace(replacement, path)
        observed = self.snapshot()
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            self.cycle()
        self.assertEqual(self.snapshot(), observed)

    def test_proved_empty_before_recovery_keeps_dry_run_and_resumes(self):
        path = self.root / INTENT
        path.parent.mkdir()
        source = FixtureSource(self.fixture)
        path.write_bytes(canonical({
            "schema_version": 1, "status": "prepared", "base_revision": 0, "target_revision": 1,
            "config": _fingerprint(self.projects, Settings()), "fixture": source.fingerprint,
            "root": root_identity(self.root),
            "files": {item.as_posix(): {"identity": None, "before": None, "after": "a" * 64,
                                       "after_identity": None} for item in (PAGE_INDEX, SYNC_STATE)},
        }))
        saved = self.snapshot()
        self.assertEqual(self.cycle(dry_run=True)[:2], ("would_write", 0))
        self.assertEqual(self.snapshot(), saved)
        self.assertEqual(self.cycle()[:2], ("partial", 0))
        self.assertEqual(json.loads(path.read_bytes())["status"], "idle")
        self.complete()

    @unittest.skipUnless(os.name == "nt", "Crash-boundary test uses Windows TxF")
    def test_child_interruption_leaves_prepared_and_preserves_leftovers(self):
        program = """
import os
import sys
from pathlib import Path
from unittest.mock import patch
from src import batch_publish
from src.config import Settings, load_projects
from src.fixture_source import FixtureSource
from src.incremental_sync import run
from src.validator import Deadline

root, fixture_path, projects_path = map(Path, sys.argv[1:])
fixture = FixtureSource(fixture_path)
verify = batch_publish._verify_applied
def stop_after_prepared(files, work, target, identity):
    verify(files, work, target, identity)
    if target.target.name == "pending_batch.json":
        os._exit(37)
with patch("src.batch_publish._verify_applied", side_effect=stop_after_prepared):
    run(root, load_projects(projects_path), None, Settings(), Deadline(120),
        fixture, fixture.fingerprint, dry_run=False)
"""
        result = subprocess.run([sys.executable, "-B", "-c", program, str(self.root),
                                 str(self.fixture), str(FIXTURES / "p2_projects.json")],
                                cwd=ROOT, capture_output=True, check=False, timeout=30)
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertEqual(json.loads((self.root / INTENT).read_bytes())["status"], "prepared")
        saved = self.snapshot()
        self.assertTrue(any(path.suffix == ".tmp" for path in saved))
        self.assertNotIn(PAGE_INDEX, saved)
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            self.cycle()
        self.assertEqual(self.snapshot(), saved)

    @unittest.skipUnless(os.name == "nt", "Fault injection into Windows TxF publisher")
    def test_idle_verification_failure_rolls_back_new_outputs(self):
        verify = batch_publish._verify_applied

        def inject(files, root, entry, applied):
            verify(files, root, entry, applied)
            if entry.target == self.root / INTENT and b'"idle"' in entry.target.read_bytes():
                raise SyncError("injected_idle")

        with patch("src.batch_publish._verify_applied", side_effect=inject):
            with self.assertRaisesRegex(SyncError, "injected_idle"):
                self.cycle()
        self.assertEqual(self.snapshot(), {})

    @unittest.skipUnless(os.name == "nt", "Fault injection into Windows TxF cleanup")
    def test_committed_cleanup_failure_retains_state_and_blocks_next_run(self):
        self.complete()
        self.date += timedelta(days=7)
        original = batch_publish._check_backups

        def inject(files, entries, *, discard=False):
            if discard:
                raise OSError
            original(files, entries)

        with patch("src.batch_publish._check_backups", side_effect=inject):
            with self.assertRaisesRegex(SyncError, "written_cleanup_failed"):
                self.cycle()
        self.assertEqual(json.loads((self.root / INTENT).read_bytes())["status"], "idle")
        with self.assertRaisesRegex(SyncError, "recovery_required"):
            self.cycle()

    @unittest.skipUnless(os.name == "nt", "Windows legacy CLI exclusion")
    def test_legacy_write_cannot_bypass_p3_state(self):
        self.complete()
        args = ["--all-projects", "--tree-fixture", str(self.fixture),
                "--projects", str(FIXTURES / "p2_projects.json"),
                "--settings", str(ROOT / "config/sync_settings.json")]
        log = io.StringIO()
        before = self.snapshot()
        with contextlib.redirect_stderr(log):
            self.assertEqual(main(args, repo_root=self.root), 1)
        self.assertIn("incremental_required", log.getvalue())
        self.assertEqual(before, self.snapshot())

    @unittest.skipUnless(os.name == "nt", "Windows isolated CLI entry point")
    def test_normal_module_cli_can_write_in_a_fixture_copy(self):
        shutil.copytree(ROOT / "src", self.root / "src", ignore=shutil.ignore_patterns("__pycache__"))
        result = subprocess.run(
            [sys.executable, "-B", "-m", "src.main", "--incremental", "--all-projects",
             "--tree-fixture", self.fixture.name, "--projects", str(FIXTURES / "p2_projects.json"),
             "--settings", str(ROOT / "config/sync_settings.json")],
            cwd=self.root, capture_output=True, check=False, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"status=partial", result.stdout)
        self.assertEqual(json.loads((self.root / INTENT).read_bytes())["status"], "idle")
