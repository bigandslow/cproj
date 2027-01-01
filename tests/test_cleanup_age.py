#!/usr/bin/env python3
"""cleanup selects worktrees by real age.

--older-than 0 means every cproj-created worktree that is not protected or in use.
"""

import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

from tests.test_cleanup_live import _Base, _git


class TestOlderThan(_Base):
    def _aged_worktree(self, name, age):
        path = self._worktree(name)
        created = (datetime.now(timezone.utc) - age).isoformat()
        (path / ".cproj" / ".agent.json").write_text(
            json.dumps(
                {
                    "project": {"repo_path": str(self.repo_dir)},
                    "workspace": {"created_at": created},
                }
            )
        )
        return path

    def _present(self, path):
        return str(path.resolve()) in _git(self.repo_dir, "worktree", "list")

    def test_one_keeps_a_worktree_created_an_hour_ago(self):
        path = self._aged_worktree("fresh", timedelta(hours=1))
        self._cleanup(older_than=1)
        self.assertTrue(self._present(path))

    def test_one_removes_a_worktree_a_day_and_an_hour_old(self):
        path = self._aged_worktree("older", timedelta(days=1, hours=1))
        self._cleanup(older_than=1)
        self.assertFalse(self._present(path))

    def test_zero_is_a_criterion_not_a_prompt(self):
        path = self._aged_worktree("fresh", timedelta(hours=1))

        def answer(prompt=""):
            if "cleanup method" in prompt:
                raise AssertionError("asked for cleanup criteria despite --older-than 0")
            return "y"

        with (
            patch.object(self.cli, "_is_interactive", return_value=True),
            patch("builtins.input", side_effect=answer),
        ):
            self._cleanup(older_than=0, yes=False)
        self.assertFalse(self._present(path))

    def test_zero_leaves_worktrees_cproj_did_not_create(self):
        bare = self.temp_dir / "bare"
        _git(self.repo_dir, "worktree", "add", "-b", "feat/bare", str(bare))
        fresh = self._aged_worktree("fresh", timedelta(hours=1))
        self._cleanup(older_than=0)
        self.assertTrue(self._present(bare))
        self.assertFalse(self._present(fresh))

    def test_newer_than_one_uses_real_age(self):
        fresh = self._aged_worktree("fresh", timedelta(hours=1))
        older = self._aged_worktree("older", timedelta(days=1, hours=1))
        menu = iter(["2"])

        def answer(prompt=""):
            if "cleanup method" in prompt:
                return next(menu)  # a second menu prompt raises StopIteration
            if "newer than" in prompt:
                return "1"
            return "y"

        with (
            patch.object(self.cli, "_is_interactive", return_value=True),
            patch("builtins.input", side_effect=answer),
        ):
            self._cleanup(older_than=None, yes=False)
        self.assertFalse(self._present(fresh))
        self.assertTrue(self._present(older))


if __name__ == "__main__":
    unittest.main()
