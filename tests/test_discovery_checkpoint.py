import json
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

from src.config import load_projects
from src.discovery_checkpoint import Pass, restore, snapshot
from src.errors import SyncError
from src.fixture_source import FixtureSource
from src.page_discovery import discover
from src.state_manager import canonical, digest
from src.validator import Deadline

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class WorklistTest(unittest.TestCase):
    def setUp(self):
        self.projects = load_projects(FIXTURES / "p2_projects.json")
        self.source = FixtureSource(FIXTURES / "p2_tree.json")
        self.calls = []

    def step(self, state):
        def request(method, *args):
            self.calls.append((method, *args))
            return getattr(self.source, method)(*args)

        before = len(self.calls)
        state.step(request)
        state.requests += len(self.calls) - before

    def resume(self, first, second=None):
        return restore(self.projects, json.loads(canonical(snapshot(first, second))))

    def finish(self, state):
        while state.tasks:
            self.step(state)
        state.verify_graph()

    def test_repeated_short_slices_resume_both_passes_without_reissuing_requests(self):
        uninterrupted = Pass(self.projects)
        self.finish(uninterrupted)
        expected = self.calls.copy()
        self.calls.clear()
        completed = []
        first, second = Pass(self.projects), None
        slices = 0
        while second is None or second.tasks:
            current = first if second is None else second
            start = len(self.calls)
            while current.tasks and len(self.calls) - start < 2:
                self.step(current)
            slices += 1
            self.assertLess(slices, 50)
            first, second = self.resume(first, second)
            if not first.tasks and second is None:
                completed = self.calls.copy()
                second = Pass(self.projects)
        self.assertEqual(completed, expected)
        self.assertEqual(self.calls, expected + expected)
        self.assertEqual(first.trees, discover(self.projects, self.source, Deadline(120)))
        self.assertEqual(second.trees, first.trees)
        self.assertGreater(slices, 10)
        self.assertEqual(first.requests + second.requests, len(self.calls))

    def test_restored_query_cursor_keeps_cumulative_listing_limits(self):
        first = Pass(self.projects)
        while not (first.tasks[-1].stage == "list" and first.tasks[-1].cursor == "second"):
            self.step(first)
        count = len(self.calls)
        first, _ = self.resume(first)
        with patch("src.page_discovery.MAX_LIST_REQUESTS", 1):
            with self.assertRaisesRegex(SyncError, "discovery_limit"):
                self.step(first)
        self.assertEqual(len(self.calls), count)
        self.step(first)
        self.assertEqual(self.calls[count:], [("query_data_source", str(UUID(int=6)), "second")])
        with patch("src.page_discovery.MAX_PAGES", first.pages):
            with self.assertRaisesRegex(SyncError, "discovery_limit"):
                self.step(first)
        first, _ = self.resume(first)
        with patch("src.page_discovery.MAX_OBJECTS", len(first.owners)):
            with self.assertRaisesRegex(SyncError, "discovery_limit"):
                self.step(first)

    def test_ancestry_and_cursor_cycles_are_detected_after_restore(self):
        first = Pass(self.projects)
        while not (first.tasks[-1].stage == "list" and first.tasks[-1].cursor == "second"):
            self.step(first)
        first, _ = self.resume(first)
        query = self.source.data["queries"][str(UUID(int=6))]["second"]
        query.update(has_more=True, next_cursor="second")
        with self.assertRaisesRegex(SyncError, "discovery_cursor"):
            self.step(first)

        self.source = FixtureSource(FIXTURES / "p2_tree.json")
        first = Pass(self.projects)
        root = str(UUID(int=1))
        self.source.data["children"][root][""]["results"].insert(0, {
            "id": root, "object": "block", "type": "child_page", "child_page": {}, "has_children": True,
            "parent": {"type": "page_id", "page_id": root},
        })
        self.step(first)
        self.step(first)
        first, _ = self.resume(first)
        with self.assertRaisesRegex(SyncError, "discovery_cycle"):
            self.step(first)

    def test_corrupt_worklist_and_counters_stop_even_with_recomputed_envelope(self):
        first = Pass(self.projects)
        self.step(first)
        saved = json.loads(canonical(snapshot(first, None)))
        for field, new_value in (("requests", 0), ("active", []), ("owners", [])):
            with self.subTest(field=field):
                altered = json.loads(canonical(saved))
                altered["first"][field] = new_value
                altered["integrity"] = digest(canonical({key: val for key, val in altered.items()
                                                         if key != "integrity"}))
                with self.assertRaisesRegex(SyncError, "state_checkpoint_invalid"):
                    restore(self.projects, altered)

    def test_cross_project_duplicate_is_rejected(self):
        from dataclasses import replace

        self.projects = (self.projects[0], replace(self.projects[1], root_ids=(UUID(int=2),)))
        with self.assertRaisesRegex(SyncError, "discovery_ownership"):
            self.finish(Pass(self.projects))

    def test_signed_url_in_candidate_metadata_is_not_checkpointed(self):
        first = Pass(self.projects)
        page = self.source.data["pages"][str(UUID(int=1))]["discovery"]
        title = next(value for value in page["properties"].values() if value["type"] == "title")
        title["title"][0]["plain_text"] = "https://example.invalid/file&quest;signature=fixture-secret"
        with self.assertRaisesRegex(SyncError, "^state_schema$"):
            self.step(first)
        self.assertNotIn(b"fixture-secret", canonical(snapshot(first, None)))
