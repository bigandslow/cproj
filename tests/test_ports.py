#!/usr/bin/env python3
"""Tests for freeing port slots by path and pruning stale slots"""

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

from cproj import CprojCLI, CprojError, PortRegistry  # noqa: E402


def _git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


class TestPortsFreeAndPrune(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.repo = self.temp_dir / "proj"
        self.repo.mkdir()
        _git(self.repo, "init")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test User")
        _git(self.repo, "config", "commit.gpgsign", "false")
        (self.repo / ".cproj").mkdir()
        (self.repo / ".cproj" / "project.yaml").write_text("name: proj\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")

        self.home = self.temp_dir / "home"
        self.home.mkdir()
        home_patch = patch.object(Path, "home", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        self.cli = CprojCLI()

    def _registry(self, table):
        path = self.home / ".config" / "cproj" / "ports.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(table))

    def _allocations(self, project="proj"):
        return PortRegistry().list_allocations(project)

    def _free(self, offset=None, path=None, missing_ok=False):
        args = SimpleNamespace(offset=offset, path=path, missing_ok=missing_ok, project=None)
        with contextlib.redirect_stdout(io.StringIO()):
            self.cli.cmd_ports_free(args)

    def _prune(self, dry_run=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.cli.cmd_ports_prune(SimpleNamespace(dry_run=dry_run, json=True))
        return json.loads(out.getvalue())

    # ------------------------------------------------------------- free --path

    def test_free_by_path_frees_only_that_slot(self):
        a, b = self.temp_dir / "wt-a", self.temp_dir / "wt-b"
        self._registry({"proj": {str(a): 3, str(b): 4}, "other": {str(a): 3}})
        self._free(path=a)
        self.assertEqual(self._allocations(), {str(b): 4})
        self.assertEqual(self._allocations("other"), {str(a): 3})

    def test_free_by_path_matches_a_key_stored_resolved(self):
        real = self.temp_dir / "real"
        real.mkdir()
        link = self.temp_dir / "link"
        link.symlink_to(real)
        self._registry({"proj": {str(real / "wt"): 5}})
        self._free(path=link / "wt")
        self.assertEqual(self._allocations(), {})

    def test_free_unknown_path_errors_unless_missing_ok(self):
        self._registry({"proj": {str(self.temp_dir / "wt-a"): 3}})
        gone = self.temp_dir / "never-allocated"
        with self.assertRaises(CprojError):
            self._free(path=gone)
        self._free(path=gone, missing_ok=True)
        self._free(offset=9, missing_ok=True)
        self.assertEqual(self._allocations(), {str(self.temp_dir / "wt-a"): 3})

    def test_free_needs_exactly_one_of_offset_and_path(self):
        self._registry({"proj": {str(self.temp_dir / "wt-a"): 3}})
        with self.assertRaises(CprojError):
            self._free()
        with self.assertRaises(CprojError):
            self._free(offset=3, path=self.temp_dir / "wt-a")
        self.assertEqual(len(self._allocations()), 1)

    def test_free_by_offset_still_works(self):
        a = self.temp_dir / "wt-a"
        self._registry({"proj": {str(a): 3}})
        self._free(offset=3)
        self.assertEqual(self._allocations(), {})

    # ------------------------------------------------------------------ prune

    def test_prune_frees_only_missing_unregistered_paths(self):
        live = self.temp_dir / "live"
        _git(self.repo, "worktree", "add", "-q", "-b", "live", str(live))
        moved = self.temp_dir / "moved"  # registered with git, but its dir is gone
        _git(self.repo, "worktree", "add", "-q", "-b", "moved", str(moved))
        _git(self.repo, "worktree", "lock", str(moved))
        os.rename(moved, self.temp_dir / "elsewhere")
        plain = self.temp_dir / "plain-dir"  # exists, not a worktree: leave it
        plain.mkdir()
        gone = self.temp_dir / "deleted-by-hand"
        other_gone = self.temp_dir / "other-project-gone"
        self._registry(
            {
                "proj": {str(live): 1, str(moved): 2, str(gone): 3, str(plain): 4},
                "other": {str(other_gone): 5},
            }
        )

        result = self._prune()

        self.assertEqual(result["freed"], [{"offset": 3, "path": str(gone)}])
        self.assertEqual(self._allocations(), {str(live): 1, str(moved): 2, str(plain): 4})
        self.assertEqual(self._allocations("other"), {str(other_gone): 5})

    def test_prune_dry_run_reports_without_freeing(self):
        gone = self.temp_dir / "deleted-by-hand"
        self._registry({"proj": {str(gone): 3}})
        result = self._prune(dry_run=True)
        self.assertEqual(
            result,
            {"project": "proj", "dry_run": True, "freed": [{"offset": 3, "path": str(gone)}]},
        )
        self.assertEqual(self._allocations(), {str(gone): 3})

    def test_prune_outside_a_repo_errors(self):
        outside = self.temp_dir / "outside"
        outside.mkdir()
        os.chdir(outside)
        with self.assertRaises(CprojError):
            self._prune()

    def test_prune_keeps_a_registered_worktree_reached_through_a_symlink(self):
        # git lists the path as given; cproj stores the resolved path.
        real = self.temp_dir / "real"
        real.mkdir()
        link = self.temp_dir / "link"
        link.symlink_to(real)
        _git(self.repo, "worktree", "add", "-q", "-b", "via-link", str(link / "wt"))
        _git(self.repo, "worktree", "lock", str(link / "wt"))
        os.rename(real / "wt", self.temp_dir / "elsewhere")
        self._registry({"proj": {str(real / "wt"): 6}})
        self.assertEqual(self._prune()["freed"], [])
        self.assertEqual(self._allocations(), {str(real / "wt"): 6})

    def test_free_and_prune_from_a_cproj_worktree_use_the_main_project(self):
        wt = self.temp_dir / "wt"
        _git(self.repo, "worktree", "add", "-q", "-b", "wt", str(wt))
        (wt / ".cproj" / ".agent.json").write_text(
            json.dumps({"project": {"name": "proj", "repo_path": str(self.repo)}})
        )
        (wt / ".cproj" / "project.yaml").write_text("name: wrong\n")  # worktree-local edit
        gone_a, gone_b = self.temp_dir / "gone-a", self.temp_dir / "gone-b"
        self._registry({"proj": {str(gone_a): 3, str(gone_b): 4}})
        os.chdir(wt)
        self._free(path=gone_a)
        self.assertEqual(self._prune()["freed"], [{"offset": 4, "path": str(gone_b)}])
        self.assertEqual(self._allocations(), {})

    # -------------------------------------------------------------------- CLI

    def _run(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                self.cli.run(list(argv))
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_cli_contract_used_by_scripts(self):
        a, gone = self.temp_dir / "wt-a", self.temp_dir / "gone"
        a.mkdir()
        self._registry({"proj": {str(a): 3, str(gone): 4}})
        self.assertEqual(
            self._run("ports", "free", f"--path={self.temp_dir / 'x'}", "--missing-ok")[0], 0
        )
        self.assertEqual(self._run("ports", "free")[0], 1)
        code, out = self._run("ports", "prune", "--dry-run", "--json")
        self.assertEqual((code, json.loads(out)["freed"]), (0, [{"offset": 4, "path": str(gone)}]))
        self.assertEqual(self._run("ports", "free", f"--path={a}")[0], 0)
        self.assertEqual(self._run("ports", "free", "4")[0], 0)
        self.assertEqual(self._allocations(), {})


if __name__ == "__main__":
    unittest.main()
