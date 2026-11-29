import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import unquote
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import desktop_mcp
from evidence import SUMMARY, project_dir
from main import application, desktop_turn, load_google_path
from manager import Manager
from sheets import Sheets, TABS
from slack_archive import ArchiveError, FileRedirect, process_archive
from slack_runtime import ThreadReply, accept, answer_status_query
from storage import Store
from Agent.Common.slack_receipts import SlackReceipts

SETTINGS = {"team_id": "T01", "channel_id": "C01", "user_id": "U01"}


def result(mode, **overrides):
    return {"mode": mode, "reply": "", "ids": [], "paths": [], "name": "",
            "status": "", "original": "", "evidence": [], "change": "",
            "registration_missing": [], "edits": [], **overrides}


class Model:
    def __init__(self, test):
        self.test = test
        self.calls = []

    def ask(self, phase, payload, thread=None, images=()):
        self.calls.append((phase, payload, thread))
        request = payload["current_request"]
        if phase == "route":
            if "등록 시작" in request or "신규 등록" in request:
                return result("new"), None
            hits = [p["id"] for p in payload["index"] if p["name"] in request]
            if len(hits) > 1:
                return result("question", reply="프로젝트 이름을 선택해 주세요."), None
            return result("select", ids=hits), None
        thread = thread or str(uuid4())
        if request == "자료 없이 프로젝트 등록 시작":
            return result("reply", registration_missing=["name", "purpose", "role", "outcome"]), thread
        if payload["new_case"] and "신규 등록" in request:
            self.test.assertIn("접수 누락 감소", request)
            if "누락 3건에서 0건" not in request:
                return result("draft", name="접수 개선 테스트", registration_missing=["outcome"], edits=[
                    {"section": "본인 역할", "text": "[사용자 설명] 체크리스트를 직접 만들었다."},
                ]), thread
            return result("draft", name="접수 개선 테스트", edits=[
                {"section": "목적", "text": "[사용자 설명] 접수 누락 감소"},
                {"section": "본인 역할", "text": "[사용자 설명] 체크리스트를 직접 만들었다."},
                {"section": "확인된 결과", "text": "[사용자 설명] 누락 3건에서 0건으로 줄었다."},
            ]), thread
        if "배포기록.md" in request:
            key, = (key for key in payload["file_keys"] if key.endswith("::배포기록.md"))
            if not payload.get("materials"):
                return result("inspect", paths=[key]), thread
            self.test.assertIn("2026-11-20", payload["materials"][key])
            return result("draft", original=key, evidence=[key], change="운영 시작일 정정", edits=[
                {"section": "기간", "text": "[파일 확인] 운영 시작일은 2026-11-20이다."}
            ]), thread
        if "변경 근거 링크" in request:
            link = request.split()[-1]
            return result("draft", evidence=[link, "https://example.com/unprovided"], edits=[
                {"section": "기간", "text": "[사용자 설명] 운영 시작일은 2026-11-20이다."}
            ]), thread
        if "조회" in request:
            target, = payload["projects"]
            return result("reply", reply=target["name"]), thread
        if "원본 분석" in request:
            if not payload.get("materials"):
                return result("inspect", paths=payload["file_keys"]), thread
            read, = payload["materials"].values()
            return result("reply", reply=read), thread
        if request == "후속 답변":
            self.test.assertIsNotNone(self.calls[-1][2])
            self.test.assertEqual(payload["history"][-1]["user"], "자료 없이 프로젝트 등록 시작")
            return result("draft", name="테스트 프로젝트", edits=[
                {"section": "목적", "text": "[사용자 설명] 접수 누락을 줄였다."}
            ]), thread
        section, content = request.split("=")
        if section == "진행 상태":
            return result("draft", status=content), thread
        return result("draft", change=content, edits=[
            {"section": section.split()[-1], "text": f"[사용자 설명] {content}"}
        ]), thread


class MockSheets(Sheets):
    def __init__(self):
        self.data = {1: [TABS["프로젝트_목록"]], 2: [TABS["업데이트_이력"]]}
        self.markers = {}
        self.fail_before = False
        self.fail_after = False
        self.batches = 0
        self.read_ranges = []

    def tab_ids(self):
        return {"프로젝트_목록": 1, "업데이트_이력": 2}

    def rows(self, title):
        return self.data[self.tab_ids()[title]][1:]

    def request(self, method, path="", data=None, params=None):
        if self.fail_before:
            raise OSError("offline")
        if method == "GET" and path.startswith("/values/"):
            a1 = unquote(path.removeprefix("/values/"))
            self.read_ranges.append(a1)
            assert a1 == "'업데이트_이력'!A1:D1"
            return {"values": self.data[2][:1]}
        if path == "/developerMetadata:search":
            key = data["dataFilters"][0]["developerMetadataLookup"]["metadataValue"]
            return {"matchedDeveloperMetadata": [key] if key in self.markers.values() else []}
        assert path == ":batchUpdate"
        self.batches += 1
        metadata = data["requests"][0]["createDeveloperMetadata"]["developerMetadata"]
        assert metadata["metadataId"] not in self.markers
        self.markers[metadata["metadataId"]] = metadata["metadataValue"]
        for request in data["requests"][1:]:
            operation, change = next(iter(request.items()))
            row = [field["userEnteredValue"]["stringValue"] for field in change["rows"][0]["values"]]
            if operation == "updateCells":
                self.data[change["start"]["sheetId"]][change["start"]["rowIndex"]] = row
            else:
                self.data[change["sheetId"]].append(row)
        if self.fail_after:
            self.fail_after = False
            raise OSError("response lost after successful write")
        return {}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "Project").mkdir()
        self.db = self.root / "state.db"
        self.sheets = MockSheets()
        self.model = Model(self)
        self.restart()

    def restart(self):
        self.store = Store(self.db)
        self.manager = Manager(self.root, self.store, self.sheets, self.model)

    def folder(self, name):
        folder = self.root / "Project" / name
        folder.mkdir()
        return folder

    def event(self, ts, message, thread=None, **changes):
        event = {"type": "message", "channel": "C01", "user": "U01", "ts": ts, "text": message}
        if thread:
            event["thread_ts"] = thread
        event.update(changes)
        envelope = {"type": "event_callback", "team_id": "T01", "event": event}
        accepted = accept(self.store, SETTINGS, envelope, "BOT")
        row = self.store.event("slack:T01:C01:" + ts)
        parent_processed = not thread or thread == ts
        if thread and (parent := self.store.event("slack:T01:C01:" + thread)):
            parent_processed = parent["reply"] is not None
        return accepted, self.manager.process(row) if accepted and parent_processed else None

    def seed(self):
        self.event("1.1", "자료 없이 프로젝트 등록 시작")
        self.event("1.2", "후속 답변", "1.1")
        self.event("1.3", "이 방향으로 확정", "1.1")
        return self.root / "Project" / "테스트 프로젝트" / SUMMARY

    def test_running_model_and_mcp_info_follow_updated_operations(self):
        operations = self.root / "OPERATIONS.md"
        operations.write_text("초기 역할 지침", encoding="utf-8")
        settings = {"google": {"spreadsheet_id": ""}, "codex": {}}
        with (
            patch("main.HERE", self.root), patch("main.RUNTIME", self.root),
            patch("main.read_settings", return_value=settings), patch("main.load_google_path"),
            patch("main.LOG"), patch("main.RotatingFileHandler"),
        ):
            _, manager = application()
        codex = manager.model
        codex.binary = "fake-codex"
        response = json.dumps({"type": "item.completed", "item": {"type": "agent_message",
                              "text": json.dumps(result("reply"))}})
        with patch("codex_model.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=response)) as run:
            with patch.object(desktop_mcp, "HERE", self.root):
                codex.ask("route", {})
                self.assertIn(desktop_mcp.project_manager_info()["instructions"], run.call_args.kwargs["input"])
                current = "새 운영지침 · 사용자 확정 뒤 반영"
                operations.write_text(current + "\n\n## 기능별 검증 기록\n\n검증 기록 예시", encoding="utf-8")
                codex.ask("work", {}, "existing-test-thread")
                prompt = run.call_args.kwargs["input"]
                self.assertIn(current, desktop_mcp.project_manager_info()["instructions"])
                self.assertIn(current, prompt)
                self.assertNotIn("초기 역할 지침", prompt)
                self.assertNotIn("검증 기록 예시", prompt)

    def test_mcp_status_lists_unregistered_local_folders_before_db_exists(self):
        self.folder("신규 로컬 자료")
        self.folder("이미 등록된 자료")
        empty_runtime = self.root / "no-runtime"
        recorded = {"id": "PM-EXAMPLE", "name": "시트에 등록된 자료", "folder": "Project\\이미 등록된 자료"}
        with (
            patch.multiple(desktop_mcp, ROOT=self.root, RUNTIME=empty_runtime),
            patch.object(desktop_mcp, "read_settings", return_value={"google": {"spreadsheet_id": "example"}}),
            patch.object(desktop_mcp, "load_google_path"), patch.object(desktop_mcp, "Sheets") as sheets,
        ):
            sheets.return_value.index.return_value = [recorded]
            status = desktop_mcp.project_manager_status()
            self.assertEqual({(row["name"], row["id"]) for row in status["projects"]},
                             {("신규 로컬 자료", "미등록"), ("시트에 등록된 자료", "PM-EXAMPLE")})
        self.assertFalse(empty_runtime.exists())

    def test_desktop_and_slack_only_save_their_own_confirmed_drafts(self):
        summary = self.seed()
        before = summary.read_bytes()
        with patch.object(desktop_mcp, "manager", self.manager), patch("main.RUNTIME", self.root):
            desktop = desktop_mcp.project_manager_request("테스트 프로젝트 기간=데스크톱 초안")
            self.assertIn("저장 제안", desktop["reply"])
            self.assertIn("저장 제안", self.event("2.1", "테스트 프로젝트 산출물=Slack 초안")[1])
            self.assertIn("기다리는 초안이 없습니다", self.event("3.1", "이 방향으로 확정")[1])
            self.assertIn("기다리는 초안이 없습니다", desktop_turn(self.manager, "이 방향으로 확정")[0])
            self.assertEqual(summary.read_bytes(), before)
            self.assertEqual(self.sheets.batches, 1)
            self.assertIn("목록과 이력에 반영", self.event("2.2", "이 방향으로 확정", "2.1")[1])
            updated = summary.read_text(encoding="utf-8")
            self.assertIn("Slack 초안", updated)
            self.assertNotIn("데스크톱 초안", updated)
            self.assertIn("목록과 이력에 반영", desktop_mcp.project_manager_request(
                "이 방향으로 확정", desktop["session_id"])["reply"])
        updated = summary.read_text(encoding="utf-8")
        self.assertIn("Slack 초안", updated)
        self.assertIn("데스크톱 초안", updated)
        self.assertEqual(self.sheets.batches, 3)

    def test_configured_slack_app_id_restricts_events(self):
        settings = {**SETTINGS, "app_id": "A01"}
        event = {"type": "message", "channel": "C01", "user": "U01", "ts": "1.1", "text": "테스트"}
        envelope = {"type": "event_callback", "team_id": "T01", "event": event}
        self.assertFalse(accept(self.store, settings, {**envelope, "api_app_id": "A02"}, "BOT"))
        self.assertFalse(accept(self.store, settings, envelope, "BOT"))
        self.assertTrue(accept(self.store, settings, {**envelope, "api_app_id": "A01"}, "BOT"))

    def test_slack_archive_resolves_project_after_restart_and_preserves_original(self):
        folder = self.folder("보관 대상")
        original = b"project evidence"
        attachment = {"type": "message", "subtype": "file_share", "channel": "C01", "user": "U01",
                      "ts": "1.1", "text": "자료 보관", "files": [{"id": "F01"}]}

        def receive(event):
            envelope = {"type": "event_callback", "team_id": "T01", "event": event}
            return accept(self.store, SETTINGS, envelope, "BOT")

        self.assertFalse(receive({**attachment, "user": "U02"}))
        self.assertFalse(receive({**attachment, "channel": "C02"}))
        self.assertFalse(receive({**attachment, "text": "그냥 공유합니다"}))
        self.assertTrue(receive(attachment))
        self.assertFalse(receive(attachment))
        client = Mock(token="xoxb-test")
        client.files_info.return_value = {"file": {"id": "F01", "user": "U01", "mode": "snippet",
                                                   "name": "자료.md", "size": len(original),
                                                   "url_private": "https://files.slack.com/files-pri/T01-F01/file"}}
        result = process_archive(self.manager, client, SETTINGS, self.store.waiting(), "", lambda _: None)
        self.assertIn("프로젝트를 하나로 확인할 수 없습니다", result)
        client.files_info.assert_not_called()
        self.assertFalse((folder / "Slack_원본").exists())

        self.restart()
        self.assertTrue(receive({**attachment, "subtype": None, "ts": "1.2", "thread_ts": "1.1", "files": [],
                                 "text": "자료 보관 보관 대상"}))
        request = self.store.event("slack:T01:C01:1.2")
        response = io.BytesIO(original)
        response.status = 200
        with patch("slack_archive.build_opener") as opener:
            opener.return_value.open.return_value = response
            result = process_archive(self.manager, client, SETTINGS, request, "보관 대상", lambda _: None)
            self.assertEqual(opener.return_value.open.call_args.args[0].get_header("Authorization"),
                             "Bearer xoxb-test")
        self.assertIn("보관 1건", result)
        saved = folder / "Slack_원본" / "F01" / "자료.md"
        self.assertEqual(saved.read_bytes(), original)
        self.assertFalse((folder / SUMMARY).exists())
        self.assertEqual(self.sheets.batches, 0)
        self.assertEqual(self.model.calls, [])

        self.restart()
        self.assertTrue(receive({**attachment, "ts": "2.1", "text": "자료 보관 보관 대상"}))
        duplicate = self.store.event("slack:T01:C01:2.1")
        result = process_archive(self.manager, client, SETTINGS, duplicate, "보관 대상", lambda _: None)
        self.assertIn("이미 보관", result)
        self.assertEqual(client.files_info.call_count, 1)
        self.assertEqual(saved.read_bytes(), original)

    def test_slack_archive_partial_failure_stays_with_original_project(self):
        self.folder("다른 프로젝트")
        folder = self.folder("대상 프로젝트")
        client = Mock()
        files = [{"id": "F01"}, {"id": "F02"}]

        def handle(ts, target, attachments=(), thread=None):
            event = {"type": "message", "channel": "C01", "user": "U01", "ts": ts, "files": list(attachments),
                     "text": f"자료 보관 {target}", "thread_ts": thread}
            self.assertTrue(accept(self.store, SETTINGS, {"type": "event_callback", "team_id": "T01", "event": event}, "BOT"))
            return process_archive(self.manager, client, SETTINGS, self.store.event(f"slack:T01:C01:{ts}"),
                                   target, lambda _: None)

        with patch("slack_archive.archive_file", side_effect=[
            (folder / "첫 파일.md", "보관 완료"), OSError("unavailable")
        ]):
            self.assertIn("보관 1건 · 대기 1건", handle("1.1", "대상 프로젝트", files))
        self.restart()
        with patch("slack_archive.archive_file", return_value=(folder / "두 번째 파일.md", "보관 완료")) as save:
            self.assertIn("연결된 프로젝트에만", handle("1.2", "다른 프로젝트", thread="1.1"))
            save.assert_not_called()
            self.assertIn("보관 1건 · 대기 0건", handle("1.3", "", thread="1.1"))
            save.assert_called_once_with(client, "U01", folder, "F02")

    def test_slack_archive_rejects_incomplete_download_and_foreign_redirect(self):
        folder = self.folder("파일 검증")
        client = Mock(token="xoxb-test")
        client.files_info.return_value = {"file": {"id": "F01", "user": "U01", "mode": "hosted",
                                                   "name": "자료.txt", "size": 5,
                                                   "url_private": "https://files.slack.com/files-pri/T01-F01/file"}}
        event = {"type": "message", "channel": "C01", "user": "U01", "ts": "1.1",
                 "files": [{"id": "F01"}], "text": "자료 보관 파일 검증"}
        self.assertTrue(accept(self.store, SETTINGS, {"type": "event_callback", "team_id": "T01", "event": event}, "BOT"))
        response = io.BytesIO(b"123")
        response.status = 200
        with patch("slack_archive.build_opener") as opener:
            opener.return_value.open.return_value = response
            result = process_archive(self.manager, client, SETTINGS, self.store.waiting(), "파일 검증", lambda _: None)
        self.assertIn("대기 1건", result)
        self.assertEqual(list((folder / "Slack_원본" / "F01").iterdir()), [])
        with self.assertRaises(ArchiveError):
            FileRedirect().redirect_request(None, None, 302, "", {}, "https://example.org/file")

    def test_google_credential_precedence_and_adc_fallback(self):
        env_key = "GOOGLE_APPLICATION_CREDENTIALS"
        legacy = self.root / "google-key-path.txt"
        protected = self.root / "google-credential-path.dpapi"
        with patch("main.RUNTIME", self.root), patch.dict(os.environ, {env_key: ""}), patch("main.subprocess.run") as run:
            load_google_path()
            self.assertEqual(os.environ[env_key], "")
            legacy.write_text("legacy-testing-path.json", encoding="utf-8-sig")
            load_google_path()
            self.assertEqual(os.environ[env_key], "legacy-testing-path.json")
            protected.write_text("test-only", encoding="utf-8")
            os.environ[env_key] = "explicit-testing-path.json"
            load_google_path()
            self.assertEqual(os.environ[env_key], "explicit-testing-path.json")
            run.assert_not_called()
            os.environ[env_key] = ""
            run.return_value = subprocess.CompletedProcess([], 0, stdout="protected-testing-path.json\n")
            load_google_path()
            self.assertEqual(os.environ[env_key], "protected-testing-path.json")
            self.assertNotIn("protected-testing-path.json", " ".join(run.call_args.args[0]))

    def test_complete_first_registration_proposes_without_saving(self):
        message = ("접수 개선 테스트 신규 등록. 목적은 접수 누락 감소. "
                   "체크리스트를 직접 만들었고, 결과는 누락 3건에서 0건으로 줄었어.")
        answer = self.event("1.1", message)[1]
        self.assertIn("저장 제안", answer)
        self.assertIn("[사용자 설명] 접수 누락 감소", answer)
        self.assertIn("[사용자 설명] 체크리스트를 직접 만들었다.", answer)
        self.assertIn("[사용자 설명] 누락 3건에서 0건", answer)
        self.assertNotIn("어떤 문제를 해결", answer)
        self.assertEqual(list((self.root / "Project").iterdir()), [])
        self.assertEqual(len(self.sheets.data[1]), 1)
        self.event("1.2", "이 방향으로 확정", "1.1")
        path = self.root / "Project" / "접수 개선 테스트" / SUMMARY
        self.assertIn("[사용자 설명] 체크리스트", path.read_text(encoding="utf-8"))
        self.assertEqual(len(self.sheets.data[1]), 2)

    def test_partial_first_registration_asks_only_for_result(self):
        answer = self.event("1.1", "접수 개선 테스트 신규 등록. 목적은 접수 누락 감소. 체크리스트를 직접 만들었어.")[1]
        self.assertEqual(answer, "어디까지 진행됐고 어떤 결과가 있었나요?")
        self.assertNotIn("draft", self.store.state("slack:T01:C01:1.1"))
        self.assertEqual(list((self.root / "Project").iterdir()), [])
        self.assertEqual(len(self.sheets.data[1]), 1)

    def test_deployment_date_history_preserves_representative_original(self):
        summary = self.seed()
        project_path = summary.parent
        representative = project_path / "대표자료.md"
        representative.write_text("테스트 프로젝트의 대표 자료", encoding="utf-8")
        self.sheets.data[1][1][5] = representative.as_uri()
        deployment = project_path / "배포기록.md"
        deployment.write_text("실제 운영 시작일: 2026-11-20", encoding="utf-8")
        draft = self.event("2.1", "테스트 프로젝트 배포기록.md를 읽고 이 부분만 수정: 기간의 운영 시작일")[1]
        self.assertIn("저장 제안", draft)
        self.assertIn("Project/테스트 프로젝트/배포기록.md", draft)
        self.assertNotIn("대표 원본 —", draft)
        self.assertIn("목록과 이력에 반영", self.event("2.2", "이 방향으로 확정", "2.1")[1])
        self.assertIn("2026-11-20", summary.read_text(encoding="utf-8"))
        self.assertEqual(self.sheets.data[1][1][5], representative.as_uri())
        self.assertEqual(self.sheets.data[2][-1][3], "Project/테스트 프로젝트/배포기록.md")

    def test_supplied_change_evidence_link_is_recorded_without_replacing_original(self):
        self.seed()
        representative = "https://example.com/representative"
        self.sheets.data[1][1][5] = representative
        evidence = "https://example.com/deployment"
        draft = self.event("2.1", f"테스트 프로젝트 기간 정정. 변경 근거 링크 {evidence}")[1]
        self.assertIn(evidence, draft)
        self.assertNotIn("unprovided", draft)
        self.event("2.2", "이 방향으로 확정", "2.1")
        self.assertEqual(self.sheets.data[1][1][5], representative)
        self.assertEqual(self.sheets.data[2][-1][3], evidence)

    def test_interview_restart_follow_up_google_retry_and_redelivery(self):
        first = self.event("1.1", "자료 없이 프로젝트 등록 시작")[1]
        self.assertIn("어떤 문제를 해결", first)
        self.assertEqual(list((self.root / "Project").iterdir()), [])
        self.restart()
        self.assertIn("저장 제안", self.event("1.2", "후속 답변", "1.1")[1])
        self.sheets.fail_before = True
        saved = self.event("1.3", "이 방향으로 확정", "1.1")[1]
        self.assertIn("수정 파일 · Project/테스트 프로젝트/프로젝트정리.md", saved)
        self.assertIn("변경 내용 · 목적 항목 기록", saved)
        self.assertIn("재시도", saved)
        self.assertTrue((self.root / "Project" / "테스트 프로젝트" / SUMMARY).is_file())
        self.assertEqual(len(self.store.pending(local=False)), 1)
        self.sheets.fail_before = False
        self.sheets.fail_after = True
        self.manager.recover()
        self.assertEqual(len(self.store.pending(local=False)), 1)
        self.restart()
        self.manager.recover()
        self.assertEqual(len(self.store.pending(local=False)), 0)
        self.assertEqual(self.sheets.batches, 1)
        self.event("1.4", "기간=테스트 기간", "1.1")
        saved = self.event("1.5", "이 방향으로 확정", "1.1")[1]
        self.assertIn("수정 파일 · Project/테스트 프로젝트/프로젝트정리.md", saved)
        self.assertIn("변경 내용 · 테스트 기간", saved)
        self.assertIn("목록과 이력에 반영", saved)
        self.assertFalse(self.event("1.5", "이 방향으로 확정", "1.1")[0])
        self.assertEqual(len(self.sheets.data[1]), 2)
        self.assertEqual(len(self.sheets.data[2]), 3)
        self.assertEqual(self.sheets.read_ranges, ["'업데이트_이력'!A1:D1"] * 2)

    def test_long_and_merged_draft_shows_all_content_before_confirmation(self):
        summary = self.seed()
        text = "세부 내용 " * 105 + "미리보기 마지막 정보"
        draft = self.event("2.1", f"테스트 프로젝트 기간={text}")[1]
        self.assertIn(text, draft)
        combined = self.event("2.2", "이 부분만 수정 산출물=보고서", "2.1")[1]
        self.assertIn(text, combined)
        self.assertIn("보고서", combined)
        self.event("2.3", "이 방향으로 확정", "2.1")
        self.assertIn(text, summary.read_text(encoding="utf-8"))

    def test_confirmation_preserves_external_edit_during_draft_generation(self):
        summary = self.seed()
        original_ask = self.model.ask

        def ask(phase, *args, **kwargs):
            response = original_ask(phase, *args, **kwargs)
            if phase == "work":
                before = summary.read_text(encoding="utf-8")
                edited = before.replace("## 기간\n\n[확인 필요] 미확인", "## 기간\n\n[사용자 설명] 수동 편집")
                self.assertNotEqual(edited, before)
                summary.write_text(edited, encoding="utf-8", newline="")
            return response

        with patch.object(self.model, "ask", side_effect=ask):
            self.assertIn("저장 제안", self.event("2.1", "테스트 프로젝트 기간=새 초안")[1])
        answer = self.event("2.2", "이 방향으로 확정", "2.1")[1]
        self.assertIn("변경된 항목", answer)
        self.assertIn("수동 편집", summary.read_text(encoding="utf-8"))
        self.assertEqual(len(self.sheets.data[2]), 2)

    def test_named_section_beyond_context_limit_is_shared_in_full(self):
        summary = self.seed()
        long_reference = "참고 자료\n" * 6500
        before = summary.read_text(encoding="utf-8").replace("## 기간", f"## 참고\n\n{long_reference}\n## 기간")
        summary.write_text(before, encoding="utf-8", newline="")
        draft = self.event("2.1", "테스트 프로젝트 기간=올해")[1]
        self.assertIn("저장 제안", draft)
        project, = self.model.calls[-1][1]["projects"]
        self.assertNotIn("## 기간", project["archive"])
        self.assertEqual(project["archive_sections"]["기간"], "[확인 필요] 미확인")
        self.event("2.2", "이 방향으로 확정", "2.1")
        self.assertIn(long_reference, summary.read_text(encoding="utf-8"))

    def test_status_only_save_reports_no_local_file_change(self):
        summary = self.seed()
        before = summary.read_bytes()
        self.event("1.4", "진행 상태=시험 완료", "1.1")
        saved = self.event("1.5", "이 방향으로 확정", "1.1")[1]
        self.assertIn("수정 파일 · 로컬 파일 변경 없음", saved)
        self.assertIn("변경 내용 · 진행 상태 항목 기록", saved)
        self.assertIn("목록과 이력에 반영", saved)
        self.assertEqual(summary.read_bytes(), before)
        self.assertEqual(self.sheets.data[1][1][2], "시험 완료")

    def test_two_threads_use_separate_projects_and_originals(self):
        for name in ("알파", "베타"):
            (self.folder(name) / "근거.txt").write_text(name + " 보고서", encoding="utf-8")
        self.assertIn("알파 보고서", self.event("2.1", "알파 원본 분석")[1])
        self.assertIn("베타 보고서", self.event("3.1", "베타 원본 분석")[1])
        self.restart()
        self.assertEqual(self.event("2.2", "조회", "2.1")[1], "알파")
        self.assertEqual(self.event("3.2", "조회", "3.1")[1], "베타")
        self.assertEqual(len(self.sheets.data[1]), 1)
        self.assertEqual(len(self.sheets.data[2]), 1)

    def test_two_threads_updating_one_project_preserve_both_edits(self):
        summary = self.seed()
        self.event("2.1", "테스트 프로젝트 기간=11월")
        self.event("3.1", "테스트 프로젝트 산출물=보고서")
        self.event("2.2", "이 방향으로 확정", "2.1")
        self.event("3.2", "이 방향으로 확정", "3.1")
        text = summary.read_text(encoding="utf-8")
        self.assertIn("11월", text)
        self.assertIn("보고서", text)
        self.assertIn("접수 누락", text)
        self.assertEqual(len(self.sheets.data[1]), 2)
        self.assertEqual(len(self.sheets.data[2]), 4)

    def test_same_field_conflict_and_hold_are_non_destructive(self):
        summary = self.seed()
        self.event("2.1", "테스트 프로젝트 기간=11월")
        self.event("3.1", "테스트 프로젝트 기간=12월")
        self.event("2.2", "우선 보류", "2.1")
        self.assertIn("보류 중", self.event("2.3", "이 방향으로 확정", "2.1")[1])
        self.event("2.4", "기간=11월", "2.1")
        self.event("2.5", "이 방향으로 확정", "2.1")
        self.assertIn("다른 안건", self.event("3.2", "이 방향으로 확정", "3.1")[1])
        self.assertNotIn("12월", summary.read_text(encoding="utf-8"))
        self.assertEqual(len(self.sheets.data[2]), 3)

    def test_filter_and_project_path(self):
        for index, overrides in enumerate(({"user": "OTHER"}, {"channel": "C02"}, {"bot_id": "B1"},
                                           {"subtype": "message_changed"})):
            self.assertFalse(self.event(str(index), "test", **overrides)[0])
        self.assertEqual(self.event("0.2", "test", "unknown"), (True, None))
        self.assertIsNone(self.store.waiting())
        self.assertEqual(self.model.calls, [])
        with self.assertRaises(ValueError):
            project_dir(self.root, "../Outside")

    def test_reordered_slack_reply_waits_for_its_root(self):
        self.assertEqual(self.event("1.2", "후속 답변", "1.1"), (True, None))
        self.assertIsNone(self.store.waiting())
        self.event("1.1", "자료 없이 프로젝트 등록 시작")
        original = self.store.waiting()
        self.assertEqual(original["event_key"], "slack:T01:C01:1.1")
        self.store.delivery(original["event_key"], "sent")
        followup = self.store.waiting()
        self.assertEqual(followup["event_key"], "slack:T01:C01:1.2")
        self.assertIn("저장 제안", self.manager.process(followup))

    def test_sequence_request_does_not_select_or_queue_a_project(self):
        self.folder("알파")
        self.folder("베타")
        self.event("2.1", "알파 베타 정리")
        call_count = len(self.model.calls)
        _, answer = self.event("2.2", "순서대로 진행해줘", "2.1")
        self.assertIn("프로젝트 하나", answer)
        self.assertNotIn("bound", self.store.state("slack:T01:C01:2.1"))
        self.assertEqual(len(self.model.calls), call_count)
        self.assertEqual(len(self.store.pending(local=True)), 0)

    def test_status_query_reads_running_request_after_restart_without_crossing_threads(self):
        def enqueue(ts, text, thread=None):
            event = {"type": "message", "channel": "C01", "user": "U01", "ts": ts, "text": text}
            if thread:
                event["thread_ts"] = thread
            return accept(self.store, SETTINGS, {"type": "event_callback", "team_id": "T01", "event": event}, "BOT")

        self.assertTrue(enqueue("1.1", "알파 원본 분석"))
        self.assertTrue(enqueue("2.1", "베타 원본 분석"))
        self.store.save_request_stage("slack:T01:C01:1.1", "알파 원본을 읽고 있습니다.")
        self.store.save_request_stage("slack:T01:C01:2.1", "베타 원본을 읽고 있습니다.")
        self.assertTrue(enqueue("1.2", "지금 어디까지 됐어?", "1.1"))
        self.assertFalse(enqueue("1.2", "지금 어디까지 됐어?", "1.1"))
        self.restart()
        query = self.store.waiting("slack-status")
        self.assertEqual(query["event_key"], "slack:T01:C01:1.2")
        answer = answer_status_query(self.store, query)
        self.assertIn("알파 원본을 읽고 있습니다.", answer)
        self.assertIn("KST", answer)
        self.assertNotIn("베타", answer)
        self.assertIsNone(self.store.event("slack:T01:C01:1.1")["reply"])
        self.assertEqual(self.store.state(query["session"]), {"history": []})
        self.assertEqual(self.store.waiting()["event_key"], "slack:T01:C01:1.1")

    def test_legacy_status_stops_at_last_confirmed_stage(self):
        key = "desktop:old:request"
        self.store.enqueue(key, "desktop:old", "desktop", "", "", "이전 안건")
        status = self.store.request_status("desktop:old")
        self.assertIn("요청 접수까지", status["stage"])
        self.assertIsNone(status["updated_at"])

    def test_slack_progress_and_final_reuse_the_same_thread_reply(self):
        class Slack:
            def __init__(self):
                self.posts, self.edits = [], []

            def chat_postMessage(self, **request):
                self.posts.append(request)
                return {"ts": "1.3"}

            def chat_update(self, **request):
                self.edits.append(request)

        client = Slack()
        self.event("1.1", "자료 없이 프로젝트 등록 시작")
        event = self.store.event("slack:T01:C01:1.1")
        progress = ThreadReply(self.store, client, event)
        progress.progress("요청을 받았습니다.")
        progress.progress("원본을 읽고 있습니다.")
        progress.progress("원본을 읽고 있습니다.")
        self.store.delivery(event["event_key"], "sending")
        self.restart()
        self.assertEqual(self.store.recover_deliveries(), 0)
        self.assertEqual(self.store.event(event["event_key"])["delivery"], "pending")
        ThreadReply(self.store, client, event).complete("정리가 끝났습니다.")
        self.assertEqual(len(client.posts), 1)
        self.assertEqual(client.posts[0]["thread_ts"], "1.1")
        self.assertEqual([(edit["ts"], edit["text"]) for edit in client.edits],
                         [("1.3", "원본을 읽고 있습니다."), ("1.3", "정리가 끝났습니다.")])

    def test_archive_receipt_while_parent_is_pending(self):
        client = Mock()
        client.chat_postMessage.return_value = {"ts": "1700000000.000004"}
        scope = {**SETTINGS, "app_id": "A01", "bot_user_id": "U02"}
        receipts = SlackReceipts(self.root, client, scope)
        thread = "1700000000.000001"
        event = {"type": "message", "user": "U01", "channel": "C01", "ts": "1700000000.000003",
                 "thread_ts": thread, "subtype": "file_share", "text": "자료 보관 알파", "files": [{"id": "F001"}]}
        payload = {"type": "event_callback", "team_id": "T01", "api_app_id": "A01", "event": event}
        for patch in ({"user": "U02"}, {"app_id": "AOTHER"}, {"edited": {"user": "U01"}}):
            self.assertFalse(accept(self.store, scope, {**payload, "event": {**event, **patch}}, "U02", receipts))
        self.assertTrue(accept(self.store, scope, payload, "U02", receipts))
        self.assertFalse(accept(self.store, scope, payload, "U02", receipts))
        self.assertIsNone(self.store.waiting())
        self.assertTrue(receipts.post_next())
        self.assertFalse(receipts.post_next())
        notice = client.chat_postMessage.call_args.kwargs
        self.assertEqual(notice["thread_ts"], thread)
        self.assertIn("보관할 프로젝트", notice["text"])
        self.assertNotIn("알파", notice["text"])


if __name__ == "__main__":
    unittest.main()
