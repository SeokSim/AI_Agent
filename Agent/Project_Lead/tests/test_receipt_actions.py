import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from Agent.Project_Lead.slack_runtime import Service
from Agent.Project_Lead.storage import Store
from Agent.Project_Lead.tests.test_project_lead import SCOPE, message


class ReceiptActionTests(unittest.TestCase):
    def test_receipts_name_read_decision_lookup_and_planning(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "state.sqlite3")
            store.bind(SCOPE)
            web = Mock()
            web.chat_postMessage.return_value = {"ts": "1900000099.000001"}
            service = Service(store, web, SCOPE, Mock())
            root = message(1, "도구 읽기 안건 자료를 확인해 줘")
            for payload in (root, message(2, "진행상황", root), message(3, "다음 순서를 정하자", root)):
                self.assertTrue(service.receive(payload))
                self.assertTrue(service.post_receipt(10))
            replies = [call.kwargs for call in web.chat_postMessage.call_args_list]
            for row, action in zip(replies, ("자료를 읽고", "확정 결정을 조회", "다음 행동을 정리"), strict=True):
                self.assertIn(action, row["text"])
                self.assertEqual(row["thread_ts"], root["event"]["ts"])
