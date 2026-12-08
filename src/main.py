import argparse
import os
import sys
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path
from typing import NoReturn

from . import __version__
from .batch_publish import publish
from .config import load_project, load_projects, load_settings
from .errors import SyncError
from .fixture_source import FixtureSource
from .incremental_sync import run
from .linux_file_operations import LinuxFiles, legacy_workspace_lock
from .sync_engine import read_fixture, sync_page
from .tree_sync import prepare
from .validator import Deadline, project_key, validate_anchor
from .state_manager import digest
from .windows_file_transaction import workspace_lock

_REPO_ROOT = Path(__file__).absolute().parents[1]


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, "status=error category=cli_arguments\n")


def main(argv: list[str] | None = None, *, repo_root: Path = _REPO_ROOT,
         linux_fixture: LinuxFiles | None = None) -> int:
    parser = ArgumentParser(description="Synchronize synthetic Notion pages offline.")
    parser.add_argument("--version", action="version", version=__version__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--project", help="enabled project key")
    selection.add_argument("--all-projects", action="store_true")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", type=Path, help="synthetic page snapshot JSON")
    mode.add_argument("--tree-fixture", type=Path, help="synthetic tree JSON")
    parser.add_argument("--projects", type=Path, default=repo_root / "config" / "projects.json")
    parser.add_argument("--settings", type=Path, default=repo_root / "config" / "sync_settings.json")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--incremental", action="store_true")
    args = parser.parse_args(argv)
    if args.fixture is not None and (args.all_projects or linux_fixture is not None or args.incremental):
        parser.error("single-page fixtures require one project")
    started = time.monotonic()
    try:
        settings = load_settings(args.settings)
        deadline = Deadline(settings.max_runtime_seconds, started=started)
        suffix = ""
        pages = 1
        if args.fixture is not None:
            lock = workspace_lock(repo_root) if os.name == "nt" and not args.dry_run else nullcontext()
            if sys.platform == "linux" and not args.dry_run:
                lock = legacy_workspace_lock(repo_root)
            with lock:
                if not args.dry_run and os.path.lexists(repo_root / "state"):
                    raise SyncError("incremental_required")
                project = load_project(args.projects, args.project)
                outcome = sync_page(
                    repo_root, project, settings, deadline, lambda _: read_fixture(args.fixture, settings),
                    dry_run=args.dry_run,
                )
        else:
            projects = load_projects(args.projects)
            selected = None if args.all_projects else project_key(args.project)
            if linux_fixture is not None and linux_fixture.root != repo_root:
                raise SyncError("linux_isolation_required")
            if linux_fixture is not None:
                lock = linux_fixture.locked(deadline)
            elif os.name == "nt" and (args.incremental or not args.dry_run):
                lock = workspace_lock(repo_root)
            else:
                lock = nullcontext()
            with lock:
                if linux_fixture is not None:
                    linux_fixture.preflight(deadline, state=args.incremental)
                if args.incremental:
                    if not args.dry_run and linux_fixture is None:
                        if os.name != "nt":
                            raise SyncError("linux_isolation_required")
                        temp = Path(tempfile.gettempdir()).resolve(strict=True)
                        validate_anchor(repo_root)
                        local_trial = (repo_root.name.startswith(".p3-fixture-")
                                       and repo_root.parent in (_REPO_ROOT, _REPO_ROOT.parent))
                        if (repo_root == temp or not (repo_root.is_relative_to(temp) or local_trial)
                                or not args.tree_fixture.resolve().is_relative_to(repo_root)):
                            raise SyncError("fixture_isolation_required")
                    fixture = FixtureSource(args.tree_fixture)
                    publisher = publish if linux_fixture is None else (
                        lambda _, changes, current, limit, **kwargs:
                            linux_fixture.publish(changes, current, limit, **kwargs))
                    summary = {}
                    outcome, pages, requests = run(repo_root, projects, selected, settings, deadline,
                                                   fixture, fixture.fingerprint,
                                                   dry_run=args.dry_run, publisher=publisher, summary=summary)
                    suffix = f" exploration_requests={requests} body_requests={pages}"
                    suffix += "".join(f" {key}={value}" for key, value in summary.items())
                else:
                    if not args.dry_run and os.path.lexists(repo_root / "state"):
                        raise SyncError("incremental_required")
                    changes, current, pages, duplicates = prepare(
                        repo_root, projects, selected, settings, deadline, FixtureSource(args.tree_fixture),
                    )
                    suffix = f" duplicates={duplicates}"
                    outcome = "unchanged"
                    if changes:
                        outcome = "would_write" if args.dry_run else "written"
                        if not args.dry_run:
                            if linux_fixture is None:
                                publish(repo_root, changes, current, deadline)
                            else:
                                linux_fixture.publish(changes, current, deadline)
    except SyncError as error:
        print(f"status=error category={error} elapsed_ms={int((time.monotonic() - started) * 1000)}", file=sys.stderr)
        return 1
    except OSError:
        print(f"status=error category=filesystem elapsed_ms={int((time.monotonic() - started) * 1000)}", file=sys.stderr)
        return 1
    print(f"status={outcome} pages={pages} elapsed_ms={int((time.monotonic() - started) * 1000)}{suffix}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
