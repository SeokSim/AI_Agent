import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from Agent.Common.publish_code_change import publish
from Agent.Common.slack_reply import slack_reply, title_link
from Agent.Common.workspace_tools import (APPS, UNCERTAIN, WorkspaceTools, codex_args, managed_sheet_write_notice,
                                          meeting_writing_guide, run_codex)


class WorkspaceToolsTests(unittest.TestCase):
    def setUp(self):
        runtime = tempfile.TemporaryDirectory()
        self.addCleanup(runtime.cleanup)
        self.runtime = Path(runtime.name)
        self.scope = {"team_id": "T1", "app_id": "A1", "channel_id": "C1", "user_id": "U1", "bot_user_id": "UB"}
        self.client = Mock(token="fixture")
        self.client.chat_postMessage.return_value = {"ts": "1000000000.001002"}
        self.worker = WorkspaceTools("Project_Lead", self.runtime, self.client, self.scope)

    def payload(self, text, **changes):
        return {"type": "event_callback", "team_id": "T1", "api_app_id": "A1",
                "event": {"type": "message", "user": "U1", "channel": "C1",
                          "ts": "1000000000.001000", "text": text, **changes}}

    def test_only_designated_user_channel_dispatch_and_unique_attachment(self):
        invalid = self.payload("자료 읽기", user="U2")
        self.assertFalse(self.worker.accept(invalid))
        self.assertFalse(self.worker.accept(self.payload("자료 읽기", channel="C2")))
        self.assertFalse(self.worker.accept({**self.payload("자료 읽기"), "api_app_id": "A2"}))
        self.assertFalse(self.worker.accept(self.payload("자료 읽기", bot_id="B1")))
        self.assertFalse(self.worker.accept(self.payload("일반 역할 요청")))
        request = self.payload("<@UB> 자료 읽기", subtype="file_share",
                               files=[{"id": "F1"}, {"id": "F1"}, {"id": "outside"}])
        self.assertTrue(self.worker.accept(request))
        self.assertTrue(self.worker.accept(request))
        with patch("Agent.Common.workspace_tools.collect", return_value=[{"source": "test.txt", "text": "fixture"}]) as read:
            self.assertTrue(self.worker.process_next())
            self.assertTrue(self.worker.process_next())
            self.assertFalse(self.worker.process_next())
            read.assert_called_once_with("", ["F1"], self.client, "fixture")
        self.client.chat_postMessage.assert_called_once()
        self.assertIn("fixture", self.client.chat_postMessage.call_args.kwargs["text"])

    def test_write_interruption_does_not_replay_external_action(self):
        request = self.payload("도구 쓰기 노션 초안 생성", thread_ts="1000000000.000001")
        self.assertTrue(self.worker.accept(request))
        with patch("Agent.Common.workspace_tools.run_codex", side_effect=KeyboardInterrupt) as execute:
            with self.assertRaises(KeyboardInterrupt):
                self.worker.process_next()
            execute.assert_called_once_with("Project_Lead", "노션 초안 생성", [], True)
        worker = WorkspaceTools("Project_Lead", self.runtime, self.client, self.scope)
        self.assertTrue(worker.process_next())
        self.assertFalse(worker.process_next())
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["text"], UNCERTAIN)
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["thread_ts"], "1000000000.000001")

    def test_read_does_not_enable_write_and_other_connectors(self):
        clauses = codex_args(False)
        self.assertEqual(clauses[:2], ["-a", "never"])
        self.assertIn('approvals_reviewer="auto_review"', codex_args(True))
        self.assertIn("apps._default.enabled=false", clauses)
        self.assertIn("mcp_servers={}", clauses)
        for app_id, _, write_tools in APPS.values():
            app = next(clause for clause in clauses if clause.startswith(f"apps.{app_id}="))
            self.assertIn("enabled=true,default_tools_enabled=false", app)
            for tool in write_tools:
                self.assertNotIn(tool, app)

    def test_named_managed_sheet_id_never_starts_a_write_tool(self):
        project_sheet = "managed-project-sheet-001"
        for role, section, identifier in (
            ("Project_Manager", "google", project_sheet),
            ("Records_Coordinator", "records", "managed-records-sheet-001"),
        ):
            directory = self.runtime / role
            directory.mkdir()
            (directory / "settings.toml").write_text(f'[{section}]\nspreadsheet_id = "{identifier}"\n', encoding="utf-8")
        with patch("Agent.Common.workspace_tools.ROOT", self.runtime), patch("subprocess.run") as execute:
            url = f"https://docs.google.com/spreadsheets/d/{project_sheet}/edit#gid=0"
            self.assertIn("Project_Manager", run_codex("Project_Lead", f"{url}에서 행 수정", [], True))
            self.assertIn("Records_Coordinator", run_codex("Project_Manager", "managed-records-sheet-001에 쓰기", [], True))
            self.assertIsNone(managed_sheet_write_notice("https://docs.google.com/spreadsheets/d/other-sheet/edit"))
            self.assertIsNone(managed_sheet_write_notice("managed-project-sheet-001-extra"))
            execute.assert_not_called()

    def test_workspace_document_uses_common_guide_only_for_notion_writes(self):
        guide = meeting_writing_guide()
        self.assertIn("판단 근거", guide)
        self.assertNotIn("## 상설 채널에서 의견 나누기", guide)
        cases = [("노션에 회의 정리를 작성해 주세요.", True, True),
                 ("Notion에 회의 정리를 작성해 주세요.", True, True),
                 ("Notion 회의 기록을 조회해 주세요.", False, False),
                 ("Google Docs에 업무 문서를 작성해 주세요.", True, False)]
        with patch("Agent.Common.workspace_tools.shutil.which", return_value="codex.exe"), \
                patch("Agent.Common.workspace_tools.subprocess.run", return_value=Mock(returncode=0, stdout="")) as execute:
            for request, write, enabled in cases:
                with self.subTest(request=request):
                    run_codex("Project_Lead", request, [], write)
                    prompt = execute.call_args.kwargs["input"]
                    self.assertEqual(guide in prompt, enabled)
                    if enabled:
                        self.assertIn("사용자가 지정한 형식과 역할의 전용 서식", prompt)
                        self.assertIn("현재 요청의 저장 대상이 Notion이고", prompt)

    def test_conversation_reads_the_request_channel_and_thread(self):
        self.client.conversations_replies.return_value = {"messages": [{"ts": "older", "text": "evidence"}]}
        event = self.payload("대화 읽기", thread_ts="1000000000.000001")
        self.assertTrue(self.worker.accept(event))
        self.assertTrue(self.worker.process_next())
        self.assertTrue(self.worker.process_next())
        self.client.conversations_replies.assert_called_once_with(
            channel="C1", ts="1000000000.000001", latest="1000000000.001000", limit=10,
        )
        self.assertIn("evidence", self.client.chat_postMessage.call_args.kwargs["text"])

    def test_document_write_reply_has_clickable_title_and_preserves_original(self):
        url = "https://app.notion.com/p/example"
        reply = f"## 저장 완료\n결과 : [시험 테스트 정리 내용]({url})\n다음 단계 · 검토"
        self.assertTrue(self.worker.accept(self.payload("도구 쓰기 Notion")))
        with patch("Agent.Common.workspace_tools.run_codex", return_value=reply):
            self.assertTrue(self.worker.process_next())
        self.assertTrue(self.worker.process_next())
        sent = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(sent["text"], reply)
        elements = sent["blocks"][0]["elements"][0]["elements"]
        self.assertIn({"type": "link", "url": url, "text": "시험 테스트 정리 내용"}, elements)
        self.assertIn({"type": "text", "text": "다음 단계 :", "style": {"bold": True}}, elements)

    def test_meeting_format_leaves_options_and_mentions_in_original(self):
        url = "https://app.notion.com/p/example?a=1&b=2"
        source = f"회의 일정\n**목표 :** 검토\nA · 진행\nB · 보류\n사전 자료 · {title_link('운영 | 검토 <자료>', url)}\n<!here> <@U1>"
        payload = slack_reply(source)
        self.assertEqual(payload["text"], source)
        self.assertFalse(payload["mrkdwn"])
        elements = payload["blocks"][0]["elements"][0]["elements"]
        self.assertIn({"type": "text", "text": "목표 :", "style": {"bold": True}}, elements)
        self.assertIn({"type": "text", "text": "A :", "style": {"bold": True}}, elements)
        self.assertIn({"type": "link", "url": url, "text": "운영 | 검토 <자료>"}, elements)
        self.assertEqual(elements[-1], {"type": "text", "text": "<!here> <@U1>"})

    def test_long_draft_body_and_fenced_urls_are_preserved(self):
        draft = "가" * 3450 + "\n\n```\nhttps://example.com\n```"
        source = "**검토 메모**\n" + draft
        payload = slack_reply(source)
        self.assertEqual(payload["text"], source)
        elements = payload["blocks"][0]["elements"][0]["elements"]
        self.assertEqual("".join(part["text"] for part in elements), "검토 메모\n" + draft)
        self.assertTrue(all(part["type"] == "text" for part in elements))

    def test_code_notice_reconciles_an_uncertain_reply_without_reposting(self):
        channel = {"channel_id": "C1"}
        journal = self.runtime / "notice.sqlite3"
        payload = {"id": "Project_Lead-change", "role": "Project_Lead", "summary": "운영 안내",
                   "verification": "경로 확인", "paths": [{"kind": "A", "path": "Agent/Project_Lead/guide.md"}]}
        self.client.chat_postMessage.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            publish(self.client, journal, channel, "B1", payload, "version")
        sent = self.client.chat_postMessage.call_args.kwargs
        self.client.conversations_history.return_value = {"messages": [
            {"bot_id": "B2", "metadata": sent["metadata"], "ts": "1000000000.001001"},
            {"bot_id": "B1", "metadata": sent["metadata"], "ts": "1000000000.001002"}]}
        for _ in range(2):
            self.assertEqual(publish(self.client, journal, channel, "B1", payload, "version"), "1000000000.001002")
        self.client.chat_postMessage.assert_called_once()
        self.client.conversations_history.assert_called_once()
