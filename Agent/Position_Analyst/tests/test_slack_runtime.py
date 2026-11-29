import io
import json
import os
import socket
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

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from Agent.Common.slack_reply import title_link
from Agent.Position_Analyst.codex_model import (HEADINGS, CodexAnalyst, model_environment, project_summaries,
                                              render, select_history, split_message)
from Agent.Position_Analyst.evidence import EvidenceError, PublicHTTPS, collect, extract, fetch
from Agent.Position_Analyst.slack_runtime import Service, identify, incoming, serve, socket_client
from Agent.Position_Analyst.storage import Store


SCOPE = {"team_id": "T123", "app_id": "A123", "channel_id": "C123", "user_id": "U123", "bot_user_id": "U456"}
ROOT = "1900000000.000001"
OTHER = "1900000000.000002"
FOLLOWUP = "1900000000.000003"
CHECKED_AT = "2026-11-28T06:00:00+09:00"
SLACK_SITE = "https://" + "fixture.slack.com"


def message_url(ts, thread=None):
    path = f"{SLACK_SITE}/archives/{SCOPE['channel_id']}/p{ts.replace('.', '')}"
    return path if thread is None else f"{path}?thread_ts={thread}&cid={SCOPE['channel_id']}"


def event(ts=ROOT, text="첫 제안", thread=None, files=None):
    envelope = {"type": "event_callback", "team_id": "T123", "api_app_id": "A123", "event_id": "Ev" + ts.replace(".", "")}
    envelope["event"] = {"type": "message", "channel": "C123", "user": "U123", "ts": ts, "text": text}
    if thread:
        envelope["event"]["thread_ts"] = thread
    if files:
        envelope["event"].update(subtype="file_share", files=[{"id": file} for file in files])
    return envelope


def answer(role="운영 QA", **values):
    return {"cases": [{"company": "가상사", "role": role, "reference": "", **{key: key for key in HEADINGS}, **values}]}


class MockSlack:
    def __init__(self):
        self.posts = []
        self.failure = None
        self.chat_getPermalink = Mock(side_effect=lambda *, channel, message_ts: {
            "ok": True, "channel": channel, "permalink": message_url(message_ts)})

    def chat_postMessage(self, **kwargs):
        if self.failure:
            raise self.failure
        self.posts.append(kwargs)
        return {"ts": f"1900001000.{len(self.posts):06d}"}


class SlackFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "slack.sqlite3"
        self.store = Store(self.path)
        self.slack = MockSlack()
        self.model = Mock()
        self.model.analyze.return_value = answer()
        self.service = Service(self.store, self.slack, "not-a-token", SCOPE, self.model)

    def drain(self):
        while self.service.post_next():
            pass

    def test_dedup_and_authorization_by_team_app_channel_and_user(self):
        for field, invalid in {"team_id": "T2", "api_app_id": "A2"}.items():
            self.assertFalse(self.service.receive({**event(), field: invalid}))
        for field, invalid in {"channel": "C2", "user": "U456", "bot_id": "B1", "subtype": "message_changed"}.items():
            payload = event()
            payload["event"][field] = invalid
            self.assertFalse(self.service.receive(payload))
        self.assertTrue(self.service.receive(event()))
        self.assertFalse(self.service.receive(event()))
        self.assertFalse(self.service.receive({**event(), "event_id": "EvRetried"}))
        self.assertTrue(self.service.analyze_next())
        self.assertFalse(self.service.analyze_next())
        self.drain()
        self.model.analyze.assert_called_once()
        self.assertEqual(len(self.slack.posts), 3)
        self.assertTrue(all(p["thread_ts"] == ROOT for p in self.slack.posts))

    def test_thread_isolation_and_unmentioned_followup_after_reopen(self):
        self.service.receive(event(text="Q-17 체크리스트"))
        self.service.receive(event(ts=OTHER, text="Q-22 SLA"))
        self.model.analyze.side_effect = [answer("프로세스 운영", reference="Q-17"), answer("운영 데이터 분석", reference="Q-22"),
                                          answer("프로세스 운영", reference="Q-17", summary="새 근거")]
        self.service.analyze_next()
        self.service.analyze_next()
        self.drain()
        self.store = Store(self.path)
        self.store.recover()
        self.service = Service(self.store, self.slack, "not-a-token", SCOPE, self.model)
        self.assertTrue(self.service.receive(event(ts=FOLLOWUP, thread=ROOT, text="새 근거 38건")))
        self.service.analyze_next()
        self.drain()
        _, _, history, cases = self.model.analyze.call_args.args
        self.assertEqual([turn["text"] for turn in history], ["Q-17 체크리스트"])
        self.assertEqual([case["reference"] for case in cases], ["Q-17"])
        self.assertTrue(self.slack.posts[-1]["thread_ts"] == ROOT and "새 근거" in self.slack.posts[-1]["text"])

    def test_supports_more_than_one_case_per_thread(self):
        self.service.receive(event())
        self.model.analyze.return_value = {"cases": [answer("A")["cases"][0], answer("B")["cases"][0]]}
        self.service.analyze_next()
        self.drain()
        self.service.receive(event(ts=FOLLOWUP, thread=ROOT))
        self.service.analyze_next()
        self.assertCountEqual([x["role"] for x in self.model.analyze.call_args.args[3]], ["A", "B"])
        self.assertEqual(self.slack.posts[-1]["text"].count("4. 프로젝트 기획·실행 코치에 전달"), 2)

    def test_request_citation_uses_exact_reply_and_preserves_other_sources(self):
        other = message_url(OTHER)
        brief = "https://example.org/brief"
        self.service.receive(event(ts=FOLLOWUP, thread=ROOT))
        verified = message_url(FOLLOWUP, ROOT)
        self.slack.chat_getPermalink.side_effect = None
        self.slack.chat_getPermalink.return_value = {"ok": True, "channel": "C123", "permalink": verified}
        wrong = "https://" + "slack.com/archives/"
        self.model.analyze.return_value = {
            "project_reply": f"[Slack 요청 메시지]({wrong})의 [요청 원문]({brief})입니다. 빈 주소 {wrong}",
            "cases": answer(summary=f"<{message_url(ROOT)}|요청 원문>과 [이전 논의]({other})를 확인했습니다.",
                            coach=f"[원문]({wrong}) / <{wrong}|참고>")["cases"]}
        self.service.analyze_next()
        self.store.recover()
        self.drain()
        self.slack.chat_getPermalink.assert_called_once_with(channel="C123", message_ts=FOLLOWUP)
        post = self.slack.posts[-1]
        self.assertEqual(post["thread_ts"], ROOT)
        self.assertNotIn(wrong, post["text"])
        self.assertNotIn(message_url(ROOT), post["text"])
        elements = post["blocks"][0]["elements"][0]["elements"]
        self.assertCountEqual([(x["text"], x["url"]) for x in elements if x["type"] == "link"],
                              [("이전 논의", other), ("요청 원문", brief), ("Slack 요청 메시지", verified)])

    def test_unavailable_or_mismatched_permalink_does_not_block_analysis(self):
        self.slack.chat_getPermalink.side_effect = [
            TimeoutError(), {"ok": True, "channel": "C123", "permalink": message_url(ROOT)},
            {"ok": True, "channel": "C123", "permalink": message_url(OTHER, FOLLOWUP)}]
        self.model.analyze.return_value = {"cases": [], "project_reply":
            f"[Slack 요청 메시지]({message_url(ROOT)})에 있는 사항을 검토했습니다."}
        for ts in (ROOT, FOLLOWUP, OTHER):
            self.service.receive(event(ts=ts, thread=ROOT))
            self.service.analyze_next()
            self.drain()
            body = self.slack.posts[-1]["text"]
            self.assertIn("검토했습니다.", body)
            self.assertIn("링크를 확인하지 못했습니다", body)
            self.assertNotIn("https://", body)

    def test_status_can_answer_during_analysis_without_model(self):
        self.service.receive(event())
        request = self.store.next_request("analysis")
        self.store.stage(request["id"], "Codex 포지션 분석 중")
        self.assertTrue(self.service.receive(event(ts=FOLLOWUP, thread=ROOT, text="지금 어디까지 됐어?")))
        self.service.status_next()
        self.drain()
        self.assertIn("최근 처리 단계를 조회", self.slack.posts[0]["text"])
        self.assertIn("Codex 포지션 분석 중", self.slack.posts[1]["text"])
        self.assertRegex(self.slack.posts[1]["text"], r"\d{4}-\d{2}-\d{2} \d\d:\d\d:\d\d KST")
        self.assertIn("공고의 요구사항", self.slack.posts[2]["text"])
        for post, ts in ((self.slack.posts[0], FOLLOWUP), (self.slack.posts[2], ROOT)):
            link = f"https://app.slack.com/archives/C123/p{ts.replace('.', '')}"
            if ts != ROOT:
                link += f"?thread_ts={ROOT}&cid=C123"
            self.assertTrue(post["text"].startswith(f"[접수] <{link}|요청을 확인했습니다.> "))
            self.assertEqual(post["thread_ts"], ROOT)
        self.model.analyze.assert_not_called()

    def test_restart_requeues_analysis_and_keeps_ack_single(self):
        self.service.receive(event())
        row = self.store.next_request("analysis")
        self.store.stage(row["id"], "제공 자료 확인 중", "처리 시작")
        self.drain()
        self.store.recover()
        self.assertTrue(self.service.analyze_next())
        self.drain()
        self.assertEqual(len(self.slack.posts), 3)

    def test_restart_preserves_check_time_and_undated_legacy_evidence(self):
        self.service.receive(event())
        request = self.store.next_request("analysis")
        materials = [{"source": "https://example.org/job", "range": "요건 1", "text": "공고", "checked_at": CHECKED_AT},
                     {"source": "legacy.txt", "range": "텍스트 본문", "text": "확인 시각 없는 이전 근거"}]
        self.store.materials(request["id"], materials)
        self.store.recover()
        with patch("Agent.Position_Analyst.slack_runtime.collect") as collect_again:
            self.assertTrue(self.service.analyze_next())
        collect_again.assert_not_called()
        self.assertEqual(self.model.analyze.call_args.args[1], materials)

    def test_long_answers_are_reconstructable_and_resume_without_duplicate(self):
        analysis = answer(application="첫 문장\n" * 1800, coach="긴가나다" * 2600)
        self.model.analyze.return_value = analysis
        self.service.receive(event())
        self.service.analyze_next()
        self.service.post_next()
        self.service.post_next()
        self.service.post_next()
        self.store.recover()
        self.drain()
        blocks = [x["text"] for x in self.slack.posts[2:]]
        expected = render(analysis) + "\n\n" + title_link("Slack 요청 메시지", message_url(ROOT))
        self.assertEqual(blocks, split_message(expected))
        self.assertEqual("".join(part.partition("\n")[2] for part in blocks), expected)
        self.assertTrue(blocks[-1].endswith(title_link("Slack 요청 메시지", message_url(ROOT))))
        self.slack.chat_getPermalink.assert_called_once_with(channel="C123", message_ts=ROOT)
        self.assertTrue(all(len(block) <= 3500 for block in blocks))

    def test_ambiguous_post_waits_for_confirmation_then_preserves_order(self):
        self.model.analyze.return_value = answer(application="가" * 8000)
        self.service.receive(event())
        self.service.analyze_next()
        self.service.post_next()
        self.service.post_next()
        self.slack.failure = TimeoutError()
        self.service.post_next()
        post = self.store.report()["delivery_issues"][0]
        self.assertEqual(post["part"], 0)
        self.store.recover()
        self.slack.failure = None
        self.assertFalse(self.service.post_next())
        self.store.resolve(post["id"], "1900001000.000003")
        self.drain()
        self.assertTrue(self.slack.posts[2]["text"].startswith("[2/"))

    def test_rate_limit_is_retried_after_retry_after(self):
        self.service.receive(event())
        response = Mock(status_code=429, headers={"Retry-After": "5"})
        self.slack.failure = SlackApiError("rate limited", response)
        self.assertTrue(self.service.post_next(clock=10))
        self.slack.failure = None
        self.assertFalse(self.service.post_next(clock=14))
        self.assertTrue(self.service.post_next(clock=15))

    def test_scope_cannot_be_rebound_to_other_application(self):
        self.store.bind("scope1")
        self.store.bind("scope1")
        with self.assertRaises(ValueError):
            self.store.bind("scope2")

    def test_socket_ack_is_sent_after_durable_event_admission(self):
        runtime = self.path.parent
        hello = threading.Event()
        valid = threading.Event()
        fake_socket = Mock(socket_mode_request_listeners=[])
        request = SimpleNamespace(type="events_api", envelope_id="envelope-1", payload=event())

        def acknowledge(response):
            self.assertEqual(response.envelope_id, "envelope-1")
            self.assertEqual(Store(self.path).report()["recent_requests"][0]["stage"], "접수")

        def connect():
            hello.set()
            valid.set()
            fake_socket.socket_mode_request_listeners[0](fake_socket, request)

        fake_socket.connect.side_effect = connect
        fake_socket.send_socket_mode_response.side_effect = acknowledge
        (runtime / "stop").touch()
        with patch("Agent.Position_Analyst.slack_runtime.socket_client", return_value=(fake_socket, hello, valid)):
            serve(runtime, self.service, "fake")
        fake_socket.send_socket_mode_response.assert_called_once()
        self.assertEqual(len(self.store.report()["recent_requests"]), 1)

    def test_existing_role_case_recovers_beyond_recent_history_limit(self):
        for seq in range(1, 19):
            self.model.analyze.return_value = answer("첫 직무" if seq == 1 else "다른 직무")
            self.service.receive(event(ts=f"1900000000.{seq:06d}", thread=ROOT))
            self.service.analyze_next()
        self.assertCountEqual([x["role"] for x in self.store.cases({"channel": "C123", "thread": ROOT,
                                                                  "ts": "1900000000.000019"})], ["첫 직무", "다른 직무"])


class InputTests(unittest.TestCase):
    def test_attachment_only_and_removing_the_mention(self):
        parsed = incoming(event(text="<@U456>", files=["F123"]), SCOPE)
        self.assertEqual((parsed["text"], parsed["files"], parsed["kind"]), ("", ["F123"], "analysis"))

    def test_slack_attach_text_and_unavailable_link(self):
        slack = Mock()
        slack.files_info.return_value = {"file": {"name": "job.txt", "url_private": "https://files.slack.com/x"}}
        with patch("Agent.Position_Analyst.evidence.now", return_value=CHECKED_AT), patch(
            "Agent.Position_Analyst.evidence.fetch", side_effect=[
                ("필수 요건".encode(), "text/plain", None), EvidenceError("HTTP 403"),
            ],
        ) as downloader:
            facts = collect("<https://example.com/job|공고>", ["F123"], slack, "bot-token")
        self.assertEqual(facts[0], {"source": "job.txt", "file_id": "F123", "range": "텍스트 본문",
                                    "text": "필수 요건", "checked_at": CHECKED_AT})
        self.assertEqual(facts[1], {"source": "https://example.com/job", "unavailable": "HTTP 403"})
        self.assertEqual(downloader.call_args_list[0].args, ("https://files.slack.com/x", "bot-token"))
        self.assertEqual(downloader.call_args_list[1].args, ("https://example.com/job",))

    def test_history_truncation_keeps_source_and_exposes_smaller_range(self):
        source = {"source": "https://example.org/job", "range": "정적 HTML 본문", "checked_at": CHECKED_AT,
                  "text": "가" * 5000}
        unavailable = {"source": "https://example.org/other", "unavailable": "HTTP 403"}
        turn = {"ts": ROOT, "text": "가상 제안", "materials": [source, unavailable], "answer": answer()}
        with patch("Agent.Position_Analyst.codex_model.MAX_HISTORY", 4000):
            history, _ = select_history([turn], [])
        clipped, failed = history[0]["materials"]
        self.assertEqual(clipped, {**source, "text": "가" * 1800,
                                   "range": "정적 HTML 본문 · 이번 전달은 처음 1800자"})
        self.assertEqual(failed, unavailable)
        self.assertEqual(len(source["text"]), 5000)

    def test_html_csv_docx_and_pdf_text_parsing(self):
        html = b"<head>ignore</head><main><h1>QA posting</h1><script>none</script><p>Checklist design</p></main>"
        self.assertEqual(extract(html, ".html")[0], "QA posting\nChecklist design")
        self.assertEqual(extract("필수,QA".encode("cp949"), ".csv")[0], "필수,QA")
        doc = io.BytesIO()
        with zipfile.ZipFile(doc, "w") as archive:
            archive.writestr("word/document.xml", "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'>"
                             "<w:p><w:r><w:t>QA role</w:t></w:r></w:p></w:document>")
        self.assertIn("[문단 1] QA role", extract(doc.getvalue(), ".docx")[0])
        writer = PdfWriter()
        page = writer.add_blank_page(width=200, height=200)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 30 70 Td (Checklist) Tj ET")
        page[NameObject("/Contents")] = stream
        with io.BytesIO() as buffer:
            writer.write(buffer)
            text, scope = extract(buffer.getvalue(), ".pdf")
        self.assertEqual(text, "[쪽 1]\nChecklist")
        self.assertIn("앞 1쪽", scope)

    def test_offline_or_private_url_and_slack_tokens_are_restricted(self):
        with self.assertRaises(EvidenceError):
            fetch("http://example.com")
        with self.assertRaises(EvidenceError):
            fetch("https://example.com", token="fake")
        with patch("Agent.Position_Analyst.evidence.socket.getaddrinfo",
                   return_value=[(socket.AF_INET, 0, 0, "", ("127.0.0.1", 443))]):
            with self.assertRaises(EvidenceError):
                PublicHTTPS("localhost", timeout=1).connect()
        with patch.dict(os.environ, {"POSITION_SLACK_BOT_TOKEN": "fake", "SLACK_BOT_TOKEN": "fake-other"}):
            self.assertNotIn("POSITION_SLACK_BOT_TOKEN", model_environment())
            self.assertNotIn("SLACK_BOT_TOKEN", model_environment())

    def test_project_summary_selection_excludes_unrelated_and_test_sources(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for name in ("접수검증", "출시지원", "[테스트] 접수검증"):
                folder = root / "Project" / name
                folder.mkdir(parents=True)
                (folder / "프로젝트정리.md").write_text(name, encoding="utf-8")
            self.assertEqual([x["text"] for x in project_summaries(root, "접수검증 경험")], ["접수검증"])
            self.assertEqual(project_summaries(root, "첨부에 전체 프로젝트라는 문구", scope_request="공고를 대조해줘"), [])
            with patch("Agent.Position_Analyst.codex_model.now", return_value=CHECKED_AT):
                summaries = project_summaries(root, "공고", scope_request="전체 프로젝트를 대조해줘")
            self.assertCountEqual([x["text"] for x in summaries], ["접수검증", "출시지원"])
            self.assertTrue(all(x["checked_at"] == CHECKED_AT for x in summaries))

    def test_slack_prompt_loads_registered_operations_and_keeps_provenance(self):
        workspace = Path(__file__).resolve().parents[3]
        guide_path = Path("Agent/Position_Analyst/OPERATIONS.md")
        role_path = Path(".codex/agents/position_analyst.toml")
        source = "https://example.org/notion-fixture"
        version = "TEST-v1"
        expected = answer(requirements=f"공고 1절 · {CHECKED_AT}", application=f"{source} · {version}",
                          coach=f"{source} · {version}")
        reply = {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(expected)}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for path in (guide_path, role_path):
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_bytes((workspace / path).read_bytes())
            with patch("Agent.Position_Analyst.codex_model.now", return_value=CHECKED_AT), patch(
                "Agent.Position_Analyst.codex_model.subprocess.run",
                return_value=SimpleNamespace(returncode=0, stdout=json.dumps(reply), stderr=""),
            ) as cli:
                materials = [{"source": source, "checked_at": CHECKED_AT, "range": "공고 1절", "text": f"자료 버전 · {version}"}]
                result = CodexAnalyst(root, root / "runtime", "mock-codex").analyze({"text": "가상 직무", "ts": ROOT}, materials, [])
                prompt = cli.call_args.kwargs["input"]
        self.assertIn(guide_path.as_posix(), prompt)
        self.assertIn("두 인계문에 동일한 Notion 페이지 링크와 확인한 버전", prompt)
        self.assertIn("그 자료에 의존하는 판단과 인계를 보류", prompt)
        self.assertTrue(all(title in prompt for title in HEADINGS.values()))
        payload = json.loads(prompt.split("\n\n입력 JSON\n", 1)[1])
        self.assertEqual(payload["materials"], materials)
        self.assertEqual((payload["request_ts"], payload["request_checked_at"]), (ROOT, CHECKED_AT))
        self.assertEqual(render(result).count(f"{source} · {version}"), 2)

    def test_real_id_check_contract_and_socket_hello(self):
        client = Mock()
        client.auth_test.return_value = {"bot_id": "B123", "user_id": "U456", "team_id": "T123"}
        client.bots_info.return_value = {"bot": {"app_id": "A123", "user_id": "U456"}}
        client.conversations_info.return_value = {"channel": {"name": "position-analyst", "is_private": True}}
        client.conversations_members.return_value = {"members": ["U123", "U456"]}
        dummy_bot, dummy_app = "xoxb-fake", "xapp-fake"
        with patch.dict(os.environ, {"POSITION_SLACK_BOT_TOKEN": dummy_bot, "POSITION_SLACK_APP_TOKEN": dummy_app}), \
                patch("slack_sdk.WebClient", return_value=client):
            _, _, _, scope = identify(SCOPE)
            self.assertEqual(scope["bot_user_id"], "U456")
            with self.assertRaises(ValueError):
                identify({**SCOPE, "app_id": "Awrong"})
            with self.assertRaisesRegex(ValueError, "봇 사용자"):
                identify({**SCOPE, "bot_user_id": "U999"})
        fake_socket = Mock(message_listeners=[])
        with patch("slack_sdk.socket_mode.SocketModeClient", return_value=fake_socket):
            _, hello, valid = socket_client(client, "xapp-fake", SCOPE)
        fake_socket.message_listeners[0](None, {"type": "hello", "connection_info": {"app_id": "Aother"}}, "")
        self.assertTrue(hello.is_set())
        self.assertFalse(valid.is_set())
        fake_socket.message_listeners[0](None, {"type": "hello", "connection_info": {"app_id": "A123"}}, "")
        self.assertTrue(valid.is_set())
