#!/usr/bin/env python3
"""cleanup, merge and --recreate must not remove a worktree that is in use.

In use means locked (`git worktree lock`, as a session hook does for its launch
folder) or a running process has it as cwd or holds a file open under it.
"""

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

import cproj  # noqa: E402
from cproj import CprojCLI, CprojError, GitWorktree  # noqa: E402


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


class _Base(unittest.TestCase):
    def setUp(self):
        # Not resolved: on macOS this is /var/..., while lsof reports /private/var/...
        self.temp_dir = Path(tempfile.mkdtemp())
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

        home = self.temp_dir / "home"
        home.mkdir()
        home_patch = patch.object(Path, "home", return_value=home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.repo_dir)
        self.cli = CprojCLI()
        self.cli.config._config = {"temp_root": str(self.temp_dir / "workspaces")}

    def _worktree(self, name):
        path = self.temp_dir / name
        _git(self.repo_dir, "worktree", "add", "-b", f"feat/{name}", str(path))
        (path / ".cproj").mkdir()
        (path / ".cproj" / ".agent.json").write_text(
            json.dumps(
                {
                    "project": {"repo_path": str(self.repo_dir)},
                    "workspace": {"created_at": "2020-01-01T00:00:00Z"},
                }
            )
        )
        return path

    def _hold(self, path):
        """A process whose cwd is ``path`` for the rest of the test"""
        proc = subprocess.Popen(["sleep", "60"], cwd=str(path))
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def _cleanup(self, **overrides):
        args = SimpleNamespace(
            repo=str(self.repo_dir),
            older_than=30,
            newer_than=None,
            merged_only=False,
            force=True,
            dry_run=False,
            yes=True,
        )
        for key, value in overrides.items():
            setattr(args, key, value)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cli.cmd_cleanup(args)
        return out.getvalue()


class TestCleanupSkipsLiveWorktrees(_Base):
    def test_process_in_worktree_keeps_it(self):
        busy = self._worktree("busy")
        idle = self._worktree("idle")
        self._hold(busy)

        out = self._cleanup()

        self.assertTrue(busy.exists())
        self.assertFalse(idle.exists())
        self.assertIn("busy", out)
        self.assertIn("in use", out)
        self.assertIn("sleep", out)

    def test_open_file_under_worktree_keeps_it(self):
        busy = self._worktree("busy")
        out = f"p{os.getpid()}\ncpython\nfcwd\nn/\np4242\ncvim\nf3\nn{busy.resolve()}/sub/f\n"

        opened = cproj.open_paths(lsof=lambda: out)

        self.assertEqual(cproj.users_of(busy, opened), ["vim (pid 4242)"])
        # Component boundary: "bus" is a prefix of "busy" but not a parent
        self.assertEqual(cproj.users_of(self.temp_dir / "bus", opened), [])

    def test_locked_worktree_is_kept_even_with_force(self):
        locked = self._worktree("locked")
        idle = self._worktree("idle")
        _git(self.repo_dir, "worktree", "lock", "--reason", "claude-session-lock: t", str(locked))

        out = self._cleanup()

        self.assertTrue(locked.exists())
        self.assertFalse(idle.exists())
        self.assertIn("locked", out)
        self.assertIn("claude-session-lock: t", out)

    def test_locked_worktree_whose_folder_is_gone_is_kept(self):
        locked = self._worktree("locked")
        _git(self.repo_dir, "worktree", "lock", str(locked))
        shutil.rmtree(locked)

        self._cleanup()

        self.assertIn(str(locked.resolve()), _git(self.repo_dir, "worktree", "list"))

    def test_interactive_selection_skips_live_worktree(self):
        busy = self._worktree("busy")
        self._hold(busy)

        # Method 1 (pick by hand), "y" to the worktree, "y" to confirm
        with patch("builtins.input", side_effect=["1", "y", "y", "y"]):
            with patch.object(self.cli, "_is_interactive", return_value=True):
                out = self._cleanup(older_than=None, yes=False)

        self.assertTrue(busy.exists())
        self.assertIn("in use", out)

    def test_lsof_failure_removes_nothing(self):
        idle = self._worktree("idle")
        for failure in (OSError("no lsof"), subprocess.TimeoutExpired("lsof", 120)):
            with self.subTest(failure=failure):
                with patch.object(cproj, "_run_lsof", side_effect=failure):
                    with self.assertRaisesRegex(CprojError, "lsof"):
                        self._cleanup()
                self.assertTrue(idle.exists())

    def test_lsof_output_without_own_process_removes_nothing(self):
        idle = self._worktree("idle")
        with (
            patch.object(cproj, "_run_lsof", return_value=""),
            self.assertRaisesRegex(CprojError, "lsof"),
        ):
            self._cleanup()
        self.assertTrue(idle.exists())

    def test_dry_run_lists_skipped(self):
        busy = self._worktree("busy")
        self._hold(busy)

        out = self._cleanup(dry_run=True)

        self.assertTrue(busy.exists())
        self.assertIn("in use", out)
        self.assertNotIn(f"Would remove: {busy}", out)


class TestRemoveWorktreeRefusesLock(_Base):
    def test_remove_worktree_refuses_locked(self):
        locked = self._worktree("locked")
        _git(self.repo_dir, "worktree", "lock", str(locked))
        with self.assertRaisesRegex(CprojError, "locked"):
            GitWorktree(self.repo_dir).remove_worktree(locked, force=True)
        self.assertTrue(locked.exists())


class TestMergeCleanup(_Base):
    def _merge(self, worktree):
        os.chdir(worktree)
        args = SimpleNamespace(force=True, squash=True, delete_remote=False, keep_worktree=False)
        out = io.StringIO()
        with patch.object(cproj.GitHubIntegration, "is_available", return_value=True):
            with patch.object(cproj.GitHubIntegration, "merge_pr", return_value=True):
                with contextlib.redirect_stdout(out):
                    self.cli.cmd_merge(args)
        os.chdir(self.repo_dir)
        return out.getvalue()

    def test_merge_from_inside_worktree_still_removes_it(self):
        wt = self._worktree("done")
        self._merge(wt)
        self.assertFalse(wt.exists())

    def test_merge_keeps_worktree_another_process_uses(self):
        wt = self._worktree("done")
        self._hold(wt)
        out = self._merge(wt)
        self.assertTrue(wt.exists())
        self.assertIn("in use", out)

    def test_merge_keeps_locked_worktree(self):
        wt = self._worktree("done")
        _git(self.repo_dir, "worktree", "lock", str(wt))
        out = self._merge(wt)
        self.assertTrue(wt.exists())
        self.assertIn("locked", out)


if __name__ == "__main__":
    unittest.main()
