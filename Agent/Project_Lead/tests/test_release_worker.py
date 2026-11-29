import copy
import unittest
from unittest.mock import Mock, patch

from Agent.Project_Lead.release_worker import apply_request
from Agent.Project_Lead.release_git import ReleaseError, ReleaseUnavailable
from Agent.Project_Lead.release_tests import TestFailed
from Agent.Project_Lead.release_windows import ROLES, ReleaseWindowsError


class ReleaseWorkerTest(unittest.TestCase):
    def setUp(self):
        self.queue, self.git, self.windows = Mock(), Mock(), Mock()
        self.windows.ReleaseWindowsError = ReleaseWindowsError
        self.queue.previous.return_value = None
        self.pinned = "a" * 40
        self.merged = "b" * 40
        self.pin = {"head": self.pinned, "base": "c" * 40, "pinned_at_receipt": True}
        self.queue.get.return_value = {"state": "running", "pr": 5, "progress": self.pin.copy()}
        self.git.inspect.return_value = {"head": self.pinned, "base": "c" * 40,
                                         "merged": False, "merge_sha": None, "mergeable_state": "clean"}
        self.git.tested_tree.return_value = "d" * 40
        self.recorded = self.enterContext(patch("Agent.Project_Lead.release_worker.check_recorded"))
        self.green = self.enterContext(patch("Agent.Project_Lead.release_worker.test_final_commit"))
        self.green.return_value = {"head": self.pinned, "url": "https://example.com/ci", "suites": ["suite"]}
        self.git.merge.return_value = self.git.sync.return_value = self.git.verify.return_value = self.merged
        self.windows.capture.return_value = {"finished": []}
        self.windows.restart_verify.return_value = [
            {"role": name, "workers": 1, "connected": True} for name in ROLES]

    def execute(self):
        apply_request(self.queue, "EvExample", self.git, self.windows, "work")
        return self.queue.finish.call_args.args[1]

    def test_completed_only_after_remote_local_and_eight_sockets_match(self):
        self.assertIn("[운영 반영 완료]", self.execute())
        self.git.tested_tree.assert_called_once()
        self.git.merge.assert_called_once_with(5, self.pinned)
        self.git.sync.assert_called_once_with(self.merged, self.pinned)
        self.windows.restart_verify.assert_called_once()
        old = copy.deepcopy(self.queue.get.return_value["progress"])
        self.queue.get.return_value["progress"] = self.pin.copy()
        self.queue.previous.return_value = old
        self.git.inspect.return_value.update(merged=True, merge_sha=self.merged)
        self.assertIn("이미 운영 반영 완료", self.execute())
        self.windows.restart_verify.assert_called_once()

    def test_uncertain_merge_resumes_from_remote_without_repeating_merge(self):
        self.git.sync.side_effect = ReleaseError("원격 확인 대기")
        first = self.execute()
        self.assertIn("운영 반영 보류", first)
        self.assertIn(self.merged[:12], first)
        self.windows.restart_verify.assert_not_called()
        self.git.sync.side_effect = None
        self.git.inspect.return_value.update(merged=True, merge_sha=self.merged)
        self.assertIn("운영 반영 완료", self.execute())
        self.git.merge.assert_called_once()
        self.windows.capture.assert_called_once()

    def test_changed_head_and_failed_socket_cannot_be_reported_as_complete(self):
        self.queue.get.return_value["progress"] = {**self.pin, "head": "f" * 40}
        self.assertIn("PR 커밋이 바뀌었습니다", self.execute())
        self.git.merge.assert_not_called()
        self.queue.get.return_value["progress"] = self.pin.copy()
        self.windows.restart_verify.return_value[-1]["connected"] = False
        self.queue.get.return_value["progress"]["automatic"] = True
        failure = self.execute()
        self.assertIn("운영 반영 보류", failure)
        self.assertIn("새 Slack 연결 로그", failure)
        self.assertIn("자동 재시도는 종료", failure)
        self.assertIn("PR #5 운영 반영해줘", failure)
        self.assertFalse(self.queue.get.return_value["progress"].get("verified"))

    def test_fresh_request_can_use_updated_base_before_merge(self):
        self.queue.previous.return_value = {
            "head": self.pinned, "base": "d" * 40, "windows": {"finished": []}}
        self.assertIn("운영 반영 완료", self.execute())
        self.windows.capture.assert_called_once()

    def test_changed_main_after_restart_is_not_reported_as_completed(self):
        self.git.verify.side_effect = ReleaseError("원격 main의 현재 커밋이 달라졌습니다.")
        self.assertIn("완료 직전 원격·로컬 재확인", self.execute())
        self.assertFalse(self.queue.get.return_value["progress"].get("verified"))

    def test_no_pinned_revision_cannot_execute(self):
        self.queue.get.return_value["progress"] = {}
        self.assertIn("접수 당시 검토 버전", self.execute())
        self.git.merge.assert_not_called()

    def test_changed_candidate_after_green_cannot_merge(self):
        first = self.git.inspect.return_value
        self.git.inspect.side_effect = [first, {**first, "head": "f" * 40}]
        self.assertIn("시험 후 PR", self.execute())
        self.git.merge.assert_not_called()

    def test_red_checks_or_missing_native_approval_cannot_merge(self):
        for check in (self.green, self.recorded):
            check.side_effect = ReleaseError("검증 대기")
            self.assertIn("운영 반영 보류", self.execute())
            self.git.merge.assert_not_called()
            self.windows.capture.assert_not_called()
            check.side_effect = None

    def test_actual_merge_must_match_checked_tree_before_windows_sync(self):
        self.git.verify_merge_tree.side_effect = ReleaseError("실제 병합 파일이 다릅니다.")
        self.assertIn("실제 병합 파일", self.execute())
        self.git.sync.assert_not_called()
        self.windows.restart_verify.assert_not_called()

    def test_already_merged_elsewhere_cannot_start_automatic_deployment(self):
        self.queue.get.return_value["progress"]["automatic"] = True
        self.git.inspect.return_value.update(merged=True, merge_sha=self.merged)
        result = self.execute()
        self.assertIn("병합 전", result)
        self.assertIn("증빙을 복구", result)
        self.assertNotIn("PR #5 운영 반영해줘", result)
        self.git.sync.assert_not_called()

    def test_rerun_after_failed_attempt_uses_same_auto_request(self):
        request = self.queue.get.return_value
        request.update(team="team", app="app", channel="channel", user="user")
        request["progress"]["automatic"] = True
        self.green.side_effect = TestFailed("회귀 시험 실패")
        self.queue.defer.return_value = True
        apply_request(self.queue, "record", self.git, self.windows, "work")
        self.queue.defer.assert_called_once_with("record", pending=True)
        self.queue.report_hold.assert_called_once()
        self.queue.finish.assert_not_called()
        self.git.merge.assert_not_called()
        self.green.side_effect = None
        self.assertIn("운영 반영 완료", self.execute())

    def test_transient_failure_explains_retry_then_gives_help_on_exhaustion(self):
        self.queue.get.return_value["progress"]["automatic"] = True
        self.git.inspect.side_effect = ReleaseUnavailable("연결 지연")
        self.queue.defer.return_value = True
        apply_request(self.queue, "EvExample", self.git, self.windows, "work")
        notice = self.queue.defer.call_args.kwargs["notice"]
        self.assertIn("2분·5분·15분", notice)
        self.assertIn("연결 지연", notice)
        self.queue.finish.assert_not_called()
        self.queue.defer.return_value = False
        failure = self.execute()
        self.assertIn("운영 계정의 GitHub 연결", failure)
        self.assertIn("PR #5 운영 반영해줘", failure)
        self.git.merge.assert_not_called()
