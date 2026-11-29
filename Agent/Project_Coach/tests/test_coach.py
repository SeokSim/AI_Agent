import csv
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from slack_sdk.errors import SlackApiError
from slack_sdk.web import SlackResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from Agent.Position_Analyst.evidence import collect
from Agent.Project_Coach.codex_model import CodexCoach
from Agent.Project_Coach.slack_runtime import Service, connect, verified_scope
from Agent.Project_Coach.storage import Store


SCOPE = {"app_id": "AC1", "team_id": "TC1", "channel_id": "CC1", "user_id": "UC1",
         "bot_user_id": "UB1", "bot_id": "BC1"}
ROOT = "1700000000.000001"
OTHER = "1700000000.000020"
FIXTURES = Path(__file__).with_name("fixtures")
AGENT_ROOT = FIXTURES.parents[2]


def event(index, text="", thread=None, files=(), subtype=None):
    return {
        "type": "event_callback", "event_id": f"Ev{index}", "team_id": "TC1", "api_app_id": "AC1",
        "event": {"type": "message", "ts": f"1700000000.{index:06}", "thread_ts": thread, "text": text,
                  "channel": "CC1", "user": "UC1", "files": [{"id": file_id} for file_id in files],
                  "subtype": subtype},
    }


def answer(project, reply="가상 응답"):
    return {"reply": reply, "checkpoint": {"stage": "착수", "goal": "검증", "constraints": "4시간",
            "selected_project": project, "verified": [{"finding": "규칙 정의", "source": "초안 1항"}],
            "open_items": ["재실행"], "next_action": "출력 기록"}}


class CoachEntrypointTest(unittest.TestCase):
    def test_coaching_prompt_starts_with_local_operations(self):
        with tempfile.TemporaryDirectory() as directory:
            coach = CodexCoach(Path(directory), "mock-codex.exe")
            response = answer("합성 CSV 검증")
            event = {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(response)}}
            with patch.object(coach, "run", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(event))) as run:
                self.assertEqual(coach.ask("가상 목표", [], [], {}), response)
            guide = (AGENT_ROOT / "Project_Coach" / "OPERATIONS.md").read_text(encoding="utf-8")
            self.assertTrue(run.call_args.args[2].startswith(guide + "\n"))
            self.assertIn("가상 목표", run.call_args.args[2])

    def test_standalone_status_reads_existing_database_from_another_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            isolated = Path(directory)
            files = {
                "Common": ("slack_settings.py", "slack_reply.py", "slack_receipts.py"),
                "Project_Coach": ("main.py", "slack_runtime.py", "codex_model.py", "storage.py"),
                "Position_Analyst": ("slack_runtime.py", "codex_model.py", "storage.py", "evidence.py"),
            }
            for role, names in files.items():
                target = isolated / "Agent" / role
                target.mkdir(parents=True)
                for name in names:
                    shutil.copyfile(AGENT_ROOT / role / name, target / name)
            coach = isolated / "Agent" / "Project_Coach"
            runtime = coach / ".runtime"
            runtime.mkdir()
            store = Store(runtime / "slack.sqlite3")
            store.accept({"ts": ROOT, "event_id": "Ev1", "thread": ROOT, "kind": "coach",
                          "text": "Stored request", "files": []})
            elsewhere = isolated / "elsewhere"
            elsewhere.mkdir()
            result = subprocess.run([sys.executable, "-X", "utf8", str(coach / "main.py"), "status"],
                                    cwd=elsewhere, capture_output=True, encoding="utf-8", timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["requests"], {"queued": 1})


class CoachSlackTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = Path(directory.name)
        self.store = Store(self.runtime / "slack.sqlite3")
        self.client = Mock()
        self.client.chat_postMessage.return_value = {"ts": "1700000001.000000"}
        self.coach = Mock()
        self.coach.ask.return_value = answer("합성 CSV 검증")
        self.service = self.new_service()

    def new_service(self):
        self.store = Store(self.runtime / "slack.sqlite3")
        return Service(self.store, self.client, "xoxb-test", SCOPE, self.coach)

    def test_coaching_controls_confirm_distinct_actions_even_while_waiting(self):
        from Agent.Common.slack_receipts import SlackReceipts

        receipts = self.service.receipts = SlackReceipts(self.runtime, self.client, SCOPE)
        for seq, request in enumerate(("기획해 줘", "보류", "재개", "진행상황"), 1):
            payload = event(seq, request, ROOT)
            self.assertTrue(self.service.receive(payload))
            self.assertFalse(self.service.receive(payload))
        while receipts.post_next():
            pass
        messages = [call.kwargs for call in self.client.chat_postMessage.call_args_list]
        self.assertEqual([m["thread_ts"] for m in messages], [ROOT] * 4)
        for msg, action in zip(messages, ("코칭 단계를 정리", "보류하고", "재개하고", "다음 행동을 확인"), strict=True):
            self.assertIn(action, msg["text"])
        self.coach.ask.assert_not_called()

    def test_configured_bot_user_must_match_auth(self):
        self.client.auth_test.return_value = {"team_id": "TC1", "user_id": "UB1", "bot_id": "BC1"}
        self.client.bots_info.return_value = {"bot": {"app_id": "AC1", "user_id": "UB1"}}
        self.client.conversations_info.return_value = {"channel": {"name": "project-coach", "is_private": True}}
        self.client.conversations_members.return_value = {"members": ["UB1", "UC1"]}
        with self.assertRaisesRegex(ValueError, "봇 사용자 ID"):
            verified_scope(self.client, {**SCOPE, "bot_user_id": "UOTHER"})
        self.client.bots_info.assert_not_called()
        self.assertEqual(verified_scope(self.client, SCOPE), SCOPE)

    def test_thread_isolation_and_duplicate_message(self):
        first = event(1, "<@UB1> 첫 안건")
        self.assertTrue(self.service.receive(first))
        self.assertFalse(self.service.receive(first))
        self.assertFalse(self.service.receive({**first, "event_id": "Evduplicate"}))
        self.service.process_next()
        self.service.receive(event(20, "독립 안건"))
        self.coach.ask.return_value = answer("독립 과제")
        self.service.process_next()
        self.assertEqual(self.coach.ask.call_args.args[2:], ([], {}))
        self.service = self.new_service()
        self.service.receive(event(21, "멘션 없이 이어하기", ROOT))
        self.service.process_next()
        text, _, history, state = self.coach.ask.call_args.args
        self.assertEqual(text, "멘션 없이 이어하기")
        self.assertEqual(state["selected_project"], "합성 CSV 검증")
        self.assertEqual([turn["text"] for turn in history], ["첫 안건"])
        self.service.post_next(10)
        self.service.post_next(10)
        self.assertEqual([call.kwargs["thread_ts"] for call in self.client.chat_postMessage.call_args_list],
                         [ROOT, OTHER])

    def test_pause_persists_and_file_reply_is_processed_once_after_resume(self):
        self.service.receive(event(1, "CSV 선택"))
        self.service.process_next()
        self.service.receive(event(2, "보류", ROOT))
        self.service.process_next()
        self.service = self.new_service()
        payload = event(3, "", ROOT, ["FC1"], "file_share")
        self.assertTrue(self.service.receive(payload))
        self.service.process_next()
        self.assertEqual(self.coach.ask.call_count, 1)
        self.assertEqual(self.store.report()["requests"]["deferred"], 1)
        self.service.receive(event(5, "재개", ROOT))
        self.service.process_next()
        self.service = self.new_service()
        self.assertFalse(self.service.receive(payload))
        self.client.files_info.return_value = {"file": {"name": "qa_result.txt",
                                                       "url_private_download": "https://files.slack.com/fake"}}
        result = (FIXTURES / "qa_result.txt").read_bytes()
        with patch("Agent.Position_Analyst.evidence.fetch", return_value=(result, "text/plain", "utf-8")) as fetch:
            self.assertTrue(self.service.process_next())
            self.assertFalse(self.service.process_next())
        fetch.assert_called_once_with("https://files.slack.com/fake", "xoxb-test")
        self.assertEqual(self.coach.ask.call_count, 2)
        self.assertIn("R-02,FAIL", self.coach.ask.call_args.args[1][0]["text"])
        self.assertEqual(self.coach.ask.call_args.args[3]["selected_project"], "합성 CSV 검증")
        self.assertFalse(self.store.report()["threads"][0]["paused"])
        while self.service.post_next(10):
            pass
        self.assertEqual(self.client.chat_postMessage.call_count, 5)

    def test_reply_before_root_and_invalid_scope(self):
        self.assertTrue(self.service.receive(event(2, "뒤늦은 루트의 답글", ROOT)))
        self.assertFalse(self.service.process_next())
        self.assertEqual(self.store.report()["waiting_for_root"], 1)
        for key in ("team_id", "api_app_id"):
            self.assertFalse(self.service.receive({**event(1, "다른 범위"), key: "wrong"}))
        for key in ("channel", "user", "bot_id"):
            foreign = event(1, "다른 범위")
            foreign["event"][key] = "WRONG"
            self.assertFalse(self.service.receive(foreign))
        self.assertTrue(self.service.receive(event(1, "루트")))
        self.service.process_next()
        self.service.process_next()
        self.assertEqual([call.args[0] for call in self.coach.ask.call_args_list],
                         ["루트", "뒤늦은 루트의 답글"])

    def test_socket_acks_after_persist_and_deduplicates_restart(self):
        payload = event(1, "접수 확인")
        envelope = SimpleNamespace(type="events_api", payload=payload, envelope_id="E-test")
        socket = Mock()
        socket.socket_mode_request_listeners = []
        hello, valid = threading.Event(), threading.Event()

        def startup():
            hello.set()
            valid.set()
            socket.socket_mode_request_listeners[0](socket, envelope)
            (self.runtime / "stop").touch()

        def verify_ack(response):
            self.assertEqual(response.envelope_id, "E-test")
            self.assertEqual(self.store.report()["requests"], {"queued": 1})

        socket.connect.side_effect = startup
        socket.send_socket_mode_response.side_effect = verify_ack
        with patch("Agent.Project_Coach.slack_runtime.socket_client", return_value=(socket, hello, valid)):
            connect(self.service, "xapp-test", self.runtime, listening=True)
        socket.send_socket_mode_response.assert_called_once()
        self.service = self.new_service()
        self.assertFalse(self.service.receive(payload))
        self.assertTrue(self.service.process_next())
        self.assertEqual(self.coach.ask.call_count, 1)

    def test_shared_socket_dispatches_room_mention_to_the_running_role(self):
        payload = event(1, "<@UB1> 이 기준에 대해 어떻게 생각해?")
        payload["event"].update(type="app_mention", channel="CMEETING")
        envelope = SimpleNamespace(type="events_api", payload=payload, envelope_id="E-room")
        socket = Mock(socket_mode_request_listeners=[])
        hello, valid = threading.Event(), threading.Event()

        def startup():
            hello.set()
            valid.set()
            socket.socket_mode_request_listeners[0](socket, envelope)

        def replied():
            (self.runtime / "stop").touch()
            return True

        socket.connect.side_effect = startup
        with (patch("Agent.Project_Coach.slack_runtime.socket_client", return_value=(socket, hello, valid)),
              patch("Agent.Common.mention_meeting.MentionMeeting") as receiver,
              patch.object(self.service, "receive") as ordinary):
            receiver.return_value.accept.return_value = True
            receiver.return_value.process_next.side_effect = replied
            connect(self.service, "xapp-test", self.runtime, listening=True, role="Policy_Manager",
                    executable="configured-codex")
        self.assertEqual(receiver.call_args.args, ("Policy_Manager", self.runtime, self.client, SCOPE))
        self.assertEqual(receiver.call_args.kwargs["executable"], "configured-codex")
        self.assertIsNotNone(receiver.call_args.kwargs["receipts"])
        receiver.return_value.accept.assert_called_once_with(payload)
        receiver.return_value.process_next.assert_called_once()
        ordinary.assert_not_called()
        socket.send_socket_mode_response.assert_called_once()

    def test_outbox_recovery_blocks_only_uncertain_thread(self):
        self.service.receive(event(1, "첫 안건"))
        self.coach.ask.return_value = answer("첫 과제", "a" * 4000)
        self.service.process_next()
        sending = self.store.next_post(10)
        self.service = self.new_service()
        self.store.recover()
        self.assertIsNone(self.store.next_post(10))
        self.service.receive(event(20, "다른 안건"))
        self.coach.ask.return_value = answer("다른 과제")
        self.service.process_next()
        self.service.post_next(10)
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["thread_ts"], OTHER)
        self.assertEqual(self.store.report()["delivery_issues"][0]["state"], "unknown")
        self.store.resolve(sending["id"], "1700000001.111111")
        self.service.post_next(10)
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["thread_ts"], ROOT)
        self.assertEqual(self.client.chat_postMessage.call_count, 2)

    def test_rate_limit_retry_and_ambiguous_post_are_distinct(self):
        self.service.receive(event(1, "시작"))
        self.service.process_next()
        response = SlackResponse(client=None, http_verb="POST", api_url="https://slack.com/api/chat.postMessage",
                                 req_args={}, data={"ok": False, "error": "ratelimited"},
                                 headers={"Retry-After": "7"}, status_code=429)
        self.client.chat_postMessage.side_effect = SlackApiError("rate limited", response)
        self.assertTrue(self.service.post_next(100))
        self.assertFalse(self.service.post_next(106))
        self.client.chat_postMessage.side_effect = TimeoutError("lost response")
        self.assertTrue(self.service.post_next(107))
        self.assertFalse(self.service.post_next(200))
        self.assertEqual(self.store.report()["delivery_issues"][0]["state"], "unknown")

    def test_mock_download_with_real_text_parsers(self):
        docx = io.BytesIO()
        with zipfile.ZipFile(docx, "w") as archive:
            archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                             'wordprocessingml/2006/main"><w:p><w:r><w:t>QA checklist</w:t>'
                             '</w:r></w:p></w:document>')
        writer = PdfWriter()
        page = writer.add_blank_page(width=200, height=200)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 30 70 Td (QA checklist) Tj ET")
        page[NameObject("/Contents")] = stream
        pdf = io.BytesIO()
        writer.write(pdf)
        formats = (
            ("qa_draft.md", (FIXTURES / "qa_draft.md").read_bytes(), "R-02"),
            ("qa_result.txt", (FIXTURES / "qa_result.txt").read_bytes(), "SUMMARY pass=2 fail=1"),
            ("results.csv", "판정,사유\nFAIL,금지".encode("cp949"), "FAIL,금지"),
            ("result.docx", docx.getvalue(), "[문단 1] QA checklist"),
            ("result.pdf", pdf.getvalue(), "[쪽 1]\nQA checklist"),
        )
        for name, data, expected in formats:
            with self.subTest(name=name), patch("Agent.Position_Analyst.evidence.fetch", return_value=(data, "text/plain", None)):
                self.client.files_info.return_value = {"file": {"name": name, "url_private": "https://files.slack.com/test"}}
                extracted = collect("", ["FTEST"], self.client, "xoxb-test")[0]
                self.assertEqual(extracted["source"], name)
                self.assertIn(expected, extracted["text"])

    def test_final_fixture_matches_one_actual_csv_validation(self):
        fixture = (FIXTURES / "qa_result.txt").read_text(encoding="utf-8")
        input_lines = fixture.split("사용한 합성 입력 sample.csv\n", 1)[1].split("\n\n", 1)[0]
        reader = csv.DictReader(io.StringIO(input_lines))
        self.assertEqual(reader.fieldnames, ["case_id", "status"])
        actual = [f"{row['case_id']},FAIL,forbidden status: blocked" if row["status"] == "blocked"
                  else f"{row['case_id']},PASS," for row in reader]
        failures = sum(",FAIL," in row for row in actual)
        actual.append(f"SUMMARY pass={len(actual) - failures} fail={failures}")
        saved = fixture.split("출력 열: case_id,actual,reason\n", 1)[1].split("\n\n", 1)[0]
        self.assertEqual("\n".join(actual), saved)


if __name__ == "__main__":
    unittest.main()
