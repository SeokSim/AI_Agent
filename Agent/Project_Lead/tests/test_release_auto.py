import unittest
from unittest.mock import Mock, patch

from Agent.Project_Lead.release_auto import discover
from Agent.Project_Lead.release_approvals import ApprovalPending
from Agent.Project_Lead.release_tests import TestPending
from Agent.Project_Lead.release_git import ReleaseError
from Agent.Project_Lead.release_git import ReleaseGit


class DiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.repo = Mock()
        self.queue = Mock()
        self.info = {"merged": False, "head": "a" * 40, "base": "b" * 40, "mergeable_state": "clean"}
        self.repo.open_review_pr.return_value = 7, self.info
        self.records = self.enterContext(patch("Agent.Project_Lead.release_auto.check_recorded"))
        self.ci = self.enterContext(patch("Agent.Project_Lead.release_auto.test_final_commit"))

    def discover(self):
        return discover("root", self.repo, self.queue, {})

    def test_no_pr_or_protected_approval_pending_cannot_start(self):
        self.repo.open_review_pr.return_value = None
        self.assertEqual(self.discover(), "no_open_pr")
        self.repo.open_review_pr.return_value = 7, self.info
        self.records.side_effect = ApprovalPending("승인 대기")
        self.assertEqual(self.discover(), "waiting_for_records")
        self.ci.assert_not_called()
        self.queue.enqueue_auto.assert_not_called()

    def test_pending_red_and_github_review_hold_until_green(self):
        self.ci.side_effect = TestPending("진행 중")
        self.assertEqual(self.discover(), "waiting_for_tests")
        self.ci.side_effect = ReleaseError("시험 실패")
        self.assertEqual(self.discover(), "tests_blocked")
        self.queue.report_hold.assert_called_once()
        self.ci.side_effect = None
        self.info["mergeable_state"] = "blocked"
        self.assertEqual(self.discover(), "waiting_for_github")
        self.queue.enqueue_auto.assert_not_called()
        self.info["mergeable_state"] = "clean"
        self.assertEqual(self.discover(), "queued")
        self.queue.enqueue_auto.assert_called_once_with({}, 7, self.info)

    def test_unauthenticated_history_has_no_test_or_release(self):
        self.records.side_effect = ReleaseError("기록 불일치")
        self.assertEqual(self.discover(), "records_blocked")
        self.ci.assert_not_called()
        self.queue.enqueue_auto.assert_not_called()

    def test_worktree_conflict_can_be_resolved_without_a_slack_command(self):
        self.repo.tested_tree.side_effect = ReleaseError("로컬 편집 확인")
        self.assertEqual(self.discover(), "preflight_blocked")
        self.queue.enqueue_auto.assert_not_called()
        self.repo.tested_tree.side_effect = None
        self.assertEqual(self.discover(), "queued")

    def test_github_discovery_ignores_drafts_and_pins_one_candidate(self):
        repo = Mock(spec=ReleaseGit)
        for rows in ([], [{"draft": True, "number": 7}]):
            repo._request.return_value = rows
            self.assertIsNone(ReleaseGit.open_review_pr(repo))
        repo._request.return_value = [{"draft": False, "number": 7}]
        repo.inspect.return_value = self.info
        self.assertEqual(ReleaseGit.open_review_pr(repo), (7, self.info))
        repo.inspect.assert_called_once_with(7)
        repo._request.return_value *= 2
        with self.assertRaises(ReleaseError):
            ReleaseGit.open_review_pr(repo)
