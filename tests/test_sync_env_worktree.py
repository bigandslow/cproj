#!/usr/bin/env python3
"""Tests for sync-env worktree detection when .cproj/.agent.json is missing"""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from cproj import CprojCLI, CprojError, _linked_worktree_paths  # noqa: E402


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


class TestSyncEnvWorktreeDetection(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp()).resolve()
        self.repo_dir = self.temp_dir / "proj"
        self.repo_dir.mkdir()
        _git(self.repo_dir, "init")
        _git(self.repo_dir, "config", "user.email", "test@example.com")
        _git(self.repo_dir, "config", "user.name", "Test User")
        _git(self.repo_dir, "config", "commit.gpgsign", "false")
        (self.repo_dir / "README.md").write_text("# Test")
        _git(self.repo_dir, "add", "README.md")
        _git(self.repo_dir, "commit", "-m", "init")
        _git(self.repo_dir, "branch", "-M", "main")

        # A plain `git worktree add`: no .cproj/.agent.json, like a worktree made
        # by hand or by an older cproj.
        self.worktree_dir = self.temp_dir / "wt"
        _git(self.repo_dir, "worktree", "add", "-b", "feature/x", str(self.worktree_dir))

        (self.repo_dir / "app").mkdir()
        (self.repo_dir / "app" / ".env.local").write_text("KEEP=main\nNEW_KEY=from-main\n")
        (self.worktree_dir / "app").mkdir()
        (self.worktree_dir / "app" / ".env.local").write_text("KEEP=worktree\n")

        self.cli = CprojCLI()
        self.original_cwd = Path.cwd()

    def tearDown(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir)

    def _args(self, **overrides):
        args = dict(
            keys=None,
            force=True,
            interactive=False,
            pull=False,
            push=False,
            all_worktrees=False,
            dry_run=False,
            backup=False,
            file=None,
        )
        args.update(overrides)
        return SimpleNamespace(**args)

    def test_linked_worktree_paths_from_a_subdirectory(self):
        self.assertEqual(
            _linked_worktree_paths(self.worktree_dir / "app"),
            (self.worktree_dir, self.repo_dir),
        )

    def test_main_checkout_is_not_a_linked_worktree(self):
        self.assertIsNone(_linked_worktree_paths(self.repo_dir))

    def test_pull_without_agent_json_adds_the_requested_key(self):
        os.chdir(self.worktree_dir / "app")

        self.cli.cmd_sync_env(self._args(pull=True, keys="NEW_KEY"))

        env = (self.worktree_dir / "app" / ".env.local").read_text()
        self.assertIn("NEW_KEY=from-main", env)
        # Only the requested key moves; the worktree keeps its own values.
        self.assertIn("KEEP=worktree", env)

    def test_agent_json_still_names_the_main_repo_when_present(self):
        other_main = self.temp_dir / "other"
        (other_main / "app").mkdir(parents=True)
        (other_main / "app" / ".env.local").write_text("NEW_KEY=from-agent-json\n")
        (self.worktree_dir / ".cproj").mkdir()
        (self.worktree_dir / ".cproj" / ".agent.json").write_text(
            json.dumps({"project": {"repo_path": str(other_main)}})
        )
        os.chdir(self.worktree_dir / "app")

        self.cli.cmd_sync_env(self._args(pull=True, keys="NEW_KEY"))

        env = (self.worktree_dir / "app" / ".env.local").read_text()
        self.assertIn("NEW_KEY=from-agent-json", env)

    def test_outside_git_is_still_not_a_worktree(self):
        outside = self.temp_dir / "plain"
        outside.mkdir()
        os.chdir(outside)

        with self.assertRaisesRegex(CprojError, "Not in a cproj worktree"):
            self.cli.cmd_sync_env(self._args())

    def test_pull_from_main_checkout_is_still_refused(self):
        os.chdir(self.repo_dir)

        with self.assertRaisesRegex(CprojError, "--pull can only be used from a worktree"):
            self.cli.cmd_sync_env(self._args(pull=True, keys="NEW_KEY"))

    def _add_post_sync_hook(self):
        (self.repo_dir / ".cproj").mkdir()
        (self.repo_dir / ".cproj" / "project.yaml").write_text(
            "name: proj\n"
            "post_sync_actions:\n"
            "  - type: run_command\n"
            "    description: mark the worktree\n"
            "    command: touch post-sync-ran\n"
        )

    def test_pull_runs_the_projects_post_sync_hooks_in_the_worktree(self):
        self._add_post_sync_hook()
        os.chdir(self.worktree_dir / "app")

        self.cli.cmd_sync_env(self._args(pull=True, keys="NEW_KEY"))

        self.assertTrue((self.worktree_dir / "post-sync-ran").exists())

    def test_dry_run_skips_post_sync_hooks(self):
        self._add_post_sync_hook()
        os.chdir(self.worktree_dir / "app")

        self.cli.cmd_sync_env(self._args(pull=True, keys="NEW_KEY", dry_run=True))

        self.assertFalse((self.worktree_dir / "post-sync-ran").exists())


class TestWorktreeExclude(unittest.TestCase):
    """Bulk commands must leave worktrees under worktree_exclude alone. A cleanup
    tool's quarantine keeps them registered with their .agent.json, and env files
    and backups written there blocked that tool from deleting them."""

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.repo_dir = self.temp_dir / "proj"
        self.repo_dir.mkdir()
        _git(self.repo_dir, "init")
        _git(self.repo_dir, "config", "user.email", "test@example.com")
        _git(self.repo_dir, "config", "user.name", "Test User")
        _git(self.repo_dir, "config", "commit.gpgsign", "false")
        (self.repo_dir / "README.md").write_text("# Test")
        _git(self.repo_dir, "add", "README.md")
        _git(self.repo_dir, "commit", "-m", "init")
        _git(self.repo_dir, "branch", "-M", "main")
        (self.repo_dir / ".env.local").write_text("NEW_KEY=from-main\n")

        self.quarantine = self.temp_dir / "quarantine"
        self.live = self.temp_dir / "elsewhere" / "live"
        self.quarantined = self.quarantine / "old"
        for path, branch in ((self.live, "feat/live"), (self.quarantined, "feat/old")):
            path.parent.mkdir(parents=True)
            _git(self.repo_dir, "worktree", "add", "-b", branch, str(path))
            (path / ".cproj").mkdir()
            (path / ".cproj" / ".agent.json").write_text(
                json.dumps(
                    {
                        "project": {"repo_path": str(self.repo_dir)},
                        "workspace": {"created_at": "2020-01-01T00:00:00Z"},
                    }
                )
            )
            (path / ".env.local").write_text("KEEP=worktree\n")

        home = self.temp_dir / "home"
        home.mkdir()
        home_patch = patch.object(Path, "home", return_value=home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.repo_dir)
        self.cli = CprojCLI()

    def _exclude(self, value):
        self.cli.config._config = {
            "temp_root": str(self.temp_dir / "workspaces"),
            "worktree_exclude": value,
        }

    def _push_all(self):
        """Run the push and return what it printed"""
        args = SimpleNamespace(
            keys="NEW_KEY",
            force=True,
            interactive=False,
            pull=False,
            push=True,
            all_worktrees=True,
            dry_run=False,
            backup=True,
            file=None,
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cli.cmd_sync_env(args)
        return out.getvalue()

    def _got_key(self, path):
        return "NEW_KEY=from-main" in (path / ".env.local").read_text()

    def test_push_skips_and_reports_only_excluded_worktrees(self):
        self._exclude([str(self.quarantine)])

        output = self._push_all()

        self.assertIn(str(self.quarantined), output, "the skipped worktree was not reported")
        self.assertTrue(self._got_key(self.live), "a worktree outside temp_root must get keys")
        self.assertEqual((self.quarantined / ".env.local").read_text(), "KEEP=worktree\n")
        self.assertEqual(
            sorted(p.name for p in self.quarantined.iterdir() if p.name.startswith(".env")),
            [".env.local"],
            "a backup was written into the excluded worktree",
        )

    def test_push_reaches_every_worktree_when_nothing_is_excluded(self):
        self.cli.config._config = {}

        self._push_all()

        self.assertTrue(self._got_key(self.live))
        self.assertTrue(self._got_key(self.quarantined))

    def test_exclude_as_comma_separated_string_through_a_symlink(self):
        link = self.temp_dir / "link"
        link.symlink_to(self.quarantine)
        missing = self.temp_dir / "missing"
        self._exclude(f"{missing}, ~/link")

        with patch.dict(os.environ, {"HOME": str(self.temp_dir)}):
            output = self._push_all()

        self.assertIn(f"does not exist: {missing}", output)
        self.assertNotIn(f"does not exist: {self.quarantine}", output)
        self.assertTrue(self._got_key(self.live))
        self.assertFalse(self._got_key(self.quarantined))

    def test_exclude_in_another_letter_case_still_matches(self):
        other_case = self.temp_dir / "QUARANTINE"
        if not other_case.exists():
            self.skipTest("case-sensitive filesystem")
        self._exclude([str(other_case)])

        self._push_all()

        self.assertTrue(self._got_key(self.live))
        self.assertFalse(self._got_key(self.quarantined))

    def test_unusable_exclude_stops_the_push(self):
        for value in (
            "quarantine",
            "~nosuchuser/quarantine",
            [str(self.quarantine), 3],
            {"path": str(self.quarantine)},
            {},
            False,
        ):
            with self.subTest(value=value):
                self._exclude(value)
                with self.assertRaises(CprojError):
                    self._push_all()
                self.assertFalse(self._got_key(self.quarantined))

    def test_cleanup_removes_old_worktrees_but_not_excluded_ones(self):
        self._exclude([str(self.quarantine)])
        gone = self.temp_dir / "gone"  # deleted by hand, still registered
        _git(self.repo_dir, "worktree", "add", "-b", "feat/gone", str(gone))
        shutil.rmtree(gone)
        args = SimpleNamespace(
            repo=None,
            older_than=30,
            newer_than=None,
            merged_only=False,
            force=True,
            dry_run=False,
            yes=False,
        )

        with patch("builtins.input", return_value="y"):
            with contextlib.redirect_stdout(io.StringIO()):
                self.cli.cmd_cleanup(args)

        self.assertFalse(self.live.exists())
        self.assertTrue(self.quarantined.exists())
        self.assertIn("feat/old", _git(self.repo_dir, "branch", "--list", "feat/old"))


if __name__ == "__main__":
    unittest.main()
