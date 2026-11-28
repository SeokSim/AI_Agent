import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from Agent.Project_Lead.release_git import BRANCH, REPOSITORY, ReleaseError, ReleaseGit


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "GCM_"))}
    env.update(GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
    return subprocess.check_output(["git", "-C", str(root), "-c", "core.hooksPath=NUL",
                                    *args], env=env, stderr=subprocess.PIPE).decode().strip()


def identity(root):
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "core.autocrlf", "false")


class ReleaseGitTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.upstream = Path(tmp.name, "upstream")
        self.local = Path(tmp.name, "local")
        self.upstream.mkdir()
        git(self.upstream, "init", "-q", "-b", "main")
        identity(self.upstream)
        for path in ("code.py", "retired.md", "other.md"):
            (self.upstream / path).write_text("before\n", encoding="utf-8")
        git(self.upstream, "add", ".")
        git(self.upstream, "commit", "-qm", "base")
        self.base = git(self.upstream, "rev-parse", "HEAD")
        git(self.upstream, "clone", "--local", "-q", str(self.upstream), str(self.local))
        identity(self.local)
        git(self.upstream, "switch", "-qc", BRANCH)
        (self.upstream / "code.py").write_text("after\n", encoding="utf-8")
        (self.upstream / "new.py").write_text("added\n", encoding="utf-8")
        (self.upstream / "retired.md").unlink()
        git(self.upstream, "add", "-A")
        git(self.upstream, "commit", "-qm", "review")
        self.head = git(self.upstream, "rev-parse", "HEAD")
        self.release = ReleaseGit(self.local)
        self.release.env["GIT_ALLOW_PROTOCOL"] = "file"
        self.release._origin = lambda: None  # this fixture's only remote is in its temporary directory

    def merge_fixture(self):
        git(self.upstream, "switch", "-q", "main")
        git(self.upstream, "merge", "-q", "--no-ff", "-m", "merge", BRANCH)
        return git(self.upstream, "rev-parse", "HEAD")

    def test_clean_fast_forward_and_repeat(self):
        self.release.preflight(self.head, self.base)
        sha = self.merge_fixture()
        git(self.upstream, "branch", "-d", BRANCH)
        self.assertEqual(sha, self.release.sync(sha, self.head))
        self.assertEqual(sha, self.release.sync(sha, self.head))
        self.assertEqual("", git(self.local, "status", "--short"))
        self.assertEqual("after\n", (self.local / "code.py").read_text())
        self.assertEqual(sha, self.release.verify(sha, self.head))
        (self.local / "code.py").write_bytes(b"later draft")
        with self.assertRaisesRegex(ReleaseError, "파일 대조"):
            self.release.verify(sha, self.head)
        self.assertEqual(b"later draft", (self.local / "code.py").read_bytes())

    def test_approved_worktree_and_unrelated_edits_preserved(self):
        for path in ("code.py", "new.py"):
            (self.local / path).write_bytes((self.upstream / path).read_bytes())
        (self.local / "retired.md").unlink()
        private = self.local / "settings.toml"
        private.write_bytes(b"local settings\r\n")
        (self.local / "other.md").write_bytes(b"staged draft")
        git(self.local, "add", "other.md")
        (self.local / "other.md").write_bytes(b"another draft")
        self.release.preflight(self.head, self.base)
        sha = self.merge_fixture()
        self.assertEqual(sha, self.release.sync(sha, self.head))
        self.assertEqual(b"local settings\r\n", private.read_bytes())
        self.assertEqual(b"another draft", (self.local / "other.md").read_bytes())
        self.assertFalse((self.local / "retired.md").exists())
        self.assertEqual("other.md", git(self.local, "diff", "--cached", "--name-only"))
        self.assertEqual("staged draft", git(self.local, "show", ":other.md"))

    def test_worktree_and_staged_conflicts_block_before_apply(self):
        edit = self.local / "code.py"
        edit.write_bytes(b"my draft")
        with self.assertRaisesRegex(ReleaseError, "로컬 편집"):
            self.release.preflight(self.head, self.base)
        git(self.local, "add", "code.py")
        edit.write_bytes((self.upstream / "code.py").read_bytes())
        with self.assertRaisesRegex(ReleaseError, "로컬 편집"):
            self.release.preflight(self.head, self.base)
        self.assertEqual("my draft", git(self.local, "show", ":code.py"))
        self.assertEqual(self.base, git(self.local, "rev-parse", "HEAD"))

    def test_live_settings_and_changed_review_branch_block(self):
        (self.upstream / "settings.toml").write_text("example=0", encoding="utf-8")
        git(self.upstream, "add", "settings.toml")
        git(self.upstream, "commit", "-qm", "protected")
        with self.assertRaisesRegex(ReleaseError, "기준이 바뀌"):
            self.release.preflight(self.head, self.base)
        with self.assertRaisesRegex(ReleaseError, "운영 전용"):
            self.release.preflight(git(self.upstream, "rev-parse", "HEAD"), self.base)

    def test_existing_remote_branch_and_parent_match_required(self):
        self.release.preflight(self.head, self.base)
        sha = self.merge_fixture()
        with self.assertRaisesRegex(ReleaseError, "원격 main"):
            self.release.sync(sha, self.base)
        (self.upstream / "another.md").write_text("new", encoding="utf-8")
        git(self.upstream, "add", "another.md")
        git(self.upstream, "commit", "-qm", "new main")
        with self.assertRaisesRegex(ReleaseError, "원격 main"):
            self.release.sync(sha, self.head)
        self.assertEqual(self.base, git(self.local, "rev-parse", "HEAD"))

    def test_origin_and_fork_rejected(self):
        adapter = ReleaseGit(self.local)
        with self.assertRaisesRegex(ReleaseError, "origin"):
            adapter.inspect(5)
        reply = {"number": 5, "base": {"repo": {"full_name": REPOSITORY}, "ref": "main"},
                 "head": {"repo": {"full_name": "other/AI_Agent"}, "ref": BRANCH}}
        with patch.object(self.release, "_api", return_value=reply), self.assertRaisesRegex(ReleaseError, "같은 저장소"):
            self.release.inspect(5)

    def test_api_head_guard_and_recovery_after_lost_merge_response(self):
        merged = None
        operations = []

        def api(method, number, payload=None):
            nonlocal merged
            operations.append(method)
            if method == "PUT":
                self.assertEqual({"sha": self.head, "merge_method": "merge"}, payload)
                merged = self.merge_fixture()
                raise ReleaseError("lost")
            return {"number": number, "base": {"repo": {"full_name": REPOSITORY}, "ref": "main", "sha": self.base},
                    "head": {"repo": {"full_name": REPOSITORY}, "ref": BRANCH, "sha": self.head},
                    "state": "closed" if merged else "open", "merged": bool(merged), "merge_commit_sha": merged,
                    "updated_at": "2025-01-02T03:04:05Z"}

        with patch.object(self.release, "_api", side_effect=api):
            with self.assertRaisesRegex(ReleaseError, "PR 내용"):
                self.release.merge(5, self.base)
            self.assertEqual(self.release.merge(5, self.head), merged)
            self.assertEqual(self.release.merge(5, self.head), merged)
        self.assertEqual(1, operations.count("PUT"))
