import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from src.config import load_project, load_settings
from src.errors import SyncError
from src.main import main
from src.notion_client import NotionClient
from src.sync_engine import sync_page
from src.validator import Deadline

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
PAGE_ID = "00000000-0000-4000-8000-000000000001"
RELATIVE = Path("vaults/sample/_NotionSync/pages") / (PAGE_ID.replace("-", "") + ".md")


class OfflineTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.fixture = self.root / "fixture.json"
        self.projects = self.root / "projects.json"
        self.settings = self.root / "sync_settings.json"
        self.fixture.write_bytes((FIXTURES / "page.json").read_bytes())
        self.projects.write_bytes((FIXTURES / "projects.json").read_bytes())
        self.settings.write_bytes((ROOT / "config" / "sync_settings.json").read_bytes())
        self.destination = self.root / RELATIVE

    def run_cli(self, *flags):
        output, errors = io.StringIO(), io.StringIO()
        arguments = [
            "--project", "sample", "--fixture", str(self.fixture),
            "--projects", str(self.projects), "--settings", str(self.settings), *flags,
        ]
        with redirect_stdout(output), redirect_stderr(errors), patch(
            "socket.socket", side_effect=AssertionError("offline mode attempted network access")
        ):
            code = main(arguments, repo_root=self.root)
        return code, output.getvalue() + errors.getvalue()

    def alter(self, file, update):
        data = json.loads(file.read_bytes())
        update(data)
        file.write_text(json.dumps(data), encoding="utf-8")

    def test_fixture_matches_expected_bytes_and_second_run_is_a_noop(self):
        self.assertEqual(self.run_cli()[0], 0)
        expected = (
            '---\ntitle: "試験ページ \\"α\\""\nproject: "sample"\n'
            'notion_id: "00000000-0000-4000-8000-000000000001"\n'
            'notion_url: "https://www.notion.so/00000000000040008000000000000001"\n'
            'notion_last_edited_time: "2026-12-06T00:00:00Z"\n'
            'parent_notion_id: null\nsource: "notion"\n---\n\n'
            '# 試験ページ\n\n合成データです。\n'
        ).encode("utf-8")
        self.assertEqual(self.destination.read_bytes(), expected)
        previous = self.destination.stat().st_mtime_ns
        self.assertIn("unchanged", self.run_cli()[1])
        self.assertEqual(self.destination.stat().st_mtime_ns, previous)

    def test_empty_page_and_renamed_title_keep_the_same_path(self):
        self.assertEqual(self.run_cli()[0], 0)
        def rename(data):
            data["markdown"]["markdown"] = ""
            for key in ("before", "after"):
                data[key]["properties"]["title"]["title"][0]["plain_text"] = "改名後"
        self.alter(self.fixture, rename)
        self.assertEqual(self.run_cli()[0], 0)
        self.assertIn('title: "改名後"', self.destination.read_text(encoding="utf-8"))
        self.assertTrue(self.destination.read_bytes().endswith(b"\n---\n"))
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])

    def test_dry_run_creates_no_output_and_keeps_existing_bytes(self):
        self.assertIn("would_write", self.run_cli("--dry-run")[1])
        self.assertFalse((self.root / "vaults").exists())
        self.assertFalse((self.root / "state").exists())
        self.assertEqual(self.run_cli()[0], 0)
        previous = self.destination.read_bytes(), self.destination.stat().st_mtime_ns
        self.alter(self.fixture, lambda item: item["markdown"].update(markdown="new text"))
        self.assertIn("would_write", self.run_cli("--dry-run")[1])
        self.assertEqual((self.destination.read_bytes(), self.destination.stat().st_mtime_ns), previous)

    def test_incomplete_and_malformed_data_preserves_last_good_output(self):
        self.assertEqual(self.run_cli()[0], 0)
        previous = self.destination.read_bytes(), self.destination.stat().st_mtime_ns
        pristine = json.loads((FIXTURES / "page.json").read_bytes())
        updates = [
            lambda data: data["markdown"].update(truncated=True),
            lambda data: data["markdown"].update(unknown_block_ids=[PAGE_ID]),
            lambda data: data["markdown"].update(markdown="<UNKNOWN block_id='x' />"),
            lambda data: data["markdown"].pop("markdown"),
            lambda data: data["markdown"].update(id="00000000-0000-4000-8000-000000000002"),
            lambda data: data["markdown"].update(warnings=["private"]),
            lambda data: data["after"].update(last_edited_time="2026-12-06T01:00:00Z"),
        ]
        for update in updates:
            with self.subTest(update=update):
                invalid = copy.deepcopy(pristine)
                update(invalid)
                self.fixture.write_text(json.dumps(invalid), encoding="utf-8")
                self.assertEqual(self.run_cli()[0], 1)
                self.assertEqual((self.destination.read_bytes(), self.destination.stat().st_mtime_ns), previous)
        self.fixture.write_text("{secret-invalid-json", encoding="utf-8")
        code, log = self.run_cli()
        self.assertEqual(code, 1)
        self.assertNotIn("secret-invalid-json", log)
        self.assertEqual(self.destination.read_bytes(), previous[0])

    def test_rejects_unsafe_settings_and_project_identifiers(self):
        for key in ("../sample", r"C:\escape", "AUX", "Sample", "sample."):
            with self.subTest(key=key):
                self.projects.write_bytes((FIXTURES / "projects.json").read_bytes())
                self.alter(self.projects, lambda data: data["projects"][0].update(key=key))
                self.assertEqual(self.run_cli()[0], 1)
        self.projects.write_bytes((FIXTURES / "projects.json").read_bytes())
        self.alter(self.projects, lambda data: data["projects"].append(data["projects"][0]))
        self.assertEqual(self.run_cli()[0], 1)
        self.projects.write_bytes((FIXTURES / "projects.json").read_bytes())
        self.alter(self.projects, lambda data: data["projects"][0].update(root_page_ids=["not-an-id"]))
        self.assertEqual(self.run_cli()[0], 1)
        self.projects.write_bytes((FIXTURES / "projects.json").read_bytes())
        self.alter(self.settings, lambda data: data.update(request_timeout_seconds=16))
        self.assertEqual(self.run_cli()[0], 1)
        self.assertFalse((self.root / "vaults").exists())

    def test_disabled_sample_and_size_limit(self):
        self.projects.write_bytes((ROOT / "config" / "projects.json").read_bytes())
        self.assertEqual(self.run_cli()[0], 1)
        self.projects.write_bytes((FIXTURES / "projects.json").read_bytes())
        self.alter(self.settings, lambda data: data.update(max_markdown_bytes=20))
        self.assertEqual(self.run_cli()[0], 1)
        self.assertFalse((self.root / "vaults").exists())

    def test_size_limit_protects_previous_output(self):
        self.assertEqual(self.run_cli()[0], 0)
        previous = self.destination.read_bytes()
        self.alter(self.settings, lambda data: data.update(max_current_bytes=300))
        self.alter(self.fixture, lambda data: data["markdown"].update(markdown="x" * 300))
        self.assertEqual(self.run_cli()[0], 1)
        self.assertEqual(self.destination.read_bytes(), previous)

    def test_protected_folders_and_unmanaged_collision(self):
        for name in (".obsidian", "_LocalNotes", "_AIAnalysis", "_Canvas"):
            local = self.root / "vaults" / "sample" / name / "local.txt"
            local.parent.mkdir(parents=True)
            local.write_bytes(b"local notes")
        self.destination.parent.mkdir(parents=True)
        self.destination.write_bytes(b"personal file")
        self.assertEqual(self.run_cli()[0], 1)
        self.assertEqual(self.destination.read_bytes(), b"personal file")
        for name in (".obsidian", "_LocalNotes", "_AIAnalysis", "_Canvas"):
            local = self.root / "vaults" / "sample" / name / "local.txt"
            self.assertEqual(local.read_bytes(), b"local notes")

    def test_directory_case_collision(self):
        (self.root / "Vaults").mkdir()
        self.assertEqual(self.run_cli()[0], 1)
        self.assertEqual(list((self.root / "Vaults").iterdir()), [])

    def test_redirected_directory_is_rejected(self):
        self.destination.parent.parent.mkdir(parents=True)
        target = self.root / "elsewhere"
        target.mkdir()
        link = self.destination.parent
        if os.name == "nt":
            result = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(target, target_is_directory=True)
        self.assertEqual(self.run_cli()[0], 1)
        self.assertEqual(list(target.iterdir()), [])

    def test_failed_replace_preserves_output_and_cleans_temporary_files(self):
        self.assertEqual(self.run_cli()[0], 0)
        previous = self.destination.read_bytes()
        self.alter(self.fixture, lambda data: data["markdown"].update(markdown="revised content"))
        with patch("src.sync_engine.os.replace", side_effect=PermissionError("private path")):
            code, log = self.run_cli()
        self.assertEqual(code, 1)
        self.assertNotIn("private path", log)
        self.assertEqual(self.destination.read_bytes(), previous)
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])

    def test_stage_cleanup_failure_preserves_output(self):
        self.assertEqual(self.run_cli()[0], 0)
        previous = self.destination.read_bytes()
        self.alter(self.fixture, lambda data: data["markdown"].update(markdown="revised"))
        cleanup = tempfile.TemporaryDirectory.__exit__

        def fail_after_cleanup(directory, *exc):
            cleanup(directory, *exc)
            raise PermissionError("private staging path")

        with patch("src.sync_engine.tempfile.TemporaryDirectory.__exit__", fail_after_cleanup):
            self.assertEqual(self.run_cli()[0], 1)
        self.assertEqual(self.destination.read_bytes(), previous)
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])

    def test_staging_integrity_failure_never_creates_output_directory(self):
        with patch("src.sync_engine._digest", return_value=b"corrupt"):
            self.assertIn("staging_integrity", self.run_cli()[1])
        self.assertFalse((self.root / "vaults").exists())

    def test_mocked_http_errors_preserve_output_and_any_state(self):
        self.assertEqual(self.run_cli()[0], 0)
        previous = self.destination.read_bytes()
        state = self.root / "state" / "sync_state.json"
        state.parent.mkdir()
        state.write_bytes(b"previous-state")
        settings = load_settings(self.settings)
        project = load_project(self.projects, "sample")
        for status in (401, 403, 404, 429, 529, 503):
            with self.subTest(status=status):
                ticks = [0.0]
                deadline = Deadline(120, clock=lambda: ticks[0])
                def sleep(seconds):
                    ticks[0] += seconds

                def fail(*args, **kwargs):
                    raise HTTPError("private", status, "private", {}, io.BytesIO(b"private"))

                transport = Mock()
                transport.open.side_effect = fail
                client = NotionClient(
                    settings, deadline, opener=transport, sleep=sleep,
                    environ={"NOTION_TOKEN": "offline-mock-token"},
                )
                with self.assertRaises(SyncError):
                    sync_page(self.root, project, settings, deadline, client.read, dry_run=False)
                self.assertEqual(transport.open.call_count, 1 if status < 429 else 3)
                self.assertEqual(self.destination.read_bytes(), previous)
                self.assertEqual(state.read_bytes(), b"previous-state")

    def test_hardlink_at_destination_is_rejected(self):
        self.assertEqual(self.run_cli()[0], 0)
        unrelated = self.root / "unrelated.md"
        os.link(self.destination, unrelated)
        previous = unrelated.read_bytes()
        self.alter(self.fixture, lambda data: data["markdown"].update(markdown="new text"))
        self.assertIn("unsafe_output_path", self.run_cli()[1])
        self.assertEqual(unrelated.read_bytes(), previous)
        self.assertEqual(self.destination.read_bytes(), previous)

    def test_normal_module_entrypoint_in_isolated_repo(self):
        shutil.copytree(ROOT / "src", self.root / "src", ignore=shutil.ignore_patterns("__pycache__"))
        arguments = [
            sys.executable, "-B", "-m", "src.main", "--project", "sample",
            "--fixture", str(self.fixture), "--projects", str(self.projects),
            "--settings", str(self.settings),
        ]
        for flags, expected in ((["--dry-run"], "would_write"), ([], "written"), ([], "unchanged")):
            result = subprocess.run(
                arguments + flags, cwd=self.root, capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("status=" + expected, result.stdout)
            if flags:
                self.assertFalse((self.root / "vaults").exists())
                self.assertFalse(list(self.root.rglob("__pycache__")))
        self.assertTrue(self.destination.is_file())
        self.assertFalse((self.root / "state").exists())

    def test_secret_urls_and_body_do_not_appear_in_logs_or_output(self):
        content = "private-body [attachment](https://example.invalid/file?signature=private-secret)"
        self.alter(self.fixture, lambda data: data["markdown"].update(markdown=content))
        code, log = self.run_cli()
        self.assertEqual(code, 1)
        for private in ("private-secret", "private-body", "example.invalid"):
            self.assertNotIn(private, log)
        self.assertFalse(self.destination.exists())
