import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


WORKSPACE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(WORKSPACE))
from Agent.Common.workspace_tools import WorkspaceTools
from Agent.Project_Lead import slack_runtime as lead
from Agent.Project_Lead.storage import Store
from Agent.Project_Lead.tests.test_project_lead import SCOPE, message


class LeadToolReadThreadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "state.sqlite3"
        self.web = Mock()
        self.web.chat_postMessage.return_value = {"ts": "1900000099.000001"}
        self.model = Mock()
        self.reopen()

    def reopen(self):
        self.store = Store(self.database)
        self.store.bind(SCOPE)
        self.store.recover()
        self.service = lead.Service(self.store, self.web, SCOPE, self.model)

    def drain(self):
        while self.service.post_next(100):
            pass

    def test_socket_routes_read_before_ordinary_thread_replies(self):
        root = message(1, "도구 읽기 회의 자료에서 후보 색상을 찾아 줘")
        followup = message(2, "그중 첫 번째가 뭐였어?", root)
        socket = Mock(socket_mode_request_listeners=[])
        stop = self.database.parent / "stop"

        def deliver():
            listener, = socket.socket_mode_request_listeners
            for event in (followup, root, root):
                listener(socket, SimpleNamespace(type="events_api", payload=event,
                                                 envelope_id=event["event_id"]))
            stop.touch()

        socket.connect.side_effect = deliver
        outside_meeting = Mock()
        outside_meeting.accept.return_value = False
        with patch("Agent.Project_Coach.slack_runtime.socket_client", return_value=(socket, Mock(), Mock())), \
                patch("Agent.Common.mention_meeting.MentionMeeting", return_value=outside_meeting), \
                patch("Agent.Common.workspace_tools.run_codex", return_value="첫 후보는 청록입니다.") as read:
            lead.connect(self.service, None, self.database.parent, listening=True, role="Project_Lead")
            self.assertEqual(socket.send_socket_mode_response.call_count, 3)
            self.model.ask.return_value = {"reply": "청록입니다.", "confirmed_decisions": []}
            self.assertTrue(self.service.process_next())
            self.assertTrue(self.service.process_next())
            self.assertFalse(self.service.process_next())
            read.assert_called_once()
            self.model.ask.assert_called_once()
            _, history, decisions = self.model.ask.call_args.args
            self.assertIn("후보 색상", history[0]["text"])
            self.assertIn("첫 후보는 청록입니다.", history[0]["reply"])
            self.assertEqual(decisions, [])

    def test_read_and_two_followups_acknowledged_and_answered_once_across_restart(self):
        root = message(11, "도구 읽기 첫 회의 자료의 순서를 알려 줘")
        first = message(12, "그 순서에서 첫 단계는?", root)
        second = message(13, "마지막 단계는?", root)
        separate = message(14, "별도 안건을 검토해 줘")
        root_answer = "첫 단계는 취합, 마지막 단계는 검토입니다."
        self.model.ask.side_effect = [
            {"reply": "취합입니다.", "confirmed_decisions": []},
            {"reply": "검토입니다.", "confirmed_decisions": []},
            {"reply": "별도 안건을 검토합니다.", "confirmed_decisions": []},
        ]

        def workspace():
            return WorkspaceTools("Project_Lead", self.database.parent, self.web, SCOPE,
                                  read_handler=self.service.receive_conversation)

        def receive(tool, event):
            return tool.accept(event) or self.service.receive(event)

        with patch("Agent.Common.workspace_tools.run_codex", return_value=root_answer) as read:
            tool = workspace()
            for event in (root, first):
                self.assertTrue(receive(tool, event))
                receive(tool, {**event, "event_id": "EvRedelivered" + event["event_id"]})
            self.assertFalse(tool.process_next())
            self.assertTrue(self.service.process_next())
            self.reopen()
            tool = workspace()
            for event in (root, first, second, second, separate):
                receive(tool, event)
            while self.service.post_receipt(100):
                pass
            self.drain()
            for _ in (first, second, separate):
                self.assertTrue(self.service.process_next())
                self.drain()
            self.reopen()
            for event in (root, first, second):
                receive(workspace(), event)
            self.assertFalse(self.service.post_receipt(100))
            self.assertFalse(self.service.post_next(100))
            self.assertFalse(self.service.process_next())
            read.assert_called_once()

        first_call, second_call, other_call = self.model.ask.call_args_list
        self.assertEqual(first_call.args[0], first["event"]["text"])
        self.assertEqual(second_call.args[0], second["event"]["text"])
        self.assertEqual([(t["text"], t["reply"].splitlines()[0]) for t in first_call.args[1]],
                         [(root["event"]["text"], root_answer)])
        self.assertEqual([t["reply"].splitlines()[0] for t in second_call.args[1]], [root_answer, "취합입니다."])
        self.assertEqual(other_call.args[1:], ([], []))
        replies = [call.kwargs["text"] for call in self.web.chat_postMessage.call_args_list
                   if call.kwargs["thread_ts"] == root["event"]["ts"]]
        receipts = [text for text in replies if text.startswith("[접수]")]
        self.assertEqual(len(receipts), 3)
        self.assertCountEqual([text.splitlines()[0] for text in replies if text not in receipts],
                              [root_answer, "취합입니다.", "검토입니다."])

    def test_uncertain_receipt_does_not_block_or_repeat_final_answer(self):
        root = message(1, "도구 읽기 합성 심사 기준을 확인해 줘")
        tool = WorkspaceTools("Project_Lead", self.database.parent, self.web, SCOPE,
                              read_handler=self.service.receive_conversation)
        for change in ({"user": "UOTHER"}, {"channel": "COTHER"}, {"bot_id": "BBOT"}):
            unauthorized = {**root, "event": {**root["event"], **change}}
            self.assertFalse(tool.accept(unauthorized))
        self.assertFalse(self.service.post_receipt(100))
        self.assertTrue(tool.accept(root))
        self.web.chat_postMessage.side_effect = TimeoutError("response lost")
        self.assertTrue(self.service.post_receipt(100))
        self.reopen()
        self.web.chat_postMessage.side_effect = None
        self.assertFalse(self.service.post_receipt(101))
        with patch("Agent.Common.workspace_tools.run_codex", side_effect=OSError("offline")) as read:
            self.assertTrue(self.service.process_next())
            read.assert_called_once()
        self.drain()
        receipt, final = [call.kwargs for call in self.web.chat_postMessage.call_args_list]
        self.assertIn("[접수]", receipt["text"])
        self.assertNotIn("[접수]", final["text"])
        self.assertIn("못", final["text"])
        self.assertEqual(root["event"]["ts"], final["thread_ts"])
        self.model.ask.assert_not_called()

    def test_read_ends_with_the_actual_next_step_and_keeps_existing_question_once(self):
        for index, (raw, expected) in enumerate((
            ("문항 세 개를 확인했습니다.", "더 확인할 대목이 있으면"),
            ("로컬 Codex에서 연결 도구를 조회하지 못했습니다.", "자료 접근과 도구 연결을 확인한 뒤"),
            ("Windows 작업자에 Codex CLI가 필요합니다.", "Codex CLI를 복구한 뒤"),
            ("가격과 기간 중 어느 쪽을 비교할까요?", None),
            ("본문에서 날짜를 찾지 못했습니다.\n\n다음 단계 : 제목을 주시면 같은 달의 다른 문서를 조회합니다.", None),
        ), start=1):
            with self.subTest(raw=raw):
                root = message(index, "도구 읽기 회의 자료를 확인해 줘")
                self.assertTrue(self.service.receive(root))
                with patch("Agent.Common.workspace_tools.run_codex", return_value=raw):
                    self.assertTrue(self.service.process_next())
                self.drain()
                reply = self.web.chat_postMessage.call_args.kwargs["text"]
                if expected is None:
                    self.assertEqual(reply, raw)
                else:
                    self.assertIn(expected, reply.splitlines()[-1])
                    self.assertTrue(reply.startswith(raw + "\n"))

    def test_followup_receipt_arrives_while_first_model_call_is_busy(self):
        root = message(1, "합성 일정 검토")
        followup = message(2, "검토할 범위를 반으로 줄여 줘", root)
        followup_ack = threading.Event()
        source_post = "p" + followup["event"]["ts"].replace(".", "")

        def post(**fields):
            if fields["text"].startswith("[접수]") and source_post in fields["text"]:
                followup_ack.set()
            return {"ts": "1900000099.000001"}

        def answer(*_):
            self.service.receive(followup)
            self.service.receive(followup)
            reply = "첫 답변" if followup_ack.wait(8) else "후속 접수가 지연됐습니다."
            return {"reply": reply, "confirmed_decisions": []}

        self.web.chat_postMessage.side_effect = post
        self.model.ask.side_effect = answer
        self.assertTrue(self.service.receive(root))
        with self.service.deliver_receipts():
            self.assertTrue(self.service.process_next())
        self.drain()
        replies = [call.kwargs["text"] for call in self.web.chat_postMessage.call_args_list]
        self.assertEqual(replies[-1].splitlines()[0], "첫 답변")
        self.assertEqual(sum(source_post in text for text in replies), 1)

    def test_uncertain_final_delivery_is_reported_on_affected_followup_receipt_only(self):
        root = message(1, "행사 날짜를 비교해 줘")
        followup = message(2, "예산도 확인해 줘", root)
        separate = message(3, "다른 안건을 검토해 줘")
        self.model.ask.return_value = {"reply": "금요일을 추천합니다.", "confirmed_decisions": []}
        self.assertTrue(self.service.receive(root))
        self.assertTrue(self.service.post_receipt(100))
        self.assertTrue(self.service.process_next())
        self.web.chat_postMessage.side_effect = TimeoutError("response lost")
        self.assertTrue(self.service.post_next(100))
        self.web.chat_postMessage.side_effect = None
        self.web.chat_postMessage.reset_mock()

        self.reopen()
        self.assertTrue(self.service.receive(followup))
        self.assertFalse(self.service.receive(followup))
        self.assertTrue(self.service.receive(separate))
        for _ in (followup, separate):
            self.assertTrue(self.service.post_receipt(101))
        self.assertFalse(self.service.post_receipt(101))
        blocked, unaffected = [call.kwargs for call in self.web.chat_postMessage.call_args_list]
        self.assertEqual(blocked["thread_ts"], root["event"]["ts"])
        self.assertIn("[접수]", blocked["text"])
        self.assertIn("앞선 답글의 게시 여부", blocked["text"])
        self.assertEqual(unaffected["thread_ts"], separate["event"]["ts"])
        self.assertIn("[접수]", unaffected["text"])
        self.assertIn("결과를 이 스레드에 남기겠습니다.", unaffected["text"])
        self.assertNotIn("앞선 답글", unaffected["text"])

    def test_previously_sent_workspace_read_is_not_executed_again_on_redelivery(self):
        root = message(1, "도구 읽기 기존 회의 자료")
        old = WorkspaceTools("Project_Lead", self.database.parent, self.web, SCOPE)
        self.assertTrue(old.accept(root))
        with patch("Agent.Common.workspace_tools.run_codex", return_value="기존 조회 결과") as read:
            self.assertTrue(old.process_next())
            self.assertTrue(old.process_next())
            current = WorkspaceTools("Project_Lead", self.database.parent, self.web, SCOPE,
                                     read_handler=self.service.receive_conversation)
            self.assertTrue(current.accept(root))
            self.assertFalse(current.process_next())
            self.assertFalse(self.service.process_next())
            self.assertFalse(self.service.post_receipt(100))
            self.assertFalse(self.service.post_next(100))
            read.assert_called_once()
        self.web.chat_postMessage.assert_called_once()

    def test_long_read_keeps_its_closing_question_and_previous_user_decision(self):
        first = message(1, "A만 진행하기로 확정했어")
        read = message(2, "도구 읽기 나머지 자료를 확인해 줘", first)
        followup = message(3, "첫 번째 선택지를 쓰자", first)
        confirmed = ["A만 진행"]
        tool = WorkspaceTools("Project_Lead", self.database.parent, self.web, SCOPE,
                              read_handler=self.service.receive_conversation)
        self.model.ask.return_value = {"reply": "A로 기록합니다.", "confirmed_decisions": confirmed}
        self.assertTrue(self.service.receive(first))
        self.assertTrue(self.service.process_next())
        source = "조사 전 확인 사항\n" + ("자료의 내용입니다. " * 700) + "\n날짜와 가격 중 어느 쪽을 먼저 볼까요?"
        with patch("Agent.Common.workspace_tools.run_codex", return_value=source):
            self.assertTrue(tool.accept(read))
            self.assertTrue(self.service.process_next())
        self.assertTrue(self.service.receive(followup))
        self.assertTrue(self.service.process_next())
        _, history, decisions = self.model.ask.call_args.args
        self.assertEqual(decisions, confirmed)
        self.assertIn("조사 전 확인 사항", history[-1]["reply"])
        self.assertIn("날짜와 가격 중 어느 쪽을 먼저 볼까요?", history[-1]["reply"])
