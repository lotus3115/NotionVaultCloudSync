from __future__ import annotations

import unittest
from datetime import datetime, timezone
import importlib.util
import json
import hashlib
import os
import shutil
import stat
import tempfile
from uuid import uuid4
from pathlib import Path
from unittest.mock import patch

from src.git_sync import (
    GitSnapshot, IndexEntry, StatusEntry, parse_index_entries, parse_porcelain_v1_z, plan_git_arguments,
    inspect_local_git_snapshot, run_local_git_trial,
    validate_index_plan, validate_managed_path, validate_staged_plan, validate_untracked_candidates,
    validate_windows_incoming, verify_git_snapshot, _validate_repo_config, _bare_identity, _repo_git_dir,
)
from src.remote_preflight import RunContext, validate_manual_run, validate_remote_result
from src.markdown_processor import parse_markdown, parse_metadata
from src.page_discovery import Discovery, Tree
from src.config import Project
from src.errors import SyncError
from src.validator import Deadline
from uuid import UUID


def valid_context(**changes) -> RunContext:
    values = dict(
        event="workflow_dispatch", repository="owner/private-sync", repository_id="12345",
        visibility="private", default_branch="main", ref="refs/heads/main", actor="owner",
        approved_repository="owner/private-sync", approved_repository_id="12345",
        approved_actor="owner", sync_enabled=True,
        approval_expires_at="2030-01-01T00:00:00Z", billing_confirmed=True,
        payment_method_absent=True, included_minutes_sufficient=True,
    )
    values.update(changes)
    return RunContext(**values)


class RemotePreflightTest(unittest.TestCase):
    def test_manual_run_accepts_only_complete_private_approved_context(self):
        validate_manual_run(valid_context(), now=datetime(2029, 1, 1, tzinfo=timezone.utc))

    def test_manual_run_rejects_unapproved_dimensions(self):
        cases = (
            {"event": "push"}, {"visibility": "public"}, {"visibility": "internal"},
            {"actor": "other"}, {"repository_id": "other"}, {"ref": "refs/heads/feature"},
            {"sync_enabled": False}, {"payment_method_absent": False},
            {"billing_confirmed": False}, {"included_minutes_sufficient": False},
            {"approval_expires_at": "2020-01-01T00:00:00Z"},
        )
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ValueError):
                validate_manual_run(valid_context(**case), now=datetime(2029, 1, 1, tzinfo=timezone.utc))

    def test_approval_and_cost_flags_require_exact_true_booleans(self):
        for name in ("sync_enabled", "billing_confirmed", "payment_method_absent",
                     "included_minutes_sufficient"):
            for invalid in ("false", "true", 0, 1, None, [], {}):
                with self.subTest(name=name, invalid=invalid), self.assertRaisesRegex(
                        ValueError, "approval_flag_invalid"):
                    validate_manual_run(valid_context(**{name: invalid}))

    def test_billing_claims_are_not_inferred_from_flags(self):
        with self.assertRaisesRegex(ValueError, "billing_unconfirmed"):
            validate_manual_run(valid_context(included_minutes_sufficient=False))

    def test_remote_success_requires_confirmed_push_and_head(self):
        self.assertEqual(validate_remote_result("push_confirmed_and_head_matched"), "remote_sync_success")
        self.assertEqual(validate_remote_result("push_response_lost"), "remote_status_unknown")
        self.assertEqual(validate_remote_result("head_mismatch"), "remote_sync_failed")
        with self.assertRaises(ValueError):
            validate_remote_result("commit_created")

    def test_source_api_version_remains_pinned_without_network_access(self):
        from src.config import NOTION_VERSION, load_settings

        self.assertEqual(NOTION_VERSION, "2026-03-11")
        settings = load_settings(Path(__file__).parents[1] / "config" / "sync_settings.json")
        self.assertEqual(settings.notion_version, "2026-03-11")

    def test_workflow_artifact_is_comment_only_and_not_deployable(self):
        artifact = Path(__file__).parents[1] / "docs" / "05_P4_sync.yml.example"
        lines = artifact.read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines)
        self.assertTrue(all(not line.strip() or line.lstrip().startswith("#") for line in lines))
        text = "\n".join(lines)
        self.assertIn("workflow_dispatch", text)
        self.assertIn("no schedule", text)

    def test_linux_launcher_copies_only_the_new_explicit_docs_input(self):
        path = Path(__file__).with_name("run_linux_isolated.py")
        spec = importlib.util.spec_from_file_location("p4_linux_launcher", path)
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.assertIn("docs", module.TRIAL_DIRECTORIES)
        self.assertIn("docs/05_P4_sync.yml.example", module.TRIAL_FILES)
        self.assertNotIn("docs", module.TRIAL_FILES)

    def test_api_2026_03_11_page_trash_flags_and_markdown_completeness_fail_closed(self):
        page_id = UUID("00000000-0000-4000-8000-000000000001")
        page = {
            "object": "page", "id": str(page_id), "archived": False, "in_trash": False,
            "last_edited_time": "2026-01-01T00:00:00Z", "parent": {"type": "workspace", "workspace": True},
            "properties": {"Name": {"type": "title", "title": [{"plain_text": "fixture"}]}},
        }
        self.assertEqual(parse_metadata(page, page_id).title, "fixture")
        for field in ("archived", "in_trash"):
            deleted = dict(page, **{field: True})
            with self.subTest(field=field), self.assertRaisesRegex(SyncError, "api_page_unavailable"):
                parse_metadata(deleted, page_id)
        good_markdown = {"object": "page_markdown", "id": str(page_id), "markdown": "", "truncated": False,
                         "unknown_block_ids": [], "warnings": []}
        self.assertEqual(parse_markdown(good_markdown, page_id), "")
        for bad in (dict(good_markdown, truncated=True), dict(good_markdown, unknown_block_ids=[str(page_id)]),
                    dict(good_markdown, warnings=["unsupported"])):
            with self.subTest(bad=bad), self.assertRaisesRegex(SyncError, "api_incomplete"):
                parse_markdown(bad, page_id)

    def test_unrecognized_meeting_notes_block_is_not_silently_accepted(self):
        page_id = UUID("00000000-0000-4000-8000-000000000001")
        block_id = UUID("00000000-0000-4000-8000-000000000002")
        project = Project("sample", (page_id,), True, "synthetic")
        discovery = Discovery(object(), Deadline(10))
        block = {"object": "block", "id": str(block_id), "type": "meeting_notes", "has_children": False,
                 "parent": {"type": "page_id", "page_id": str(page_id)}, "meeting_notes": {}}
        with self.assertRaisesRegex(SyncError, "discovery_incomplete"):
            discovery.block(project, Tree(), block, ("page", page_id), 1)


class GitPlanTest(unittest.TestCase):
    PAGE = "vaults/sample/_NotionSync/pages/00000000000040008000000000000001.md"
    STATE = "state/sync_state.json"
    PROJECT_CONFIG = Path(__file__).parent / "fixtures" / "projects.json"

    def test_allowlist_accepts_only_canonical_generated_and_fixed_state_paths(self):
        self.assertTrue(validate_managed_path(self.PAGE, self.PROJECT_CONFIG))
        self.assertTrue(validate_managed_path("vaults/sample/_NotionSync/_Index.md", self.PROJECT_CONFIG))
        self.assertTrue(validate_managed_path(self.STATE, self.PROJECT_CONFIG))
        for path in ("../secret", "/absolute", "vaults/sample/_LocalNotes/a.md",
                     "state/extra.json", self.PAGE.replace("pages/", "pages/").replace(".md", ".MD"),
                     "vaults/sample/_NotionSync/pages/UPPER.md", "vaults\\sample\\file.md"):
            with self.subTest(path=path):
                self.assertFalse(validate_managed_path(path, self.PROJECT_CONFIG))
        self.assertFalse(validate_managed_path(
            "vaults/other/_NotionSync/pages/00000000000040008000000000000001.md", self.PROJECT_CONFIG))
        p2 = Path(__file__).parent / "fixtures" / "p2_projects.json"
        self.assertFalse(validate_managed_path(
            "vaults/disabled/_NotionSync/_Index.md", p2))
        self.assertFalse(validate_managed_path("vaults/Sample/_NotionSync/_Index.md", self.PROJECT_CONFIG))

    def test_invalid_or_reserved_project_config_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "projects.json"
            value = json.loads(self.PROJECT_CONFIG.read_text(encoding="utf-8"))
            value["projects"][0]["key"] = "con"
            path.write_text(json.dumps(value), encoding="utf-8")
            self.assertFalse(validate_managed_path("vaults/con/_NotionSync/_Index.md", path))

    def test_parses_nul_porcelain_and_rejects_untracked_rename_and_bad_encoding(self):
        raw = (b"A  " + self.PAGE.encode() + b"\0M  " + self.STATE.encode() + b"\0")
        entries = parse_porcelain_v1_z(raw, self.PROJECT_CONFIG)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].path, self.PAGE)
        for raw_bad in (b"R  " + self.PAGE.encode() + b"\0other\0",
                        b"A  \xff\0", b"A  " + self.PAGE.encode(), b"   invalid\0",
                        b"\0",
                        b"A  " + self.PAGE.encode() + b"\0A  " + self.PAGE.encode() + b"\0"):
            with self.subTest(raw=raw_bad), self.assertRaises(ValueError):
                parse_porcelain_v1_z(raw_bad, self.PROJECT_CONFIG)
        untracked = parse_porcelain_v1_z(b"?? " + self.PAGE.encode() + b"\0", self.PROJECT_CONFIG)
        self.assertEqual(validate_untracked_candidates(untracked, {self.PAGE}, self.PROJECT_CONFIG), (self.PAGE,))
        with self.assertRaises(ValueError):
            validate_untracked_candidates(untracked, {"README.md"}, self.PROJECT_CONFIG)

    def test_staged_plan_requires_exact_add_modify_only_paths(self):
        paths = {self.PAGE, self.STATE}
        good = (StatusEntry("A", " ", self.PAGE), StatusEntry("M", " ", self.STATE))
        self.assertEqual(validate_staged_plan(good, paths, self.PROJECT_CONFIG), tuple(sorted(paths)))
        bad = (
            (StatusEntry("D", " ", self.PAGE), StatusEntry("M", " ", self.STATE)),
            (StatusEntry("A", "M", self.PAGE), StatusEntry("M", " ", self.STATE)),
            (StatusEntry("A", " ", self.PAGE),),
            (StatusEntry("A", " ", self.PAGE), StatusEntry("M", " ", self.STATE),
             StatusEntry("M", " ", "README.md")),
        )
        for rows in bad:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                validate_staged_plan(rows, paths, self.PROJECT_CONFIG)

    def test_index_requires_regular_stage_zero_blobs_and_exact_plan(self):
        content = b"synthetic"
        oid = hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()
        valid = b"100644 " + oid.encode() + b" 0\t" + self.PAGE.encode() + b"\0"
        parsed = parse_index_entries(valid, self.PROJECT_CONFIG)
        self.assertEqual(parsed, (IndexEntry("100644", oid, 0, self.PAGE),))
        self.assertEqual(validate_index_plan(parsed, {self.PAGE: content}, self.PROJECT_CONFIG),
                         (self.PAGE,))
        with self.assertRaisesRegex(ValueError, "git_blob_mismatch"):
            validate_index_plan(parsed, {self.PAGE: b"different"}, self.PROJECT_CONFIG)
        for mode, stage in (("120000", 0), ("160000", 0), ("100755", 0), ("100644", 1)):
            raw = f"{mode} {oid} {stage}\t{self.PAGE}\0".encode()
            with self.subTest(mode=mode, stage=stage), self.assertRaises(ValueError):
                parse_index_entries(raw, self.PROJECT_CONFIG)
        with self.assertRaises(ValueError):
            parse_index_entries(b"", self.PROJECT_CONFIG)

    def test_command_plan_uses_literal_paths_and_normal_push_only(self):
        with patch("subprocess.run", side_effect=AssertionError("must remain inert")) as run:
            plan = plan_git_arguments((self.PAGE,), "main", "a" * 40, self.PROJECT_CONFIG)
            run.assert_not_called()
        self.assertEqual(plan[0][:3], ("git", "add", "--"))
        self.assertEqual(plan[1], ("git", "diff", "--cached", "--name-status", "-z", "--"))
        self.assertEqual(plan[2], ("git", "write-tree"))
        self.assertEqual(plan[3][:2], ("git", "commit"))
        self.assertEqual(plan[4], ("git", "push", "--porcelain", "origin", "HEAD:refs/heads/main"))
        with self.assertRaises(ValueError):
            plan_git_arguments(("README.md",), "main", "a" * 40, self.PROJECT_CONFIG)
        with self.assertRaises(ValueError):
            plan_git_arguments((self.PAGE,), "main", "short", self.PROJECT_CONFIG)

    def test_windows_incoming_rejects_case_collisions_protected_and_unsafe_paths(self):
        validate_windows_incoming((self.PAGE,), set(), self.PROJECT_CONFIG)
        for paths, protected in (
            ((self.PAGE, self.PAGE.upper()), set()),
            ((self.PAGE,), {self.PAGE.upper()}),
            (("vaults/sample/_NotionSync/pages/00000000000040008000000000000001.md ",), set()),
            (("state/extra.json",), set()),
        ):
            with self.subTest(paths=paths, protected=protected), self.assertRaises(ValueError):
                validate_windows_incoming(paths, protected, self.PROJECT_CONFIG)

    def test_expected_head_branch_and_remote_are_checked_as_one_identity(self):
        expected = GitSnapshot("main", "a" * 40, "D:/trial/origin.git")
        verify_git_snapshot(expected, expected)
        for observed in (
            GitSnapshot("main", "b" * 40, expected.remote_identity),
            GitSnapshot("other", expected.head, expected.remote_identity),
            GitSnapshot(expected.branch, expected.head, "D:/other.git"),
        ):
            with self.subTest(observed=observed), self.assertRaisesRegex(ValueError, "git_snapshot_changed"):
                verify_git_snapshot(expected, observed)


_GIT_EXE = Path(os.environ.get("P4B_GIT_EXECUTABLE", r"C:\Program Files\Git\cmd\git.exe"))
_RUN_LOCAL_GIT = os.environ.get("P4B_RUN_LOCAL_GIT") == "1"


_PROJECT_ROOT = Path(__file__).resolve().parents[1]


class LocalGitBoundaryTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=".p4b-fixture-", dir=_PROJECT_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def make_repo_pair(self):
        bare = self.root / "origin.git"
        bare.mkdir()
        (bare / "objects" / "info").mkdir(parents=True)
        (bare / "refs" / "heads").mkdir(parents=True)
        (bare / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
        (bare / "config").write_text(
            '[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = true\n', encoding="ascii")
        work = self.root / "writer"
        dotgit = work / ".git"
        (dotgit / "objects" / "info").mkdir(parents=True)
        (dotgit / "refs" / "heads").mkdir(parents=True)
        (dotgit / "HEAD").write_text("ref: refs/heads/main\n", encoding="ascii")
        (dotgit / "config").write_text(
            '[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n'
            '[remote "origin"]\n\turl = ' + str(bare) + '\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n',
            encoding="utf-8")
        return bare, work

    def test_pushurl_mismatch_and_multiple_urls_rejected(self):
        bare, work = self.make_repo_pair()
        config = work / ".git" / "config"
        original = config.read_text(encoding="utf-8")
        config.write_text(original + '\tpushurl = ' + str(self.root / "alternate.git") + '\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "git_remote_identity"):
            _validate_repo_config(work, self.root, expected_remote=bare, push=True)
        config.write_text(original + '[remote "origin"]\n\tpushurl = ' + str(bare) + '\n'
                          '\tpushurl = ' + str(self.root / "alternate.git") + '\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "git_config_duplicate"):
            _validate_repo_config(work, self.root, expected_remote=bare, push=True)
        config.write_text(original + '\turl = ' + str(self.root / "alternate.git") + '\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "git_config_duplicate"):
            _validate_repo_config(work, self.root, expected_remote=bare, push=False)

    def test_include_rewrite_helper_and_filter_config_rejected(self):
        bare, work = self.make_repo_pair()
        config = work / ".git" / "config"
        original = config.read_text(encoding="utf-8")
        unsafe = ('[include]\n\tpath = /tmp/untrusted.conf\n',
                  '[url "https://example.invalid/"]\n\tinsteadOf = file://\n',
                  '[credential]\n\thelper = !command\n',
                  '[core]\n\tsshCommand = /tmp/command\n')
        for addition in unsafe:
            with self.subTest(addition=addition):
                config.write_text(original + addition, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "git_config_denied"):
                    _validate_repo_config(work, self.root, expected_remote=bare, push=True)

    def test_external_gitdir_and_alternates_are_refused(self):
        bare, work = self.make_repo_pair()
        dotgit = work / ".git"
        (dotgit / "commondir").write_text(str(self.root / "outside") + "\n", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "git_external_storage_denied"):
            _validate_repo_config(work, self.root, expected_remote=bare, push=True)
        (dotgit / "commondir").unlink()
        (dotgit / "objects" / "info" / "alternates").write_text(str(self.root / "outside") + "\n",
                                                                    encoding="ascii")
        with self.assertRaisesRegex(ValueError, "git_external_storage_denied"):
            _validate_repo_config(work, self.root, expected_remote=bare, push=True)

    def test_gitfile_worktree_is_rejected(self):
        worktree = self.root / "linked-worktree"
        worktree.mkdir()
        (worktree / ".git").write_text("gitdir: " + str(self.root / "outside-git") + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "git_worktree_denied"):
            _validate_repo_config(worktree, self.root)

    def test_bare_repository_config_include_is_rejected(self):
        bare, _ = self.make_repo_pair()
        config = bare / "config"
        config.write_text(config.read_text(encoding="ascii") + "\n[include]\n path = /outside/config\n",
                          encoding="ascii")
        with self.assertRaisesRegex(ValueError, "git_config_denied"):
            _bare_identity(bare, self.root)

    def test_linux_directory_link_count_is_not_treated_as_hardlink(self):
        bare, _ = self.make_repo_pair()
        git_dir, is_bare = _repo_git_dir(bare, self.root, bare_only=True)
        self.assertEqual(git_dir, bare)
        self.assertTrue(is_bare)

    def test_unapproved_global_config_is_rejected_before_subprocess(self):
        from src import git_sync
        _, work = self.make_repo_pair()
        fake_git = self.root / "git.exe"
        fake_git.write_bytes(b"not executed")
        (self.root / ".no-global-gitconfig").write_text(
            "[include]\n path = /outside/config\n", encoding="ascii")
        info = self.root.lstat()
        with patch.object(git_sync.subprocess, "run") as process:
            with self.assertRaisesRegex(ValueError, "git_guard_file_invalid"):
                run_local_git_trial(fake_git, self.root, work,
                                    ("status", "--porcelain=v1", "-z", "--untracked-files=all",
                                     "--ignored=matching"),
                                    Path(__file__).parent / "fixtures" / "projects.json",
                                    (info.st_dev, info.st_ino))
            process.assert_not_called()

    def test_nonempty_hooks_directory_is_rejected_before_subprocess(self):
        from src import git_sync
        _, work = self.make_repo_pair()
        fake_git = self.root / "git.exe"
        fake_git.write_bytes(b"not executed")
        hooks = self.root / ".disabled-hooks"
        hooks.mkdir()
        (hooks / "unexpected").write_text("synthetic", encoding="ascii")
        info = self.root.lstat()
        with patch.object(git_sync.subprocess, "run") as process:
            with self.assertRaisesRegex(ValueError, "git_hooks_path_invalid"):
                run_local_git_trial(fake_git, self.root, work,
                                    ("status", "--porcelain=v1", "-z", "--untracked-files=all",
                                     "--ignored=matching"),
                                    Path(__file__).parent / "fixtures" / "projects.json",
                                    (info.st_dev, info.st_ino))
            process.assert_not_called()

    def test_external_url_is_rejected_without_subprocess(self):
        from src import git_sync
        _, work = self.make_repo_pair()
        fake_git = self.root / "git.exe"
        fake_git.write_bytes(b"test sentinel; never executed")
        info = self.root.lstat()
        with patch.object(git_sync.subprocess, "run") as process:
            with self.assertRaisesRegex(ValueError, "git_external_protocol_denied"):
                run_local_git_trial(fake_git, self.root, work,
                                    ("remote", "add", "origin", "https://example.invalid/repo.git"),
                                    Path(__file__).parent / "fixtures" / "projects.json",
                                    (info.st_dev, info.st_ino))
            process.assert_not_called()

    def test_non_repository_cwd_is_rejected_before_subprocess(self):
        from src import git_sync
        info = self.root.lstat()
        fake_git = self.root / "git.exe"
        fake_git.write_bytes(b"test sentinel; never executed")
        with patch.object(git_sync.subprocess, "run") as process:
            with self.assertRaisesRegex(ValueError, "git_repo_required"):
                run_local_git_trial(fake_git, self.root, self.root,
                                    ("status", "--porcelain=v1", "-z", "--untracked-files=all",
                                     "--ignored=matching"),
                                    Path(__file__).parent / "fixtures" / "projects.json",
                                    (info.st_dev, info.st_ino))
            process.assert_not_called()


@unittest.skipUnless(_RUN_LOCAL_GIT and _GIT_EXE.is_file(), "Explicit P4-B local Git integration run only")
class LocalGitP4BTest(unittest.TestCase):
    PAGE = "vaults/sample/_NotionSync/pages/00000000000000000000000000000001.md"
    INDEX = "vaults/sample/_NotionSync/_Index.md"
    STATE_PATHS = {
        "state/page_index.json", "state/sync_state.json", "state/pending_batch.json",
    }

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix=".p4b-fixture-", dir=_PROJECT_ROOT)).resolve(strict=True)
        info = self.root.lstat()
        self.identity = (info.st_dev, info.st_ino)
        self.marker_value = str(uuid4())
        with (self.root / ".p4b-owner").open("x", encoding="ascii") as marker:
            marker.write(self.marker_value)
        self.git_config = Path(__file__).parent / "fixtures" / "p2_projects.json"
        self.fixture_path = self.root / "synthetic-fixture.json"
        shutil.copyfile(Path(__file__).parent / "fixtures" / "p2_tree.json", self.fixture_path)
        self.commands = []

    def tearDown(self):
        if not self.root.exists():
            return
        info = self.root.lstat()
        marker = self.root / ".p4b-owner"
        if ((info.st_dev, info.st_ino) != self.identity or self.root.parent != _PROJECT_ROOT
                or not self.root.name.startswith(".p4b-fixture-")
                or not marker.is_file() or marker.read_text(encoding="ascii") != self.marker_value):
            self.fail(f"operation={getattr(self, 'operation_result', 'unknown')}; cleanup=unproven; retained={self.root}")
        for path in (self.root, *self.root.rglob("*")):
            entry = path.lstat()
            if (stat.S_ISLNK(entry.st_mode)
                    or getattr(entry, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
                    or not (stat.S_ISDIR(entry.st_mode) or stat.S_ISREG(entry.st_mode))):
                self.fail(f"operation={getattr(self, 'operation_result', 'unknown')}; cleanup=unsafe; retained={path}")
        try:
            shutil.rmtree(self.root)
        except OSError as error:
            self.fail(f"operation={getattr(self, 'operation_result', 'unknown')}; cleanup=failed; retained={self.root}; {type(error).__name__}")

    def git(self, cwd: Path, *args: str, expected_paths=None, remote=None) -> bytes:
        self.commands.append(args[0])
        return run_local_git_trial(_GIT_EXE, self.root, cwd, tuple(args), self.git_config,
                                   self.identity, expected_paths=expected_paths, expected_remote=remote,
                                   expected_remote_identity=getattr(self, "remote_identity", None)
                                   if remote is not None else None)

    def generate_p3_outputs(self) -> dict[str, bytes]:
        from src.config import Settings, load_projects
        from src.fixture_source import FixtureSource
        from src.incremental_sync import run as sync_run
        from src.validator import Deadline

        projects_path = Path(__file__).parent / "fixtures" / "p2_projects.json"
        fixture_path = self.fixture_path
        projects = load_projects(projects_path)
        source = FixtureSource(fixture_path)
        if os.name == "nt":
            runner = lambda deadline: sync_run(
                self.root, projects, None, Settings(), deadline, source, source.fingerprint,
                dry_run=False, now=lambda: datetime(2026, 12, 7, tzinfo=timezone.utc))
            for _ in range(8):
                result = runner(Deadline(120))
                if result[0] in {"written", "unchanged"}:
                    break
            else:
                self.fail("P3 synthetic fixture did not converge")
        else:
            from test_linux_file_operations import SESSION
            if SESSION is None:
                self.fail("P4-B Linux Git run requires the authenticated fixture supervisor")
            linux = SESSION.fixture_child(self.root)
            try:
                for _ in range(8):
                    deadline = Deadline(120)
                    with linux.locked(deadline):
                        linux.preflight(deadline, state=True)
                        result = sync_run(
                            self.root, projects, None, Settings(), deadline, source, source.fingerprint,
                            dry_run=False,
                            now=lambda: datetime(2026, 12, 7, tzinfo=timezone.utc),
                            publisher=lambda _, *args, **kwargs: linux.publish(*args, **kwargs))
                    if result[0] in {"written", "unchanged"}:
                        break
                else:
                    self.fail("P3 synthetic fixture did not converge")
            finally:
                linux.close()
        outputs = {}
        for base in (self.root / "vaults", self.root / "state"):
            for path in base.rglob("*"):
                if path.is_file():
                    outputs[path.relative_to(self.root).as_posix()] = path.read_bytes()
        if not all(name in outputs for name in self.STATE_PATHS) or not outputs:
            self.fail("P3 fixed state and generated outputs were not produced")
        intent = json.loads(outputs["state/pending_batch.json"])
        if intent.get("status") != "idle":
            self.fail("P3 intent was not locally finalized")
        return outputs

    def update_synthetic_fixture(self) -> None:
        document = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        page_id = "00000000-0000-0000-0000-000000000001"
        page = document["pages"][page_id]
        for stage in ("discovery", "before", "after"):
            page[stage]["last_edited_time"] = "2026-12-08T00:00:00Z"
            title = page[stage]["properties"]["Name"]["title"]
            title[0]["plain_text"] = "P4 synthetic updated page"
        page["markdown"]["markdown"] = "Updated synthetic body with [child](https://www.notion.so/00000000000000000000000000000002)"
        self.fixture_path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def test_local_bare_push_clone_fetch_ff_and_guards(self):
        self.operation_result = "incomplete"
        remote = self.root / "origin.git"
        writer = self.root / "writer"
        reader = self.root / "reader"
        self.git(self.root, "init", "--bare", "--initial-branch=main", str(remote))
        remote_info = remote.lstat()
        self.remote_identity = (remote_info.st_dev, remote_info.st_ino)
        self.git(self.root, "init", "--initial-branch=main", str(writer))
        self.git(writer, "config", "--local", "user.name", "Synthetic Owner")
        self.git(writer, "config", "--local", "user.email", "synthetic@example.invalid")
        self.git(writer, "config", "--local", "core.autocrlf", "false")
        self.git(writer, "remote", "add", "origin", str(remote))

        # Unapproved bare-repo/global configuration must be rejected before Git starts.
        from src import git_sync
        bare_config = remote / "config"
        safe_bare_config = bare_config.read_bytes()
        bare_config.write_bytes(safe_bare_config + b'\n[include]\n path = /outside/config\n')
        with patch.object(git_sync.subprocess, "run") as process:
            with self.assertRaisesRegex(ValueError, "git_config_denied|git_bare_config_denied"):
                self.git(writer, "push", "--porcelain", "origin", "HEAD:refs/heads/main", remote=remote)
            process.assert_not_called()
        bare_config.write_bytes(safe_bare_config)
        global_config = self.root / ".no-global-gitconfig"
        safe_global_config = global_config.read_bytes()
        global_config.write_bytes(b'[include]\n path = /outside/config\n')
        with patch.object(git_sync.subprocess, "run") as process:
            with self.assertRaisesRegex(ValueError, "git_guard_file_invalid"):
                self.git(writer, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                         "--ignored=matching")
            process.assert_not_called()
        global_config.write_bytes(safe_global_config)
        hooks_path = self.root / ".disabled-hooks"
        hook_sentinel = hooks_path / "unexpected"
        hook_sentinel.write_text("synthetic", encoding="ascii")
        with patch.object(git_sync.subprocess, "run") as process:
            with self.assertRaisesRegex(ValueError, "git_hooks_path_invalid"):
                self.git(writer, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                         "--ignored=matching")
            process.assert_not_called()
        hook_sentinel.unlink()

        outputs = self.generate_p3_outputs()
        for name, content in outputs.items():
            path = writer / Path(*name.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        expected = set(outputs)
        untracked = parse_porcelain_v1_z(
            self.git(writer, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"),
            self.git_config)
        self.assertEqual(validate_untracked_candidates(untracked, expected, self.git_config), tuple(sorted(expected)))
        self.git(writer, "add", "--", *sorted(expected), expected_paths=expected)
        staged = parse_porcelain_v1_z(
            self.git(writer, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"),
            self.git_config)
        self.assertEqual(validate_staged_plan(staged, expected, self.git_config), tuple(sorted(expected)))
        indexed = parse_index_entries(self.git(writer, "ls-files", "--stage", "-z", "--", *sorted(expected),
                                               expected_paths=expected), self.git_config)
        self.assertEqual(validate_index_plan(indexed, outputs, self.git_config), tuple(sorted(expected)))
        for name, content in outputs.items():
            self.assertEqual(self.git(writer, "show", ":" + name), content)
        tree = self.git(writer, "write-tree").decode("ascii").strip()
        self.assertRegex(tree, r"^[0-9a-f]{40,64}$")
        self.git(writer, "commit", "-m", "NotionVaultCloudSync synthetic trial")
        committed_tree = self.git(writer, "rev-parse", "HEAD^{tree}").decode("ascii").strip()
        self.assertEqual(committed_tree, tree)
        before_push = inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, writer,
                                                 self.git_config, remote, self.remote_identity)
        self.assertEqual(before_push.branch, "main")
        alternate = self.root / "alternate.git"
        self.git(self.root, "init", "--bare", "--initial-branch=main", str(alternate))
        writer_config = writer / ".git" / "config"
        original_config = writer_config.read_text(encoding="utf-8")
        writer_config.write_text(original_config + '[remote "origin"]\n\tpushurl = '
                                  + str(alternate) + '\n', encoding="utf-8")
        from src import git_sync
        with patch.object(git_sync.subprocess, "run") as process:
            with self.assertRaisesRegex(ValueError, "git_remote_identity"):
                self.git(writer, "push", "--porcelain", "origin", "HEAD:refs/heads/main", remote=remote)
            process.assert_not_called()
        writer_config.write_text(original_config, encoding="utf-8")
        self.git(writer, "push", "--porcelain", "origin", "HEAD:refs/heads/main", remote=remote)
        remote_head = self.git(remote, "rev-parse", "refs/heads/main").decode("ascii").strip()
        self.assertEqual(remote_head, before_push.head)
        after_push = inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, writer,
                                                self.git_config, remote, self.remote_identity)
        verify_git_snapshot(before_push, after_push)
        names = set(self.git(writer, "ls-tree", "-r", "--name-only", "HEAD").decode().splitlines())
        self.assertEqual(names, expected)
        for name, content in outputs.items():
            self.assertEqual(self.git(writer, "show", "HEAD:" + name), content)

        # An identical input has no staged path; the test records that no new commit or push ran.
        stable_head = after_push.head
        stable_command_count = len(self.commands)
        current = parse_porcelain_v1_z(
            self.git(writer, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"),
            self.git_config)
        self.assertEqual(current, ())
        self.assertEqual(self.commands[stable_command_count:], ["status"])
        self.assertEqual(inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, writer,
                                                    self.git_config, remote, self.remote_identity).head, stable_head)

        ignored_rel = "vaults/sample/_NotionSync/pages/00000000000040008000000000000002.md"
        exclude = writer / ".git" / "info" / "exclude"
        exclude.write_text("/" + ignored_rel + "\n", encoding="ascii")
        ignored_path = writer / Path(*ignored_rel.split("/"))
        ignored_path.parent.mkdir(parents=True, exist_ok=True)
        ignored_path.write_bytes(b"synthetic ignored collision\n")
        ignored_status = self.git(writer, "status", "--porcelain=v1", "-z", "--untracked-files=all",
                                  "--ignored=matching")
        with self.assertRaisesRegex(ValueError, "git_status_denied"):
            parse_porcelain_v1_z(ignored_status, self.git_config)
        ignored_path.unlink()
        exclude.write_text("", encoding="ascii")

        self.git(self.root, "clone", "--no-hardlinks", "--", str(remote), str(reader), remote=remote)
        self.git(reader, "config", "--local", "user.name", "Synthetic Owner")
        self.git(reader, "config", "--local", "user.email", "synthetic@example.invalid")
        self.git(reader, "config", "--local", "core.autocrlf", "false")
        clone_snapshot = inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, reader,
                                                    self.git_config, remote, self.remote_identity)
        self.assertEqual(clone_snapshot.head, stable_head)

        self.update_synthetic_fixture()
        updated_outputs = self.generate_p3_outputs()
        changed = {name for name, content in updated_outputs.items()
                   if outputs.get(name) != content}
        self.assertIn(self.PAGE, changed)
        self.assertIn("state/sync_state.json", changed,
                      "P3 body update must commit its matching success state")
        for name in changed:
            (writer / Path(*name.split("/"))).write_bytes(updated_outputs[name])
        self.git(writer, "add", "--", *sorted(changed), expected_paths=changed)
        update_status = parse_porcelain_v1_z(
            self.git(writer, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"),
            self.git_config)
        self.assertEqual(validate_staged_plan(update_status, changed, self.git_config), tuple(sorted(changed)))
        updated_index = parse_index_entries(
            self.git(writer, "ls-files", "--stage", "-z", "--", *sorted(changed), expected_paths=changed),
            self.git_config)
        self.assertEqual(validate_index_plan(updated_index,
                                             {name: updated_outputs[name] for name in changed},
                                             self.git_config), tuple(sorted(changed)))
        update_tree = self.git(writer, "write-tree").decode("ascii").strip()
        before_update_push = inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, writer,
                                                         self.git_config, remote, self.remote_identity)
        self.git(writer, "commit", "-m", "NotionVaultCloudSync synthetic trial")
        self.assertEqual(self.git(writer, "rev-parse", "HEAD^{tree}").decode("ascii").strip(), update_tree)
        for name in changed:
            self.assertEqual(self.git(writer, "show", "HEAD:" + name), updated_outputs[name])
        writer_one = inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, writer,
                                                self.git_config, remote, self.remote_identity)
        self.assertEqual(writer_one.branch, before_update_push.branch)
        self.assertEqual(writer_one.remote_identity, before_update_push.remote_identity)
        self.assertNotEqual(writer_one.head, before_update_push.head)
        self.git(writer, "push", "--porcelain", "origin", "HEAD:refs/heads/main", remote=remote)
        remote_head = self.git(remote, "rev-parse", "refs/heads/main").decode("ascii").strip()
        self.assertEqual(remote_head, writer_one.head)
        verify_git_snapshot(writer_one, inspect_local_git_snapshot(
            _GIT_EXE, self.root, self.identity, writer, self.git_config, remote, self.remote_identity))
        updated_tree_names = set(self.git(writer, "ls-tree", "-r", "--name-only", "HEAD").decode().splitlines())
        self.assertEqual(updated_tree_names, set(updated_outputs))
        for name, content in updated_outputs.items():
            self.assertEqual(self.git(writer, "show", "HEAD:" + name), content)
        reader_before_fetch = inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, reader,
                                                         self.git_config, remote, self.remote_identity)
        self.git(reader, "fetch", "--no-recurse-submodules", "origin", "refs/heads/main", remote=remote)
        reader_after_fetch = inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, reader,
                                                        self.git_config, remote, self.remote_identity)
        verify_git_snapshot(reader_before_fetch, reader_after_fetch)
        fetched = self.git(remote, "rev-parse", "refs/heads/main").decode("ascii").strip()
        self.assertEqual(fetched, writer_one.head)
        self.git(reader, "merge", "--ff-only", fetched)
        reader_after_merge = inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, reader,
                                                        self.git_config, remote, self.remote_identity)
        self.assertEqual(reader_after_merge.head, fetched)
        self.assertEqual((reader / Path(*self.PAGE.split("/"))).read_bytes(), updated_outputs[self.PAGE])

        # A second identical P3 pass must not create a new Git change.
        output_paths = [self.root / Path(*name.split("/")) for name in updated_outputs]
        mtimes = {path: path.stat().st_mtime_ns for path in output_paths}
        repeated = self.generate_p3_outputs()
        self.assertEqual(repeated, updated_outputs)
        self.assertEqual({path: path.stat().st_mtime_ns for path in output_paths}, mtimes)
        no_op_start = len(self.commands)
        no_op_status = parse_porcelain_v1_z(
            self.git(writer, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching"),
            self.git_config)
        self.assertEqual(no_op_status, ())
        self.assertEqual(self.commands[no_op_start:], ["status"])

        local_edit = reader / Path(*self.PAGE.split("/"))
        local_edit.write_bytes(b"synthetic divergent local edit\n")
        self.git(reader, "add", "--", self.PAGE, expected_paths={self.PAGE})
        self.git(reader, "commit", "-m", "NotionVaultCloudSync synthetic trial")
        divergent_head = inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, reader,
                                                    self.git_config, remote, self.remote_identity).head
        page_path = writer / Path(*self.PAGE.split("/"))
        page_path.write_bytes(b"synthetic remote edit\n")
        self.git(writer, "add", "--", self.PAGE, expected_paths={self.PAGE})
        self.git(writer, "commit", "-m", "NotionVaultCloudSync synthetic trial")
        writer_two = inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, writer,
                                                self.git_config, remote, self.remote_identity)
        self.git(writer, "push", "--porcelain", "origin", "HEAD:refs/heads/main", remote=remote)
        self.git(reader, "fetch", "--no-recurse-submodules", "origin", "refs/heads/main", remote=remote)
        remote_two = self.git(remote, "rev-parse", "refs/heads/main").decode("ascii").strip()
        self.assertEqual(remote_two, writer_two.head)
        with self.assertRaisesRegex(ValueError, "git_operation_failed"):
            self.git(reader, "merge", "--ff-only", remote_two)
        self.assertEqual(inspect_local_git_snapshot(_GIT_EXE, self.root, self.identity, reader,
                                                    self.git_config, remote, self.remote_identity).head, divergent_head)
        # A remote URL is rejected before any Git process is launched.
        with patch.object(git_sync.subprocess, "run") as process:
            with self.assertRaisesRegex(ValueError, "git_external_protocol_denied"):
                self.git(writer, "remote", "add", "origin", "https://example.invalid/repo.git")
            process.assert_not_called()
        self.operation_result = "completed"


if __name__ == "__main__":
    unittest.main()
