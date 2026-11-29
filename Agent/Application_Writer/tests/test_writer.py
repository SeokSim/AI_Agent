import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from Agent.Application_Writer.count_text import measure
from Agent.Application_Writer.slack_runtime import METADATA, accept, delivery_key, reconcile, send
from Agent.Application_Writer.storage import Store
from Agent.Application_Writer.writer import Codex, Writer, chunks


SCOPE = {"team_id": "TTEST", "app_id": "ATEST", "channel_id": "CTEST", "user_id": "UTEST",
         "bot_user_id": "UBOT", "bot_id": "BBOT"}


def event(number, text, thread=None, **overrides):
    ts = f"{number}.000001"
    message = {"type": "message", "channel": "CTEST", "user": "UTEST", "ts": ts, "text": text}
    if thread:
        message["thread_ts"] = thread
    message.update(overrides)
    return {"type": "event_callback", "team_id": "TTEST", "api_app_id": "ATEST",
            "event_id": f"E{number}", "event": message}


def output(*changes, memo="", sources=()):
    return {"memo": memo, "changes": list(changes), "source_requests": list(sources)}


def change(**values):
    result = {"mode": "write", "document_id": 0, "revision_id": 0,
              "case": {"company": "가상 회사", "role": "접수 기획", "question": "개선 경험", "posting": ""},
              "body": "", "target": "", "replacement": "", "include_full": False, "reason": "",
              "limit_mode": "keep", "limit": None, "fragment_limit": None}
    result.update(values)
    return result


class ScriptedModel:
    def __init__(self, *results):
        self.results = iter(results)
        self.calls = []

    def ask(self, payload):
        self.calls.append({**payload})
        return next(self.results)


class FakeSlack:
    def __init__(self, lose_ack=False):
        self.sent = []
        self.lose_ack = lose_ack

    def chat_postMessage(self, **message):
        message.update(ts=f"80.{len(self.sent):06d}", user=SCOPE["bot_user_id"])
        self.sent.append(message)
        if self.lose_ack:
            raise TimeoutError("Simulated response loss")
        return message

    def conversations_replies(self, **query):
        return {"messages": [message for message in self.sent if message["thread_ts"] == query["ts"]]}


class WriterTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / "test.sqlite3"
        self.store = Store(self.path)
        self.store.bind(SCOPE)

    def accept(self, number, text, thread=None):
        self.assertTrue(accept(self.store, SCOPE, event(number, text, thread)))
        return self.store.next_request()

    def run_request(self, request, *outputs):
        model = ScriptedModel(*outputs)
        Writer(self.store, model, self.root).process(request)
        return model

    def test_receipt_for_each_authorized_draft_and_followup(self):
        from Agent.Common.slack_receipts import SlackReceipts

        slack = FakeSlack()
        receipts = SlackReceipts(self.root, slack, SCOPE)
        root = event(1, "초안을 써 줘.")
        reply = event(2, "문장 하나를 고쳐 줘.", root["event"]["ts"])
        for payload in (root, reply, reply, event(3, "다른 사용자", user="UOTHER")):
            accept(self.store, SCOPE, payload, receipts=receipts)
        while receipts.post_next():
            pass
        self.assertEqual([item["thread_ts"] for item in slack.sent], [root["event"]["ts"]] * 2)
        self.assertIn("글의 목적", slack.sent[0]["text"])
        self.assertIn("이전 본문", slack.sent[1]["text"])

    def test_plain_reply_restart_restore_and_other_thread(self):
        text = "첫 문단은 접수 기준입니다.\n\n둘째 문단은 검증입니다.\n\n마지막 문단입니다."
        first = self.accept(1, "초안을 써 줘.")
        self.run_request(first, output(change(body=text)))
        other = self.accept(2, "다른 회사 지원입니다.")
        second_model = self.run_request(other, output(change(body="다른 스레드의 독립 본문입니다.")))
        self.assertEqual(second_model.calls[0]["documents"], [])
        self.assertEqual(second_model.calls[0]["history"], [])
        self.store = Store(self.path)
        self.store.recover()
        followup = self.accept(3, "두 번째 문단만 바꿔 줘.", first["thread"])
        doc = self.store.context(followup)["documents"][0]
        original_id = doc["revision_ids_latest_first"][0]
        self.run_request(followup, output(change(mode="replace", document_id=doc["id"],
                                                target="둘째 문단은 검증입니다.", replacement="시험 24건을 분류했습니다.",
                                                include_full=True, reason="시험의 범위를 구체화했습니다.")))
        edited = self.store.context(followup)["documents"][0]
        self.assertEqual(edited["body"], text.replace("둘째 문단은 검증입니다.", "시험 24건을 분류했습니다."))
        self.assertFalse(accept(self.store, SCOPE, event(3, "두 번째 문단만 바꿔 줘.", first["thread"])))
        restore = self.accept(4, "앞 버전으로 돌아가자.", first["thread"])
        self.run_request(restore, output(change(mode="restore", document_id=doc["id"], revision_id=original_id)))
        restored = self.store.context(restore)["documents"][0]
        self.assertEqual(restored["body"], text)
        self.assertEqual(len(restored["revision_ids_latest_first"]), 3)
        self.assertEqual(self.store.context(other)["documents"][0]["body"], "다른 스레드의 독립 본문입니다.")

    def test_public_notice_keeps_its_title_across_a_change_of_hours(self):
        case = {"company": "", "role": "", "posting": "", "question": "공구 대여소 이용 안내"}
        request = self.accept(1, "공구 대여소가 오후 6시에 닫는다고 안내문을 써 줘.")
        self.run_request(request, output(change(case=case, body="오후 6시에 닫습니다.")))
        follow = self.accept(2, "오후 5시로 바뀌었어.", request["thread"])
        previous = self.store.context(follow)["documents"][0]
        self.run_request(follow, output(change(case=case, mode="replace", document_id=previous["id"],
                                              target="6시", replacement="5시")))
        current, = self.store.context(follow)["documents"]
        self.assertEqual((current["id"], current["case"], current["body"]),
                         (previous["id"], case, "오후 5시에 닫습니다."))

    def test_explicit_case_cannot_overwrite_other_role(self):
        request = self.accept(1, "기획 문항을 써 줘.")
        self.run_request(request, output(change(body="기획 경험")))
        followup = self.accept(2, "분석 직무 문항도 써 줘.", request["thread"])
        doc = self.store.context(followup)["documents"][0]
        analysis_case = {**doc["case"], "role": "데이터 분석"}
        incorrect = change(document_id=doc["id"], body="분석 경험", case=analysis_case)
        model = self.run_request(followup, output(incorrect), output(change(body="분석 경험", case=analysis_case)))
        self.assertIn("새 문항", model.calls[1]["validation_error"])
        self.assertEqual([doc["body"] for doc in self.store.context(followup)["documents"]],
                         ["기획 경험", "분석 경험"])

    def test_partial_edit_uses_the_explicit_historical_body_and_limits(self):
        original = "이전 도입. 수정 대상. 이전 결론."
        first = self.accept(1, "초안을 써 줘.")
        limit = {"minimum": -1, "maximum": 50, "unit": "characters", "whitespace": "include", "encoding": ""}
        self.run_request(first, output(change(body=original, limit_mode="set", limit=limit)))
        first_doc = self.store.context(first)["documents"][0]
        version_id = first_doc["revision_ids_latest_first"][0]
        followup = self.accept(2, "최신 초안을 새로 써 줘.", first["thread"])
        self.run_request(followup, output(change(document_id=first_doc["id"],
                                                 body="최신 도입. 수정 대상. 최신 결론.", limit_mode="clear")))
        edit = self.accept(3, f"버전 {version_id}에서 수정 대상만 고쳐 줘.", first["thread"])
        self.run_request(edit, output(change(mode="replace", document_id=first_doc["id"], revision_id=version_id,
                                             target="수정 대상.", replacement="바꾼 문장.")))
        current = self.store.context(edit)["documents"][0]
        self.assertEqual(current["body"], "이전 도입. 바꾼 문장. 이전 결론.")
        self.assertEqual(current["limits"], limit)

    def test_partial_edit_rejects_a_different_documents_revision(self):
        first = self.accept(1, "기획과 분석 두 초안을 써 줘.")
        analysis = {**change()["case"], "role": "분석"}
        self.run_request(first, output(change(body="기획 초안."), change(case=analysis, body="분석 초안.")))
        planning, analytics = self.store.context(first)["documents"]
        followup = self.accept(2, "기획 초안을 편집해 줘.", first["thread"])
        invalid_edit = change(mode="replace", document_id=planning["id"],
                              revision_id=analytics["revision_ids_latest_first"][0],
                              target="분석 초안.", replacement="새 초안.")
        model = self.run_request(followup, output(invalid_edit), output(memo="기획 기준 버전을 확인해 주세요."))
        self.assertIn("기준 버전", model.calls[1]["validation_error"])
        self.assertEqual(self.store.context(followup)["documents"], [planning, analytics])

    def test_events_are_filtered_and_two_forms_of_replay_collapse(self):
        self.assertFalse(accept(self.store, SCOPE, event(1, "다른 채널", channel="COTHER")))
        self.assertFalse(accept(self.store, SCOPE, event(1, "다른 사람", user="UOTHER")))
        self.assertFalse(accept(self.store, SCOPE, event(1, "봇", bot_id="BBOT")))
        self.assertFalse(accept(self.store, SCOPE, event(1, "앱", app_id="AOTHER")))
        self.assertFalse(accept(self.store, SCOPE, event(1, "숨김 메시지", hidden=True)))
        self.assertFalse(accept(self.store, SCOPE, {**event(1, "다른 앱"), "api_app_id": "AOTHER"}))
        first = event(1, "<@UBOT> 가 &amp; 나")
        self.assertTrue(accept(self.store, SCOPE, first))
        self.assertFalse(accept(self.store, SCOPE, first))
        self.assertFalse(accept(self.store, SCOPE, {**first, "event_id": "EOTHER"}))
        request = self.store.next_request()
        self.assertEqual(request["text"], "가 & 나")
        self.assertEqual(request["thread"], request["ts"])

    def test_counts_retry_and_preserve_body(self):
        self.assertEqual(measure("가 나\t\n🙂"), 6)
        self.assertEqual(measure("가 나\t\n🙂", "bytes", "exclude"), 10)
        self.assertEqual(measure("가 나\t\n", "bytes", "exclude-spaces", "cp949"), 6)
        limit = {"minimum": 6, "maximum": 8, "unit": "bytes", "whitespace": "exclude", "encoding": "utf-8"}
        item = change(body="가나다", limit_mode="set", limit=limit)
        request = self.accept(1, "전체 본문은 UTF-8 공백 제외 6~8바이트로 써 줘.")
        model = self.run_request(request, output(item), output({**item, "body": "가 나"}))
        self.assertIn("9바이트", model.calls[1]["validation_error"])
        self.assertEqual(self.store.context(request)["documents"][0]["body"], "가 나")
        for _ in range(2):
            post = self.store.next_outbox("pending", 0)
            self.store.delivery(post["id"], "sent")
        self.assertIn("6바이트", self.store.next_outbox("pending", 0)["text"])

    def test_partial_original_must_be_an_exact_supplied_string(self):
        original = "첫 문장. 둘째 문장. 마지막 문장."
        request = self.accept(1, original + " 둘째 문장만 수정해 줘.")
        initial = change(mode="replace", body="다른 첫 문장. 둘째 문장. 마지막 문장.",
                         target="둘째 문장.", replacement="바꾼 문장.")
        model = self.run_request(request, output(initial), output({**initial, "body": original}))
        self.assertIn("그대로", model.calls[1]["validation_error"])
        self.assertEqual(self.store.context(request)["documents"][0]["body"], "첫 문장. 바꾼 문장. 마지막 문장.")

    def test_project_summary_retrieval_stays_within_catalog(self):
        folder = self.root / "Project" / "샘플"
        folder.mkdir(parents=True)
        (folder / "프로젝트정리.md").write_text("시험용 자료", encoding="utf-8")
        request = self.accept(1, "샘플 정리의 경험으로 작성해 줘.")
        model = self.run_request(request, output(sources=["../Private", "샘플"]), output(change(body="초안")))
        self.assertEqual(model.calls[0]["project_catalog"], ["샘플"])
        self.assertEqual(model.calls[1]["project_sources"],
                         [{"path": "Project/샘플/프로젝트정리.md", "text": "시험용 자료", "truncated": False}])

    def test_long_delivery_reconciles_after_response_loss_without_duplicate(self):
        body = ("하나의 긴 문장입니다.\n\n" * 700) + "마지막까지 전달할 문장입니다."
        self.assertEqual("".join(chunks(body)), body)
        request = self.accept(1, "긴 초안")
        self.run_request(request, output(change(body=body)))
        api = FakeSlack(lose_ack=True)
        first = self.store.next_outbox("pending", 100)
        with self.assertLogs("application_writer", level="WARNING"):
            send(self.store, api, SCOPE, first, 100)
        self.assertIsNone(self.store.next_outbox("pending", 101))
        self.store = Store(self.path)
        self.store.recover()
        unknown = self.store.next_outbox("unknown", 106)
        self.assertEqual(api.sent[0]["metadata"], {"event_type": METADATA,
                                                  "event_payload": {"delivery_key": delivery_key(first)}})
        reconcile(self.store, api, SCOPE, unknown, 106)
        api.lose_ack = False
        while post := self.store.next_outbox("pending", 106):
            send(self.store, api, SCOPE, post, 106)
        self.assertEqual("".join(message["text"] for message in api.sent[1:]), body)
        self.assertEqual(len({message["metadata"]["event_payload"]["delivery_key"] for message in api.sent}),
                         len(api.sent))
        self.assertEqual(self.store.status()["delivery_issues"], [])

    def test_uncertain_slack_reply_is_never_reposted_automatically(self):
        request = self.accept(1, "초안")
        self.run_request(request, output(change(body="확정 본문")))
        first = self.store.next_outbox("pending", 0)
        self.store = Store(self.path)
        self.store.recover()
        api = FakeSlack()
        reconcile(self.store, api, SCOPE, self.store.next_outbox("unknown", 1), 1)
        self.assertIsNone(self.store.next_outbox("pending", 100))
        self.assertEqual(self.store.status()["delivery_issues"][0]["id"], first["id"])
        self.assertEqual(api.sent, [])

    @unittest.skipUnless(os.environ.get("APPLICATION_WRITER_LIVE_TEST") == "1", "Codex CLI 실연결 전용")
    def test_actual_codex_cli_uses_team_only_evidence(self):
        text = """가상 기업 느티운영의 운영 지원 직무 문항입니다. '관련 프로젝트 경험을 기술하세요.'
사용자 설명에서 확인된 내용은 반납 프로젝트에서 팀 전체가 운영 접수 120건을 처리했다는 사실 하나입니다.
개인 역할은 아직 확인하지 못했습니다. 팀 성과를 팀 기준으로 포함해 45~120자 초안을 주고, 본인 역할은 검토 메모에서 질문해 주세요."""
        request = self.accept(1, text)
        Writer(self.store, Codex({"command": "codex", "timeout_seconds": 150}, self.root), self.root).process(request)
        doc = self.store.context(request)["documents"][0]
        body = doc["body"]
        self.assertTrue(45 <= len(body) <= 120)
        self.assertIn("120건", body)
        self.assertRegex(body.split(",")[0], r"팀(?: 전체|은|이|에서는|에서)")
        self.assertNotIn("제가", body)
        self.assertNotIn("저는", body)
        self.assertNotIn("직접", body)
        with self.store.db() as db:
            memo = db.execute("SELECT memo FROM requests WHERE id=?", (request["id"],)).fetchone()[0]
        self.assertRegex(memo, r"역할|기여|담당|맡")
        print(f"실제 Codex CLI 팀 성과 검증 ({len(body)}자)\n{body}")


if __name__ == "__main__":
    unittest.main()
