import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cleanup


class CleanupTest(unittest.TestCase):
    def setUp(self):
        self.repo = "owner/sensors"
        self.name, self.tip, self.sha = "feat/stats", "a"*40, "b"*40
        self.pr = dict(number=5, state="closed", merged_at="today", merge_commit_sha=self.sha,
                       head=dict(ref=self.name, sha=self.tip, repo=dict(full_name=self.repo)),
                       base=dict(ref="main", repo=dict(full_name=self.repo)))
        self.branch = dict(name=self.name, protected=False, commit=dict(sha=self.tip))

    def check(self, default="main", opened=()):
        return cleanup.candidate(self.pr, self.repo, self.sha, default, [self.branch], opened)

    def test_merged(self):
        self.assertIsNone(self.check())
        self.assertTrue(self.check(default=self.name))
        for side in ("head", "base"):
            other = dict(head=dict(ref="other", repo=None), base=dict(ref="other"))
            other[side] = dict(ref=self.name, repo=dict(full_name=self.repo))
            self.assertTrue(self.check(opened=[other]))
        self.branch["protected"] = True
        self.assertTrue(self.check())
        self.branch["protected"] = False
        self.branch["commit"]["sha"] = "c"*40
        self.assertTrue(self.check())

    def test_codex_branch(self):
        name = "codex/1.8.0-text-filter-pushdown"
        self.pr["head"]["ref"] = self.branch["name"] = name
        self.assertIsNone(self.check())
        self.branch["commit"]["sha"] = "c"*40
        self.assertEqual(self.check(), "protected or changed since merge")

    def test_wrong_pr(self):
        for update in (dict(merged_at=None), dict(state="open"), dict(merge_commit_sha="d"*40),
                       dict(head=self.pr["head"] | {"repo": None}),
                       dict(head=self.pr["head"] | {"repo": {"full_name": "fork/sensors"}}),
                       dict(base=self.pr["base"] | {"ref": "dev"})):
            with patch.dict(self.pr, update):
                self.assertTrue(self.check())
        for name in ("main", "develop", "release/1.4", "dev", "fix/foo;cmd",
                     "codex", "codex/", "codex-other/topic", "codex/foo;cmd"):
            with patch.dict(self.pr["head"], ref=name), patch.dict(self.branch, name=name):
                self.assertTrue(self.check())

    def test_release_guard(self):
        args = ["cleanup.py", self.repo, "v1.4.7", self.sha, "--apply"]
        stable = b'{"tag_name":"v1.4.7","published_at":"today","prerelease":false,"draft":false}'
        with patch("sys.argv", args), patch("cleanup.delete") as delete:
            for replies in ([b'{"draft":true}'], [b'{"draft":false,"prerelease":true}'],
                            [stable, b'{"sha":"wrong"}']):
                with patch("cleanup.subprocess.check_output", side_effect=replies), self.assertRaises(SystemExit):
                    cleanup.main()
            with patch("cleanup.subprocess.check_output", side_effect=[
                     stable, ('{"sha":"%s"}' % self.sha).encode(), b'[[]]']):
                cleanup.main()
            delete.assert_not_called()

    def test_delete_requires_current_tip(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "remote.git"

            def git(*args):
                return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

            subprocess.run(["git", "init", "--bare", "-q", str(repo)], check=True)
            tree = subprocess.check_output(
                ["git", "-C", str(repo), "mktree"], input=b"").decode().strip()

            def commit(label):
                return git("-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                           "commit-tree", tree, "-m", label)

            old, new = commit("released"), commit("new work")
            ref = "refs/heads/" + self.name
            git("update-ref", ref, new)
            with self.assertRaises(subprocess.CalledProcessError):
                cleanup.delete(str(repo), self.name, old)
            self.assertEqual(git("rev-parse", ref), new)
            cleanup.delete(str(repo), self.name, new)
            self.assertEqual(git("for-each-ref", ref), "")
