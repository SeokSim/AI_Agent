from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from Agent.Common.mention_meeting import MentionMeeting, mentions
from Agent.Common.meeting_documents import MeetingDocuments
from Agent.Common.meeting_material import write_paper
from Agent.Records_Coordinator.contracts import Uncertain, digest
from Agent.Records_Coordinator.meetings import permalink
from Agent.Records_Coordinator.notion import stored_text


LEAD = {"app_id": "A1", "bot_id": "B1", "bot_user_id": "U1"}
POLICY = {"app_id": "A2", "bot_id": "B2", "bot_user_id": "U2"}
ROLES = {"Project_Lead": LEAD, "Policy_Manager": POLICY}
HUMAN = "U99"
ROOT = "1795839240.100000"
SECOND = "1795839241.200000"
THIRD = "1795839242.300000"


class Slack:
    def __init__(self):
        self.messages = []
        self.posts = []
        self.identity = LEAD
        self.drop_response = False
        self.private = True

    def conversations_info(self, channel):
        return {"channel": {"id": channel, "is_private": self.private}}

    def conversations_replies(self, channel, ts, *, oldest=None, latest=None, **kwargs):
        return {"messages": [m for m in sorted(self.messages, key=lambda msg: msg["ts"]) if (m.get("thread_ts") or m["ts"]) == ts
                             and (oldest is None or m["ts"] >= oldest) and (latest is None or m["ts"] <= latest)]}

    def chat_postMessage(self, **message):
        newest = max(int(item["ts"].split(".")[0]) for item in self.messages)
        ts = f"{newest+1}.900000"
        self.posts.append({**message, "user": self.identity["bot_user_id"], "bot_id": self.identity["bot_id"],
                           "app_id": self.identity["app_id"], "type": "message", "ts": ts})
        self.messages.append(self.posts[-1])
        if self.drop_response:
            raise TimeoutError()
        return {"ts": ts}


class MemoryNotion:
    parent = "parent"

    def __init__(self):
        self.pages = {}
        self.sections = {}
        self.lose_create = False
        self.lose_append = False

    def children(self, parent):
        if parent == self.parent:
            return [{"id": key, "type": "child_page", "child_page": {"title": title}}
                    for key, (title, _) in self.pages.items()]
        main = {"id": parent, "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": self.pages[parent][1]}]}}
        return [main, *self.sections[parent]]

    def request(self, method, path, data=None):
        if method == "GET":
            key = path.split("/")[-1]
            return {"id": key, "url": "https://www.notion.so/" + key, "parent": {"page_id": self.parent}}
        if method == "PATCH" and path.endswith("/children"):
            page = path.split("/")[1]
            for block in data["children"]:
                block = json.loads(json.dumps(block))
                block["id"] = f"{1000 + len(self.sections[page]):032x}"
                for span in block["paragraph"]["rich_text"]:
                    span["plain_text"] = span["text"]["content"]
                self.sections[page].append(block)
            if self.lose_append:
                self.lose_append = False
                raise Uncertain("문단 추가 응답 유실")
            return {"results": self.sections[page][-1:]}
        key = f"{len(self.pages) + 1:032x}"
        title = data["properties"]["title"]["title"][0]["text"]["content"]
        text = "".join(x["text"]["content"] for x in data["children"][0]["paragraph"]["rich_text"])
        self.pages[key] = (title, text)
        self.sections[key] = []
        if self.lose_create:
            self.lose_create = False
            raise Uncertain("응답 유실")
        return {"id": key}

    def update(self, block, text):
        self.pages[block] = (self.pages[block][0], text)


class MeetingTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.registry = self.dir / "rooms.json"
        self.project_db = self.dir / "projects.sqlite3"
        self.documents = MeetingDocuments(self.dir / "documents.sqlite3")
        self.registry.write_text(json.dumps({"team_id": "T1", "user_id": HUMAN, "roles": ROLES,
                                             "channels": {"C1": list(ROLES), "C2": ["Policy_Manager"]}}))
        self.client = Slack()
        self.calls = []
        self.answer = {"reply": "두 시간을 먼저 쓰는 쪽을 권합니다.", "ask_role": "", "question": ""}

    def engine(self, role="Project_Lead"):
        def respond(*args):
            self.calls.append(args)
            return self.answer
        return MentionMeeting(role, self.dir / role, self.client, {**ROLES[role], "team_id": "T1",
                              "channel_id": "C99", "user_id": HUMAN}, registry_path=self.registry,
                              projects_path=self.project_db, respond=respond, documents=self.documents)

    @staticmethod
    def event(message, app="A1"):
        return {"type": "event_callback", "team_id": "T1", "api_app_id": app, "event": message}

    def person(self, text, *, ts=ROOT, channel="C1", thread=None):
        msg = {"type": "message", "user": HUMAN, "ts": ts, "channel": channel, "text": text}
        if thread:
            msg["thread_ts"] = thread
        self.client.messages.append(msg)
        return msg

    def pump(self, engine):
        for _ in range(8):
            if not engine.process_next():
                break
        else:
            self.fail("queue did not drain")

    def test_thread_question_receives_role_view_with_prior_user_and_agent_words(self):
        engine = self.engine()
        self.person("지금은 한 시간만 쓸 수 있어.")
        self.client.messages.append({"app_id": "A2", "bot_id": "B2", "user": "U2", "ts": SECOND,
                                     "thread_ts": ROOT, "text": "계약 검토에 20분이 듭니다."})
        message = self.person("<@U1> 이견이 있으면 알려줘.", ts=THIRD, thread=ROOT)
        self.assertTrue(engine.accept(self.event(message)))
        self.assertTrue(engine.accept(self.event({**message, "type": "app_mention"})))
        self.pump(engine)
        self.assertEqual(len(self.client.posts), 1)
        self.assertEqual(self.client.posts[0]["thread_ts"], ROOT)
        self.assertEqual([m["speaker"] for m in self.calls[0][1]], ["사용자", "Policy_Manager", "사용자"])
        self.assertTrue(engine.accept(self.event(message)))
        self.pump(self.engine())
        self.assertEqual(len(self.client.posts), 1)

    def test_work_survives_restart_and_shares_verified_paper_after_ack(self):
        engine = self.engine()
        # A classifier error must never turn a real commitment into a finished chat.
        self.answer.update(mode="chat", reply="자료를 확인하겠습니다.")
        event = self.event(self.person("<@U1> 파일 제목 기준을 정리해줘"))
        engine.accept(event)
        self.assertTrue(engine.process_next())
        self.assertTrue(engine.process_next())
        self.assertEqual(len(self.client.posts), 1)
        engine = self.engine()
        engine.research = lambda *args: {"topic": "파일명 기준", "heading": "검색할 수 있는 제목",
            "summary": "주제와 쓰임을 제목에 넣습니다.", "body": "주제와 쓰임을 제목에 넣어 나중에 찾습니다.",
            "missing": "", "evidence": [{"source": 0, "quote": "파일 제목 기준"}]}
        self.assertTrue(engine.process_next())
        notion = MemoryNotion()
        notion.lose_create = True
        self.assertTrue(self.documents.publish("T1", notion, lambda _: True))
        self.assertEqual(len(self.client.posts), 1)
        with self.documents.db() as db:
            db.execute("UPDATE submissions SET due=0")
        self.assertTrue(self.documents.publish("T1", notion, lambda _: True))
        page = next(iter(notion.pages))
        self.assertIn("나중에 찾습니다", stored_text(notion.sections[page][0]))
        self.pump(engine)
        engine.accept(event)
        self.pump(self.engine())
        self.assertEqual(len(self.client.posts), 2)
        self.assertIn("https://www.notion.so/", self.client.posts[-1]["text"])
        self.assertIn("#" + notion.sections[page][0]["id"], self.client.posts[-1]["text"])
        self.assertTrue(self.client.posts[-1]["text"].startswith("[기록 완료]"))
        self.assertEqual(self.client.posts[-1]["metadata"]["event_payload"]["stage"], "result")
        self.assertEqual(len(notion.pages), 1)

    def test_close_after_many_speakers_updates_the_same_page_and_preserves_notes(self):
        engine = self.engine()
        self.person("<@U1> <@U2> 이름 기준을 논의하자")
        end = self.person("그럼 회의를 마치자", ts=THIRD, thread=ROOT)
        self.assertTrue(engine.accept(self.event(end)))
        self.assertFalse(self.engine("Policy_Manager").accept(self.event(end, "A2")))
        notion = MemoryNotion()
        for role, kind, ts, heading, body in (("Policy_Manager", "material", ROOT, "검색 기준", "역할 의견과 근거"),
                ("Project_Lead", "minutes", THIRD, "제목 기준 회의록", "주제와 담당을 쓰자는 의견을 논의했다.")):
            self.documents.submit("T1", "C1", ROOT, ts, role, "scope", {"kind": kind, "topic": "이름 기준",
                                  "heading": heading, "body": body})
            self.documents.publish("T1", notion, lambda _: True)
        self.assertEqual(len(notion.pages), 1)
        title, text = next(iter(notion.pages.values()))
        self.assertNotIn(ROOT, title)
        self.assertIn("회의 정리\n\n제목 기준 회의록", text)
        sections = next(iter(notion.sections.values()))
        self.assertIn("역할 의견과 근거", stored_text(sections[0]))
        self.assertIn("주제와 담당", stored_text(sections[1]))
        self.assertTrue(all("#" + block["id"] in text for block in sections))

    def test_lost_role_block_response_recovers_same_anchor_and_preserves_user_blocks(self):
        notion = MemoryNotion()
        notion.lose_append = True
        doc = {"kind": "material", "topic": "운영 기준", "heading": "조건 확인", "body": "기존 기준을 유지합니다."}
        first = self.documents.submit("T1", "C1", ROOT, ROOT, "Project_Lead", "scope", doc)
        self.documents.publish("T1", notion, lambda _: True)
        self.assertEqual(self.documents.receipt(first)["state"], "pending")
        page = next(iter(notion.pages))
        note = {"id": "manual", "type": "paragraph", "paragraph": {"rich_text": [{"plain_text": "사람이 쓴 메모"}]}}
        notion.sections[page].insert(0, note)
        with self.documents.db() as db:
            db.execute("UPDATE submissions SET due=0")
        queue = MeetingDocuments(self.documents.path)
        queue.publish("T1", notion, lambda _: True)
        second = queue.submit("T1", "C1", ROOT, SECOND, "Policy_Manager", "scope", doc)
        queue.publish("T1", notion, lambda _: True)
        self.assertEqual(queue.submit("T1", "C1", ROOT, ROOT, "Project_Lead", "scope", doc), first)
        self.assertFalse(queue.publish("T1", notion, lambda _: True))
        self.assertEqual(len(notion.pages), 1)
        self.assertEqual(len(notion.sections[page]), 3)
        self.assertEqual(notion.sections[page][0], note)
        self.assertNotEqual(queue.receipt(first)["url"], queue.receipt(second)["url"])
        self.assertEqual(notion.pages[page][1].count("slack.com/archives"), 1)

    def test_existing_one_block_page_migrates_old_evidence_only_after_prior_text_is_verified(self):
        notion = MemoryNotion()
        page = "a" * 32
        title = "공통 기준 — 회의 자료와 회의록"
        source = permalink("C1", ROOT)
        legacy_body = "과거 근거 문장\n사용자 · " + permalink("C1", SECOND)
        legacy = title + "\n\n역할별 검토 자료\n\nPolicy_Manager · 기준\n" + legacy_body + "\n\n회의 원문\n" + source
        notion.pages[page], notion.sections[page] = (title, legacy), []
        old = {"role": "Policy_Manager", "ts": ROOT, "kind": "material", "heading": "기준", "body": legacy_body}
        state = {"page": page, "url": "https://www.notion.so/" + page, "written": digest(legacy),
                 "title": title, "content": legacy, "entries": {"old": old}}
        with self.documents.db() as db:
            db.execute("INSERT INTO pages VALUES(?,?,?,?)", ("T1", "C1", ROOT, json.dumps(state)))
        doc = {"kind": "material", "topic": "공통 기준", "heading": "새 확인", "body": "새로 읽은 근거 문장"}
        key = self.documents.submit("T1", "C1", ROOT, SECOND, "Project_Lead", "scope", doc)
        edited = legacy.replace("과거 근거 문장", "사용자 정정")
        notion.pages[page] = (title, edited)
        self.documents.publish("T1", notion, lambda _: True)
        self.assertEqual(self.documents.receipt(key)["state"], "blocked")
        self.assertEqual(notion.pages[page][1], edited)
        self.assertFalse(notion.sections[page])
        notion.pages[page] = (title, legacy)
        with self.documents.db() as db:
            db.execute("UPDATE submissions SET state='pending' WHERE id=?", (key,))
        self.documents.publish("T1", notion, lambda _: True)
        self.assertEqual(self.documents.receipt(key)["state"], "saved")
        self.assertEqual(len(notion.pages), 1)
        self.assertEqual(len(notion.sections[page]), 2)
        body = "\n".join(stored_text(block) for block in notion.sections[page])
        self.assertIn("과거 근거 문장", body)
        self.assertIn("새로 읽은 근거 문장", body)
        self.assertNotIn(permalink("C1", SECOND), body)
        self.assertEqual(notion.pages[page][1].count(source), 1)

    def test_scope_withdrawal_and_unverified_evidence_do_not_publish(self):
        key = self.documents.submit("T1", "C1", ROOT, ROOT, "Project_Lead", "old", {})
        notion = MemoryNotion()
        self.documents.publish("T1", notion, lambda _: False)
        self.assertFalse(notion.pages)
        self.assertEqual(self.documents.receipt(key)["state"], "blocked")
        draft = dict(topic="이름", heading="의견", body="제안", summary="요약", missing="",
                     evidence=[{"source": 0, "quote": "원문에 없는 말"}])
        with self.assertRaises(RuntimeError):
            write_paper("Project_Lead", "material", [{"name": "사용자", "text": "어때?", "url": "ref"}],
                        "검토", lambda *args: draft)

    def test_missing_source_yields_specific_followup_no_document(self):
        engine = self.engine()
        self.answer.update(mode="material")
        engine.accept(self.event(self.person("<@U1> 이 첨부와 기준 비교해줘")))
        from Agent.Common.meeting_material import MissingMaterial
        with patch.object(engine, "build_document", side_effect=MissingMaterial("비교할 계약서 원본이 필요합니다.")):
            self.pump(engine)
        self.assertEqual(len(self.client.posts), 2)
        self.assertIn("계약서 원본", self.client.posts[1]["text"])
        with self.documents.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM submissions").fetchone()[0], 0)

    def test_chat_only_stays_in_slack_and_close_waits_for_promised_work(self):
        engine = self.engine()
        self.answer.update(mode="material")
        engine.accept(self.event(self.person("<@U1> 슬랙에서만 얘기하자")))
        self.pump(engine)
        self.assertEqual(self.client.posts[0]["metadata"]["event_payload"]["stage"], "opinion")
        msg = self.person("회의록 정리해 줘", ts=THIRD, thread=ROOT)
        self.assertTrue(engine.accept(self.event(msg)))
        row = {"team": "T1", "channel": "C1", "thread": ROOT, "ts": SECOND}
        self.documents.track(row, "Policy_Manager", True)
        self.pump(engine)
        with engine.db() as db:
            self.assertEqual(db.execute("SELECT state FROM turns WHERE ts=?", (THIRD,)).fetchone()[0], "working")
            db.execute("UPDATE turns SET due=0")
        self.documents.track(row, "Policy_Manager", False)
        draft = {"kind": "minutes", "topic": "파일명 기준", "heading": "논의", "body": "### 회의 배경\n실제 의견",
                 "summary": "파일명 기준을 논의했습니다.", "missing": ""}
        with patch.object(engine, "build_document", return_value=draft):
            engine.process_next()
        notion = MemoryNotion()
        self.documents.publish("T1", notion, lambda _: True)
        self.pump(engine)
        self.assertNotIn("###", next(iter(notion.pages.values()))[1])
        self.assertIn("파일명 기준을 논의했습니다", self.client.posts[-1]["text"])

    def test_direct_multiple_mentions_each_responds_once_without_recrossing(self):
        message = self.person("<@U1> <@U2> 어디에서 시작할까요?")
        self.answer.update(ask_role="Policy_Manager", question="어떻게 볼까요?")
        for role in ROLES:
            engine = self.engine(role)
            self.client.identity = ROLES[role]
            self.assertTrue(engine.accept(self.event(message, ROLES[role]["app_id"])))
            self.pump(engine)
        self.assertEqual([post["metadata"]["event_payload"]["to"] for post in self.client.posts], ["", ""])
        self.assertEqual([post["thread_ts"] for post in self.client.posts], [ROOT, ROOT])

    def test_named_handoff_checks_actual_human_and_trusted_bot_and_stops_at_one_hop(self):
        lead, policy = self.engine(), self.engine("Policy_Manager")
        human = self.person("<@U1> 정책 담당에게 기준도 물어봐.")
        self.answer.update(ask_role="Policy_Manager", question="예외 기준이 뭔가요?")
        self.assertTrue(lead.accept(self.event(human)))
        self.pump(lead)
        handoff = self.client.posts[0]
        self.assertIn("<@U2>", handoff["text"])
        self.assertTrue(policy.accept(self.event(handoff, "A2")))
        meta_event = {"type": "message_metadata_posted", "team_id": "T1", "app_id": "A1", "channel_id": "C1",
                      "message_ts": handoff["ts"], "metadata": handoff["metadata"]}
        self.assertTrue(policy.accept(self.event(meta_event, "A2")))
        self.answer.update(ask_role="Project_Lead", question="또 물어보겠습니다.")
        self.client.identity = POLICY
        self.pump(policy)
        self.assertEqual(len(self.client.posts), 2)
        self.assertEqual(self.calls[-1][3], False)
        self.assertNotIn("<@U1>", self.client.posts[-1]["text"])
        self.assertFalse(lead.accept(self.event(self.client.posts[-1])))

    def test_rejects_quoted_mention_unauthorized_sender_channel_and_replaced_original(self):
        engine = self.engine()
        self.assertEqual(mentions("`<@U1>`\n> <@U2>\n<@U3>"), {"U3"})
        msg = self.person("<@U1> 의견?")
        for variant in ({"user": "U3"}, {"channel": "C2"}, {"channel": "C4"}, {"app_id": "A8"},
                        {"bot_id": "B2", "app_id": "A3"}, {"subtype": "message_changed"}):
            self.assertFalse(engine.accept(self.event({**msg, **variant})))
        self.assertTrue(engine.accept(self.event(msg)))
        self.client.messages[0] = {**msg, "user": "U3"}
        self.pump(engine)
        self.assertFalse(self.client.posts)

    def configure_review_relay(self):
        data = json.loads(self.registry.read_text())
        data["chatgpt_review"] = {"channel_id": "C1", "app_id": "A8"}
        data["channels"]["C3"] = list(ROLES)
        self.registry.write_text(json.dumps(data))

    def test_relay_is_opt_in_and_only_addresses_lead_in_the_registered_room(self):
        lead = self.engine()
        policy = self.engine("Policy_Manager")
        message = self.person("<@U1> <@U2> 의견을 요청해줘\n보낸 앱 <@U8>")
        message["app_id"] = "A8"
        self.assertFalse(lead.accept(self.event(message)))
        self.configure_review_relay()
        for variant in ({"user": "U9"}, {"app_id": "A9"}, {"bot_id": "B9"}, {"hidden": True},
                        {"edited": {"user": HUMAN}}, {"subtype": "message_changed"}, {"channel": "C3"},
                        {"text": "무엇이 좋을까?\n> <@U1>"}, {"text": "<@U1> 프로젝트 승인 P 안건"},
                        {"text": "<@U1> 회의 상태\n보낸 앱 <@U8>"}, {"text": "<@U1> 결정 Q-123-1 A"}):
            with self.subTest(variant=variant):
                self.assertFalse(lead.accept(self.event({**message, **variant})))
        self.assertFalse(policy.accept(self.event(message, "A2")))
        with closing(sqlite3.connect(self.project_db)) as db, db:
            db.execute("CREATE TABLE lead_meetings(channel,thread)")
            db.execute("INSERT INTO lead_meetings VALUES('C1',?)", (ROOT,))
        self.assertFalse(lead.accept(self.event(message)))

    def test_relay_history_is_revalidated_and_duplicate_events_only_start_one_review(self):
        self.configure_review_relay()
        lead = self.engine()
        message = self.person("<@U1> 정책 담당에게 사전자료 검토를 부탁해줘.")
        message["app_id"] = "A8"
        self.assertTrue(lead.accept(self.event(message)))
        self.client.messages[0] = {**message, "edited": {"user": HUMAN}}
        self.pump(lead)
        self.assertFalse(self.calls)
        next_message = self.person("<@U1> 사전자료의 예외 기준을 물어줘.\n보낸 앱 <@U8>", ts=SECOND, thread=ROOT)
        next_message["app_id"] = "A8"
        for kind in ("message", "app_mention"):
            self.assertTrue(lead.accept(self.event({**next_message, "type": kind})))
        self.answer.update(ask_role="Policy_Manager", question="어떤 예외를 둬야 하나요?")
        self.pump(lead)
        self.pump(self.engine())
        self.assertEqual(len(self.client.posts), 1)
        handoff = self.client.posts[0]
        self.assertEqual(handoff["metadata"]["event_payload"]["origin"], SECOND)
        policy = self.engine("Policy_Manager")
        self.client.identity = POLICY
        self.answer.update(ask_role="", question="")
        self.assertTrue(policy.accept(self.event(handoff, "A2")))
        self.pump(policy)
        self.assertEqual(len(self.client.posts), 2)
        self.assertEqual(self.calls[-1][0], "Policy_Manager")
        self.assertIn({"speaker": "사용자", "text": next_message["text"]}, self.calls[-1][1])

    def test_relay_must_still_match_the_app_in_history_and_a_private_room(self):
        self.configure_review_relay()
        lead = self.engine()
        message = self.person("<@U1> 의견을 줘.")
        message["app_id"] = "A8"
        self.assertTrue(lead.accept(self.event(message)))
        del message["app_id"]
        self.pump(lead)
        self.assertFalse(self.calls)
        later = self.person("<@U1> 다른 기준도 확인해줘.", ts=SECOND, thread=ROOT)
        later["app_id"] = "A8"
        self.assertTrue(lead.accept(self.event(later)))
        self.client.private = False
        self.pump(lead)
        self.assertFalse(self.calls)
        self.assertFalse(self.client.posts)

    def test_recovery_observes_posted_opinion_after_lost_response_without_reposting(self):
        engine = self.engine()
        self.client.drop_response = True
        engine.accept(self.event(self.person("<@U1> 도움 필요해.")))
        self.pump(engine)
        recovered = self.engine()
        with recovered.db() as db:
            self.assertEqual(db.execute("SELECT state FROM turns").fetchone()[0], "unknown")
            db.execute("UPDATE turns SET due=0")
        self.pump(recovered)
        self.assertEqual(len(self.client.posts), 1)
        with recovered.db() as db:
            self.assertEqual(db.execute("SELECT state FROM turns").fetchone()[0], "sent")

    def test_project_uses_actual_approved_roster_and_rechecks_before_delivery(self):
        engine = self.engine("Policy_Manager")
        with closing(sqlite3.connect(self.project_db)) as db, db:
            db.execute("CREATE TABLE lead_projects(team,channel,phase,body)")
            db.execute("INSERT INTO lead_projects VALUES('T1','C5','ready',?)", (json.dumps({
                "active_users": [HUMAN], "verified": {"Policy_Manager": POLICY}}),))
        msg = self.person("<@U2> 새 프로젝트 질문", channel="C5")
        self.assertTrue(engine.accept(self.event(msg, "A2")))
        self.assertTrue(engine.process_next())
        with closing(sqlite3.connect(self.project_db)) as db, db:
            db.execute("UPDATE lead_projects SET phase='review'")
        self.pump(engine)
        self.assertFalse(self.client.posts)

    def test_channel_made_public_stops_a_queued_response(self):
        engine = self.engine()
        engine.accept(self.event(self.person("<@U1> 의견 부탁.")))
        self.client.private = False
        self.pump(engine)
        self.assertFalse(self.client.posts)

    def test_single_addressee_replies_without_repeated_mentions_across_restart_and_delivery_duplicates(self):
        lead = self.engine()
        lead.accept(self.event(self.person("<@U1> 한 시간만 쓰면 어때?")))
        self.pump(lead)
        # Existing rooms with only sent receipts from the earlier worker release must work too.
        with lead.db() as db:
            db.execute("DELETE FROM thread_address")
        revived = self.engine()
        msg = self.person("근거를 먼저 검토해 보자. 그러면 시간이 얼마나 들어?", ts=THIRD, thread=ROOT)
        self.assertTrue(revived.accept(self.event(msg)))
        self.assertTrue(revived.accept(self.event(msg)))
        self.assertFalse(self.engine("Policy_Manager").accept(self.event(msg, "A2")))
        self.pump(revived)
        self.assertEqual(len(self.client.posts), 2)
        self.assertEqual(self.calls[-1][1][-1]["text"], msg["text"])
        self.assertEqual(self.calls[-1][1][-2]["speaker"], "Project_Lead")
        self.assertEqual(self.client.posts[-1]["thread_ts"], ROOT)

    def test_new_explicit_role_supersedes_previous_speaker_and_multi_clears_selection(self):
        lead, policy = self.engine(), self.engine("Policy_Manager")
        lead.accept(self.event(self.person("<@U1> 첫 질문")))
        self.pump(lead)
        msg = self.person("<@U2> 같은 안건에서 정책상 생각은?", ts=THIRD, thread=ROOT)
        self.assertFalse(lead.accept(self.event(msg)))
        self.assertTrue(policy.accept(self.event(msg, "A2")))
        self.client.identity = POLICY
        self.pump(policy)
        follow = self.person("반대로 보면 어때?", ts="1795839245.500000", thread=ROOT)
        self.assertFalse(lead.accept(self.event(follow)))
        self.assertTrue(policy.accept(self.event(follow, "A2")))
        self.pump(policy)
        self.assertEqual(self.calls[-1][0], "Policy_Manager")
        both = self.person("<@U1> <@U2> 둘 다 다시 봐 줘.", ts="1795839248.800000", thread=ROOT)
        for name, target in (("Project_Lead", lead), ("Policy_Manager", policy)):
            self.client.identity = ROLES[name]
            self.assertTrue(target.accept(self.event(both, ROLES[name]["app_id"])))
            self.pump(target)
        last = self.person("이제 이유를 더 얘기해보자", ts="1795839255.500000", thread=ROOT)
        for name, target in (("Project_Lead", lead), ("Policy_Manager", policy)):
            self.assertFalse(target.accept(self.event(last, ROLES[name]["app_id"])))
        self.assertEqual(len(self.client.posts), 5)

    def test_missed_redirect_cannot_forge_sole_address_on_readback_and_formal_traffic_is_reserved(self):
        lead = self.engine()
        lead.accept(self.event(self.person("<@U1> 첫 질문")))
        self.pump(lead)
        self.person("<@U1> <@U2> 모두 의견 줘.", ts=THIRD, thread=ROOT)  # missed by this worker
        follow = self.person("이미 확인했어.", ts="1795839245.500000", thread=ROOT)
        self.assertTrue(lead.accept(self.event(follow)))
        self.pump(lead)
        self.assertEqual(len(self.client.posts), 1)
        for text in ("결정 Q-1795839240100000-1 직접 <@U1>과 함께 진행", "회의 상태",
                     "회의 테스트\n목표: <@U1>의 검토\n결정: 범위"):
            self.assertFalse(lead.accept(self.event({**follow, "text": text})))
        with closing(sqlite3.connect(self.project_db)) as db, db:
            db.execute("CREATE TABLE lead_meetings(channel,thread)")
            db.execute("INSERT INTO lead_meetings VALUES('C1',?)", (ROOT,))
        self.assertFalse(lead.accept(self.event(follow)))


if __name__ == "__main__":
    unittest.main()
