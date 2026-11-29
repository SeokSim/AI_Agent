import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from Agent.Project_Lead.codex_model import CodexLead
from Agent.Project_Lead.slack_runtime import Service
from Agent.Project_Lead.storage import Store
from Agent.Project_Lead.tests.test_project_lead import SCOPE, message


class ConversationNextStepTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(Path(directory.name) / "state.sqlite3")
        store.bind(SCOPE)
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ts": "1900000099.000001"}
        self.model = Mock()
        self.service = Service(store, self.web, SCOPE, self.model)

    def drain(self):
        while self.service.post_next(100):
            pass

    def test_only_changed_decisions_are_shown_before_the_final_input_condition(self):
        first = message(1, "목요일까지 A를 준비하기로 했어")
        updated = message(2, "자료 한 건을 추가해", first)
        lookup = message(3, "진행상황", first)
        original = "목요일까지 A를 준비"
        additional = "참고 자료 한 건 추가"
        condition = "자료 제목을 알려 주시면 두 자료에서 같은 지표를 비교하겠습니다."
        self.model.ask.side_effect = [
            {"reply": "일정을 반영했습니다.", "confirmed_decisions": [original], "next_input": ""},
            {"reply": "비교 범위를 넓혔습니다.", "confirmed_decisions": [original, additional],
             "next_input": condition},
        ]
        for payload in (first, updated, lookup):
            self.assertTrue(self.service.receive(payload))
            self.assertTrue(self.service.process_next())
            self.drain()
        first_answer, update, status = [call.kwargs["text"] for call in self.web.chat_postMessage.call_args_list]
        self.assertTrue(first_answer.endswith("이번 답변에 대해 보내실 내용은 없습니다."))
        self.assertIn(additional, update)
        self.assertNotIn(original, update)
        self.assertEqual(update.splitlines()[-1], "다음 단계 : " + condition)
        self.assertIn(original, status)
        self.assertIn(additional, status)
        self.assertTrue(status.endswith("답장은 필요 없습니다."))

    def test_planning_receives_only_the_actual_connection_state_for_its_thread(self):
        root = message(1, "누가 들어왔어?")
        meetings = Mock()
        meetings.receive.return_value = meetings.process.return_value = False
        observed = {"project": "여름 행사", "joined_roles": ["Project_Coach"],
                    "approved_roles": ["Project_Coach", "Application_Writer"],
                    "waiting": {"Application_Writer": "초대 대기"}, "project_channel": "https://example.org/channel"}
        meetings.conversation_context.return_value = observed
        self.service.meetings = meetings
        self.model.ask.return_value = {"reply": "코치가 참여했습니다.", "confirmed_decisions": [], "next_input": ""}
        self.assertTrue(self.service.receive(root))
        self.assertTrue(self.service.process_next())
        meetings.conversation_context.assert_called_once_with(root["event"]["ts"])
        self.assertEqual(self.model.ask.call_args.kwargs, {"project_state": observed})

    def test_line_wrap_in_next_input_preserves_the_action_in_one_line(self):
        adapter = CodexLead(executable="codex-test")
        response = {"reply": "두 기준을 비교했습니다.", "confirmed_decisions": [],
                    "next_input": "마감일을 알려 주시면\n가능한 범위를 정리합니다."}
        with patch.object(adapter, "complete", return_value=response):
            result = adapter.ask("어떤 기준이 좋을까?", [], [])
        self.assertEqual(result["next_input"], "마감일을 알려 주시면 가능한 범위를 정리합니다.")
