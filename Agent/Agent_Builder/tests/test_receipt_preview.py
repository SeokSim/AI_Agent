from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from Agent.Agent_Builder.main import BuilderService, Store


class BuilderReceiptTests(unittest.TestCase):
    def test_receipt_describes_design_work_before_model_call(self):
        scope = {"team_id": "T1", "app_id": "A1", "user_id": "U1",
                 "bot_user_id": "U2", "channel_id": "C1"}
        root = "1700000000.000001"
        event = {"type": "message", "user": "U1", "channel": "C1", "thread_ts": root,
                 "ts": "1700000000.000002", "text": "업무 요청을 정리할 에이전트를 설계해 주세요."}
        payload = {"type": "event_callback", "api_app_id": "A1", "team_id": "T1",
                   "event_id": "Ev2", "event": event}
        with TemporaryDirectory() as folder:
            store = Store(Path(folder) / "state.sqlite3")
            model = Mock()
            service = BuilderService(store, None, None, scope, model)
            self.assertTrue(service.receive(payload))
            self.assertFalse(service.receive(payload))
            notice = store.next_post(0)
            self.assertEqual((notice["channel"], notice["thread"]), ("C1", root))
            self.assertTrue(notice["body"].startswith("[접수]"))
            self.assertIn("p1700000000000002", notice["body"])
            self.assertIn("요청을 확인했습니다.", notice["body"])
            self.assertIn("설계 기준", notice["body"])
            self.assertIsNone(store.next_post(0))
            model.assert_not_called()
