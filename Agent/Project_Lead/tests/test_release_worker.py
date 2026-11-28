import copy
import unittest
from unittest.mock import Mock

from Agent.Project_Lead.release_worker import apply_request
from Agent.Project_Lead.release_git import ReleaseError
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
                                         "merged": False, "merge_sha": None}
        self.git.merge.return_value = self.git.sync.return_value = self.git.verify.return_value = self.merged
        self.windows.capture.return_value = {"finished": []}
        self.windows.restart_verify.return_value = [
            {"role": name, "workers": 1, "connected": True} for name in ROLES]

    def execute(self):
        apply_request(self.queue, "EvExample", self.git, self.windows, "work")
        return self.queue.finish.call_args.args[1]

    def test_completed_only_after_remote_local_and_eight_sockets_match(self):
        self.assertIn("[운영 반영 완료]", self.execute())
        self.git.preflight.assert_called_once()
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
        self.assertIn("운영 반영 보류", self.execute())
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
