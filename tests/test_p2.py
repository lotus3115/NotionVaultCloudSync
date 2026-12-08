import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from email.message import Message
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
from uuid import UUID

from src.batch_publish import _apply, publish
from src.config import Settings
from src.errors import SyncError
from src.link_resolver import resolve
from src.main import main
from src.notion_client import NotionClient
from src.validator import Deadline
from src.windows_file_transaction import WindowsFiles

FIXTURES = Path(__file__).absolute().parent / "fixtures"
ROOT = FIXTURES.parents[1]
PAGE = Path("vaults/sample/_NotionSync/pages") / f"{UUID(int=1).hex}.md"
INDEX = Path("vaults/sample/_NotionSync/_Index.md")


class TreeTest(unittest.TestCase):
    def setUp(self):
        self.linux_fixture = None
        if sys.platform == "linux":
            from test_linux_file_operations import SESSION
            if SESSION is None:
                self.skipTest("Linux tree cases require the isolated fixture launcher")
        directory = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        if sys.platform == "linux":
            self.linux_fixture = SESSION.fixture_child(self.root)
            self.addCleanup(self.linux_fixture.close)
        self.fixture = self.root / "tree.json"
        self.fixture.write_bytes((FIXTURES / "p2_tree.json").read_bytes())
        self.settings = self.root / "settings.json"
        self.settings.write_bytes((ROOT / "config/sync_settings.json").read_bytes())
        self.projects = self.root / "projects.json"
        self.projects.write_bytes((FIXTURES / "p2_projects.json").read_bytes())

    def cli(self, *flags, selection=("--all-projects",)):
        log = io.StringIO()
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log), patch(
            "socket.socket", side_effect=AssertionError("network"),
        ):
            code = main([*selection, "--settings", str(self.settings), "--projects", str(self.projects),
                         "--tree-fixture", str(self.fixture), *flags], repo_root=self.root,
                        linux_fixture=self.linux_fixture)
        return code, log.getvalue()

    def change(self, path, modifier):
        document = json.loads(path.read_bytes())
        modifier(document)
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    def snapshot(self):
        return {p.relative_to(self.root): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.root.rglob("*") if p.is_file() and p.suffix != ".json"}

    def test_cli_sequence_links_and_protected_files(self):
        for directory in (".obsidian", "_LocalNotes", "_AIAnalysis", "_Canvas"):
            protected = self.root / "vaults/sample" / directory / "test.txt"
            protected.parent.mkdir(parents=True, exist_ok=True)
            protected.write_bytes(b"keep")
        initial = self.snapshot()
        self.assertIn("would_write", self.cli("--dry-run")[1])
        self.assertEqual(self.snapshot(), initial)
        self.assertFalse((self.root / INDEX).exists())
        code, log = self.cli()
        self.assertEqual(code, 0, log)
        self.assertIn("status=written pages=6", log)
        self.assertIn("duplicates=1", log)
        self.assertNotIn("試験ページ", log)
        self.assertIn(f"[[{UUID(int=2).hex}|子ページ]]", (self.root / PAGE).read_text(encoding="utf-8"))
        self.assertIn("data_source", (self.root / INDEX).read_text(encoding="utf-8"))
        other = self.root / "vaults/second/_NotionSync/pages" / f"{UUID(int=4).hex}.md"
        self.assertIn("https://www.notion.so/", other.read_text(encoding="utf-8"))
        after = self.snapshot()
        self.assertEqual({path: after[path] for path in initial}, initial)
        self.assertIn("unchanged", self.cli()[1])
        self.assertEqual(self.snapshot(), after)

    def test_incomplete_and_missing_unselected_source_preserve_old_output(self):
        self.assertEqual(self.cli()[0], 0)
        after = self.snapshot()
        self.change(self.fixture, lambda tree: tree["children"][str(UUID(int=4))][""].update(
            request_status={"type": "incomplete"}))
        self.assertIn("discovery_incomplete", self.cli(selection=("--project", "sample"))[1])
        self.assertEqual(self.snapshot(), after)

    def test_cursor_repeat(self):
        self.change(self.fixture, lambda tree: tree["children"][str(UUID(int=1))]["next"].update(
            has_more=True, next_cursor="next"))
        self.assertIn("discovery_cursor", self.cli()[1])
        self.assertFalse((self.root / "vaults").exists())

    def test_cyclic_ancestry(self):
        def cycle(tree):
            a, b = (str(UUID(int=n)) for n in (1, 2))
            tree["children"][b][""]["results"] = [
                {"object": "block", "id": a, "parent": {"type": "page_id", "page_id": b},
                 "type": "child_page", "child_page": {}, "has_children": False},
            ]

        self.change(self.fixture, cycle)
        self.assertIn("discovery_cycle", self.cli()[1])

    def test_missing_query_cursor(self):
        self.change(self.fixture, lambda tree: tree["queries"][str(UUID(int=6))].pop("second"))
        self.assertIn("fixture_missing", self.cli()[1])

    def test_invalid_parents_and_conflicting_list_fields(self):
        self.change(self.fixture, lambda tree: tree["data_sources"][str(UUID(int=6))]["parent"].update(
            database_id=str(UUID(int=9))))
        self.assertIn("discovery_parent", self.cli()[1])
        self.fixture.write_bytes((FIXTURES / "p2_tree.json").read_bytes())
        self.change(self.fixture, lambda tree: tree["children"][str(UUID(int=4))][""].update(
            next_cursor="unexpected"))
        self.assertIn("discovery_cursor", self.cli()[1])

    def test_discovery_page_limit_and_deadline(self):
        with patch("src.page_discovery.MAX_PAGES", 2):
            self.assertIn("discovery_limit", self.cli()[1])
        with patch("src.validator.Deadline.remaining", side_effect=SyncError("deadline")):
            self.assertIn("deadline", self.cli()[1])
        self.assertFalse((self.root / "vaults").exists())

    def test_failed_page_validation_keeps_pages_and_indexes(self):
        self.assertEqual(self.cli()[0], 0)
        before = self.snapshot()
        for field, value, expected in (
            ("after", {"error": 403}, "api_403"),
            ("markdown", {"error": 404}, "api_404"),
        ):
            self.fixture.write_bytes((FIXTURES / "p2_tree.json").read_bytes())
            self.change(self.fixture, lambda tree: tree["pages"][str(UUID(int=4))].update({field: value}))
            self.assertIn(expected, self.cli()[1])
            self.assertEqual(self.snapshot(), before)
        for update, expected in (
            ({"truncated": True}, "api_incomplete"),
            ({"unknown_block_ids": [str(UUID(int=99))]}, "api_incomplete"),
            ({"markdown": "https://example.invalid/a?token=synthetic"}, "url_query"),
        ):
            self.fixture.write_bytes((FIXTURES / "p2_tree.json").read_bytes())
            self.change(self.fixture, lambda tree: tree["pages"][str(UUID(int=4))]["markdown"].update(update))
            code, log = self.cli()
            self.assertEqual(code, 1)
            self.assertIn(expected, log)
            self.assertNotIn("synthetic", log)
            self.assertEqual(self.snapshot(), before)
        self.fixture.write_bytes((FIXTURES / "p2_tree.json").read_bytes())
        self.change(self.fixture, lambda tree: tree["pages"][str(UUID(int=4))]["after"].update(
            last_edited_time="2026-12-07T00:01:00Z"))
        self.assertIn("page_changed", self.cli()[1])
        self.assertEqual(self.snapshot(), before)

    def test_title_change_keeps_path_and_undiscovered_page(self):
        self.assertEqual(self.cli()[0], 0)
        first = self.root / PAGE
        old = first.read_bytes()
        stale = self.root / "vaults/sample/_NotionSync/pages" / f"{UUID(int=10).hex}.md"
        stale_snapshot = stale.read_bytes(), stale.stat().st_mtime_ns

        def rename(tree):
            for name in ("discovery", "before", "after"):
                tree["pages"][str(UUID(int=1))][name]["properties"]["Name"]["title"][0]["plain_text"] = "改名"
            tree["queries"][str(UUID(int=6))]["second"]["results"] = []

        self.change(self.fixture, rename)
        code, log = self.cli()
        self.assertEqual(code, 0, log)
        self.assertNotEqual(first.read_bytes(), old)
        self.assertEqual((stale.read_bytes(), stale.stat().st_mtime_ns), stale_snapshot)
        self.assertIn("旧ページ 1 件", (self.root / INDEX).read_text(encoding="utf-8"))

    def test_path_case_collision(self):
        upper = (self.root / INDEX).with_name("_INDEX.md")
        upper.parent.mkdir(parents=True)
        upper.write_bytes(b"manual")
        self.assertIn("output_case_collision", self.cli()[1])
        self.assertEqual(upper.read_bytes(), b"manual")

    def test_directory_junction_stops_before_publishing(self):
        pages = (self.root / PAGE).parent
        pages.parent.mkdir(parents=True)
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        if os.name == "nt":
            completed = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(pages), str(elsewhere)],
                                       capture_output=True, check=False)
            self.assertEqual(completed.returncode, 0)
            self.addCleanup(pages.rmdir)
            self.assertIn("unsafe_output_path", self.cli()[1])
        else:
            pages.symlink_to(elsewhere, target_is_directory=True)
            self.addCleanup(pages.unlink)
            self.assertEqual(self.cli()[0], 1)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_selected_output_is_isolated(self):
        code, log = self.cli(selection=("--project", "second"))
        self.assertEqual(code, 0, log)
        self.assertIn("status=written pages=1", log)
        self.assertFalse((self.root / "vaults/sample").exists())

    def test_existing_output_in_different_project_holds_move(self):
        self.assertEqual(self.cli()[0], 0)
        snapshot = self.snapshot()

        def move_root(data):
            root = str(UUID(int=9))
            data["projects"][0]["root_page_ids"].remove(root)
            data["projects"][1]["root_page_ids"].append(root)

        self.change(self.projects, move_root)
        self.assertIn("project_move_pending", self.cli()[1])
        self.assertEqual(self.snapshot(), snapshot)

    def test_attachment_secret_absent_from_output_and_log(self):
        attachment = ('<file src="https://prod-files-secure.s3.us-west-2.amazonaws.com/'
                      'synthetic?signature=private">合成試験.pdf</file>')
        self.change(self.fixture, lambda tree: tree["pages"][str(UUID(int=1))]["markdown"].update(
            markdown=attachment))
        code, log = self.cli()
        self.assertEqual(code, 0, log)
        self.assertNotIn("signature", log)
        page = (self.root / PAGE).read_text(encoding="utf-8")
        self.assertIn("合成試験.pdf（未同期）", page)
        self.assertNotIn("signature", page)

    def test_cross_project_overlap(self):
        self.change(self.projects, lambda data: data["projects"][1]["root_page_ids"].append(str(UUID(int=8))))
        self.assertIn("discovery_ownership", self.cli()[1])

    def test_unmanaged_index_and_global_size_limit(self):
        index = self.root / INDEX
        index.parent.mkdir(parents=True)
        index.write_bytes(b"manual")
        self.assertIn("output_not_managed", self.cli()[1])
        self.assertEqual(index.read_bytes(), b"manual")
        self.change(self.settings, lambda data: data.update(max_current_bytes=100))
        index.unlink()
        self.assertIn("current_size", self.cli()[1])

    @unittest.skipUnless(os.name == "nt", "Windows TxF injection; Linux has its own index failure test")
    def test_empty_folder_can_be_written_after_rollback(self):
        fail = WindowsFiles.move

        def fail_index(instance, txn, source, target, *, replace):
            if target.name == "_Index.md":
                raise SyncError("injected")
            fail(instance, txn, source, target, replace=replace)

        with patch.object(WindowsFiles, "move", fail_index):
            self.assertIn("injected", self.cli()[1])
        self.assertEqual(self.snapshot(), {})
        self.assertEqual(self.cli()[0], 0)


@unittest.skipUnless(os.name == "nt", "Windows TxF rollback and Windows fault injection")
class RollbackTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.first = self.root / PAGE
        self.second = self.first.with_name(f"{UUID(int=2).hex}.md")
        self.last = self.root / INDEX
        self.first.parent.mkdir(parents=True)

    def abort_last(self, *, previous=None, interference=None):
        current = {} if previous is None else {self.first: previous}
        if previous is not None:
            self.first.write_bytes(previous)
        mtime = self.first.stat().st_mtime_ns if previous is not None else None

        def intercept(files, root, entry, deadline):
            if entry.target == self.last:
                if interference is not None:
                    interference()
                raise SyncError("injected")
            return _apply(files, root, entry, deadline)

        with patch("src.batch_publish._apply", side_effect=intercept):
            with self.assertRaisesRegex(SyncError, "injected" if interference is None else "rollback_failed"):
                publish(self.root, {self.first: b"new", self.second: b"another", self.last: b"index"},
                        current, Deadline(10))
        return mtime

    def test_new_outputs_removed_in_reverse_after_index_failure(self):
        deleted = []
        delete = WindowsFiles.delete

        def record(files, txn, path):
            if path.suffix == ".md":
                deleted.append(path)
            delete(files, txn, path)

        with patch.object(WindowsFiles, "delete", record):
            self.abort_last()
        self.assertEqual(deleted, [self.second, self.first])
        self.assertFalse(self.first.exists())

    def test_mixed_rollback_restores_original_content_and_mtime(self):
        timestamp = self.abort_last(previous=b"old")
        self.assertEqual(self.first.read_bytes(), b"old")
        self.assertEqual(self.first.stat().st_mtime_ns, timestamp)
        self.assertFalse(self.second.exists())

    def test_changed_third_party_file_is_not_removed(self):
        self.abort_last(interference=lambda: self.first.write_bytes(b"third"))
        self.assertEqual(self.first.read_bytes(), b"third")
        self.assertFalse(self.second.exists())

    def test_same_content_distinct_identity_is_not_removed(self):
        replacement = self.first.with_suffix(".other")
        replacement.write_bytes(b"new")

        def interfere():
            info = self.first.stat()
            os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.replace(replacement, self.first)

        self.abort_last(interference=interfere)
        self.assertEqual(self.first.read_bytes(), b"new")

    def test_changed_third_party_existing_file_is_not_restored(self):
        self.abort_last(previous=b"old", interference=lambda: self.first.write_bytes(b"third"))
        self.assertEqual(self.first.read_bytes(), b"third")

    def test_new_name_competitor_is_not_overwritten(self):
        move = WindowsFiles.move

        def interpose(files, txn, source, target, *, replace):
            target.write_bytes(b"third")
            move(files, txn, source, target, replace=replace)

        with patch.object(WindowsFiles, "move", interpose):
            with self.assertRaisesRegex(SyncError, "output_replace"):
                publish(self.root, {self.first: b"new"}, {}, Deadline(10))
        self.assertEqual(self.first.read_bytes(), b"third")

    def test_hardlink_is_preserved_on_rollback_conflict(self):
        other = self.first.with_suffix(".other")
        self.abort_last(interference=lambda: os.link(self.first, other))
        self.assertEqual(other.read_bytes(), b"new")
        self.assertTrue(self.first.exists())

    def test_existing_only_rollback(self):
        self.first.write_bytes(b"old")
        old = self.first.stat().st_mtime_ns
        def modify_then_fail(files, root, entry, deadline):
            if entry.target == self.last:
                raise SyncError("forced")
            return _apply(files, root, entry, deadline)

        with patch("src.batch_publish._apply", side_effect=modify_then_fail):
            with self.assertRaisesRegex(SyncError, "forced"):
                publish(self.root, {self.first: b"updated", self.last: b"index"}, {self.first: b"old"}, Deadline(10))
        self.assertEqual((self.first.read_bytes(), self.first.stat().st_mtime_ns), (b"old", old))

    def test_staging_hash_failure_has_no_generated_output(self):
        with patch("src.batch_publish._digest", return_value=bytes(32)):
            with self.assertRaisesRegex(SyncError, "staging_integrity"):
                publish(self.root, {self.first: b"new"}, {}, Deadline(10))
        self.assertFalse(self.first.exists())

    def test_cleanup_failure_rolls_back(self):
        self.first.write_bytes(b"old")
        with patch("src.batch_publish._check_backups", side_effect=SyncError("cleanup_injected")):
            with self.assertRaisesRegex(SyncError, "cleanup_injected"):
                publish(self.root, {self.first: b"new"}, {self.first: b"old"}, Deadline(10))
        self.assertEqual(self.first.read_bytes(), b"old")

    def test_cleanup_failure_after_commit_preserves_updated_output_and_backup(self):
        from src.batch_publish import _check_backups

        self.first.write_bytes(b"old")

        def fail_after_commit(files, entries, *, discard=False):
            if discard:
                raise SyncError("cleanup_injected")
            _check_backups(files, entries)

        with patch("src.batch_publish._check_backups", side_effect=fail_after_commit):
            with self.assertRaisesRegex(SyncError, "written_cleanup_failed"):
                publish(self.root, {self.first: b"new"}, {self.first: b"old"}, Deadline(10))
        self.assertEqual(self.first.read_bytes(), b"new")
        backups = list(self.first.parent.glob(".notion-vault-*.tmp"))
        self.assertEqual([backup.read_bytes() for backup in backups], [b"old"])

    def test_unmanaged_path_is_rejected_by_publisher(self):
        target = self.first.parent / "manual.md"
        target.write_bytes(b"keep")
        with self.assertRaisesRegex(SyncError, "unsafe_output_path"):
            publish(self.root, {target: b"new"}, {target: b"keep"}, Deadline(10))
        self.assertEqual(target.read_bytes(), b"keep")

    def test_external_edit_is_blocked_between_verification_and_restore(self):
        move = WindowsFiles.move
        attempted = []

        def interpose(files, txn, source, target, *, replace):
            if target == self.first and attempted:
                process = subprocess.run(
                    [sys.executable, "-B", "-c",
                     "from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(b'external')",
                     str(target)], capture_output=True, check=False,
                )
                self.assertNotEqual(process.returncode, 0)
            attempted.append(target)
            move(files, txn, source, target, replace=replace)

        with patch.object(WindowsFiles, "move", interpose):
            self.abort_last(previous=b"old")
        self.assertGreaterEqual(attempted.count(self.first), 2)
        self.assertEqual(self.first.read_bytes(), b"old")


class ContractTest(unittest.TestCase):
    def test_query_retries_keep_post_body_and_observe_deadline(self):
        time = [0.0]
        requests = []

        class Opener:
            def open(self, request, timeout):
                requests.append((time[0], request))
                if len(requests) <= 2:
                    headers = Message()
                    headers["Retry-After"] = "3"
                    raise HTTPError(request.full_url, (429, 529)[len(requests) - 1], "", headers, io.BytesIO())
                return io.BytesIO(b"{}")

        def sleep(seconds):
            time[0] += seconds

        def client(seconds):
            return NotionClient(Settings(), Deadline(seconds, clock=lambda: time[0]), opener=Opener(),
                                environ={"NOTION_TOKEN": "synthetic"}, sleep=sleep, jitter=lambda: 0.0)

        client(10).query_data_source(UUID(int=1).hex, "next")
        self.assertEqual([at for at, _ in requests], [0, 3, 6])
        self.assertTrue(all(request.method == "POST" and request.data == requests[0][1].data
                            for _, request in requests))
        requests.clear()
        with self.assertRaisesRegex(SyncError, "deadline"):
            client(2).query_data_source(UUID(int=1).hex)
        self.assertEqual(len(requests), 1)
    def test_only_explicit_supported_attachment_is_replaced(self):
        original = ('<file src="https://prod-files-secure.s3.us-west-2.amazonaws.com/'
                    'synthetic?signature=private">合成添付.pdf</file>')
        self.assertEqual(resolve(original, set()), "合成添付.pdf（未同期）")
        unsupported = original.replace(".com/", ".com.example.invalid/")
        self.assertEqual(resolve(unsupported, set()), unsupported)
    def test_conservative_link_conversion(self):
        identifier = UUID(int=1)
        plain = f"[日本語](https://www.notion.so/{identifier.hex})"
        preserved = (
            "```\n" + plain + "\n```",
            "~~~\n" + plain + "\n~~~",
            "`\n" + plain + "\n`",
            "<div>\n" + plain + "\n</div>",
            "!" + plain,
            "\\" + plain,
            plain.replace("notion.so", "notion.so.example.invalid"),
            plain.replace(")", "#block)"),
        )
        self.assertEqual(resolve(plain, {identifier}), f"[[{identifier.hex}|日本語]]")
        for text in preserved:
            with self.subTest(text=text):
                self.assertEqual(resolve(text, {identifier}), text)
    def test_request_contract(self):
        requests = []

        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                return io.BytesIO(b"{}")

        time = [0.0]

        def sleep(seconds):
            time[0] += seconds

        client = NotionClient(Settings(), Deadline(20, clock=lambda: time[0]), opener=Opener(),
                             environ={"NOTION_TOKEN": "synthetic"}, sleep=sleep)
        item = UUID(int=1)
        client.get_children(item.hex, "cursor?&=+")
        client.get_database(item.hex)
        client.get_data_source(item.hex)
        client.query_data_source(item.hex, "cursor")
        self.assertEqual([request.method for request in requests], ["GET", "GET", "GET", "POST"])
        self.assertTrue(all(urlsplit(request.full_url).netloc == "api.notion.com" for request in requests))
        self.assertEqual(parse_qs(urlsplit(requests[0].full_url).query),
                         {"page_size": ["100"], "start_cursor": ["cursor?&=+"]})
        self.assertEqual(json.loads(requests[-1].data), {"page_size": 100, "start_cursor": "cursor"})
        with self.assertRaisesRegex(SyncError, "api_endpoint"):
            client._request("delete", item.hex)
        self.assertEqual(len(requests), 4)
