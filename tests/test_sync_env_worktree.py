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


class TestPushToAllWorktreesStaysInTempRoot(unittest.TestCase):
    """`sync-env --push --all-worktrees` must not write into a worktree that was
    moved out of temp_root (e.g. a cleanup tool's quarantine): it is still a
    registered git worktree with its .agent.json, and the env files and backups
    written there blocked that tool from deleting it."""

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
        (self.repo_dir / ".env.local").write_text("NEW_KEY=from-main\n")

        self.temp_root = self.temp_dir / "workspaces"
        self.inside = self.temp_root / "proj_feat" / "inside"
        self.outside = self.temp_dir / "quarantine" / "outside"
        for path, branch in ((self.inside, "feat/inside"), (self.outside, "feat/outside")):
            path.parent.mkdir(parents=True)
            _git(self.repo_dir, "worktree", "add", "-b", branch, str(path))
            (path / ".cproj").mkdir()
            (path / ".cproj" / ".agent.json").write_text(
                json.dumps({"project": {"repo_path": str(self.repo_dir)}})
            )
            (path / ".env.local").write_text("KEEP=worktree\n")

        self.cli = CprojCLI()
        self.cli.config._config = {"temp_root": str(self.temp_root)}
        self.original_cwd = Path.cwd()
        os.chdir(self.repo_dir)

    def tearDown(self):
        os.chdir(self.original_cwd)
        shutil.rmtree(self.temp_dir)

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

    def test_only_worktrees_inside_temp_root_are_updated(self):
        output = self._push_all()

        self.assertIn(str(self.outside), output, "the skipped worktree was not reported")
        self.assertIn("NEW_KEY=from-main", (self.inside / ".env.local").read_text())
        self.assertEqual((self.outside / ".env.local").read_text(), "KEEP=worktree\n")
        self.assertEqual(
            sorted(p.name for p in self.outside.iterdir() if p.name.startswith(".env")),
            [".env.local"],
            "a backup was written into the worktree outside temp_root",
        )

    def test_temp_root_through_a_symlink_still_matches(self):
        link = self.temp_dir / "link"
        link.symlink_to(self.temp_root)
        self.cli.config._config = {"temp_root": str(link)}

        self._push_all()

        self.assertIn("NEW_KEY=from-main", (self.inside / ".env.local").read_text())


if __name__ == "__main__":
    unittest.main()
