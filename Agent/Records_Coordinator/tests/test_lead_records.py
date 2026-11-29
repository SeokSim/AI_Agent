from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import json
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from Agent.Common.display_numbers import DisplayNumbers
from Agent.Common.slack_reply import slack_reply
from Agent.Project_Lead.meeting_store import SCHEMA
from Agent.Records_Coordinator.contracts import QUESTION, Review, Scope, Sender, Uncertain
from Agent.Records_Coordinator.lead_approvals import LeadApprovals
from Agent.Records_Coordinator.lead_records import REPLY, REQUEST, issued_meeting_numbers
from Agent.Records_Coordinator.meetings import permalink
from Agent.Records_Coordinator.notion import Notion
from Agent.Records_Coordinator.slack_runtime import Worker
from Agent.Records_Coordinator.storage import Store
from Agent.Records_Coordinator.tests.test_records_coordinator import FakeNotion, FakeSheets, FakeSlack, ts


CHANNEL = "CPROJECT"
PROJECT = "PM-DEMO"
ROOT = ts(1)
AGENDA = f"M-{CHANNEL}-{ROOT.replace('.', '')}"


class ProjectSlack(FakeSlack):
    project_members = {"UOWN", "ULEAD", "UOWNER"}

    def thread(self, key, *, channel=None):
        if channel != CHANNEL:
            raise ValueError("unexpected channel")
        return super().thread(key)

    def check_project(self, channel, lead_user, *, name=None, allowed=None):
        if (channel, lead_user) != (CHANNEL, "ULEAD"):
            raise ValueError("unexpected project")
        if allowed is not None and (name != "approved-project" or self.project_members - allowed):
            raise Review("unexpected live channel or member")

    def post(self, thread, text, key, *, channel=None, wire=None):
        reply = {"ts": ts(9000 + len(self.posts)), "thread_ts": thread, "channel": channel,
                 "bot_id": self.bot, "text": text, "metadata": wire}
        self.posts.append(reply)
        self.add(reply)
        return {"ts": reply["ts"], "channel": channel}


class HomeNotion(FakeNotion):
    parent, meeting_data_source_id = "old-parent", "catalog"
    sync_meeting_properties = Notion.sync_meeting_properties

    def __init__(self):
        super().__init__()
        self.patches, self.reads = [], 0
        self.lose_patch = False
        self.edit_before_read = {}
        self.properties = {name: {"type": "rich_text", "rich_text": []}
                           for name in ("PJ 번호", "안건 번호", "한 줄 요약")}
        self.properties["원본 URL"] = {"type": "url", "url": permalink(CHANNEL, ROOT)}

    def request(self, method, path, data=None):
        key = path.removeprefix("pages/")
        assert key in self.pages
        if method == "GET":
            self.reads += 1
            self.properties.update(self.edit_before_read.pop(self.reads, {}))
        elif method == "PATCH":
            self.patches.append(set(data["properties"]))
            for name, encoded in data["properties"].items():
                self.properties[name]["rich_text"] = [
                    {**span, "plain_text": span["text"]["content"]} for span in encoded["rich_text"]]
            if self.lose_patch:
                self.lose_patch = False
                raise Uncertain("property response lost")
        return {"id": key, "parent": {"data_source_id": self.meeting_data_source_id},
                "properties": deepcopy(self.properties)}


class LeadRecordsTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.db = Path(work.name) / "records.sqlite3"
        self.scope = Scope.read({
            "slack": {"team_id": "TTEST", "app_id": "AREC", "channel_id": "CRECORD", "channel_name": "agent-records",
                      "user_id": "UOWNER"},
            "records": {"approved": True, "review_branch": "codex/records", "sheet_tab": "기록",
                        "spreadsheet_id": "example_dedicated_sheet_id", "notion_parent_id": "00000000000000000000000000000001"},
            "senders": {"BLEAD": {"role": "Project_Lead"}},
            "lead_projects": {PROJECT: {"channel_id": CHANNEL, "lead_app_id": "ALEAD", "lead_user_id": "ULEAD",
                                        "lead_bot_id": "BLEAD"}},
        })
        self.notion, self.sheets, self.slack = FakeNotion(), FakeSheets(), ProjectSlack()
        self.slack.add({"ts": ROOT, "text": "회의 합성 시험", "user": "UOWNER"})
        self.restart()

    def restart(self):
        self.store = Store(self.db)
        approvals = LeadApprovals(self.scope, self.lead_db) if self.scope.lead_approval else None
        self.worker = Worker(self.scope, self.store, self.slack, None, self.sheets, None, self.notion, approvals=approvals)

    def approval_database(self, *, phase="ready", roles=("Records_Coordinator",), recorder="UOWN", proposer="UOWNER",
                          keep_explicit=False):
        self.lead_db = self.db.with_name("lead.sqlite3")
        self.scope = replace(self.scope, lead_projects=self.scope.lead_projects if keep_explicit else {},
                             lead_approval={"hub_channel_id": "CHUB", "lead_app_id": "ALEAD", "lead_bot_id": "BLEAD",
                                            "lead_user_id": "ULEAD"})
        proposal = {"project": PROJECT, "name": "approved-project", "existing": CHANNEL,
                    "roles": roles, "users": ["UOWNER"]}
        binding = {**proposal, "approval": "P-123", "hub_thread": ts(100), "owner": "UOWNER",
                   "approval_url": permalink("CHUB", ts(101)), "active_users": ["UOWNER"],
                   "verified": {"Records_Coordinator": {"app_id": "AREC", "bot_id": "BOWN", "bot_user_id": recorder}}}
        with closing(sqlite3.connect(self.lead_db)) as lead, lead:
            lead.executescript(SCHEMA)
            lead.execute("INSERT OR REPLACE INTO lead_project_proposals VALUES(?,?,?,?)",
                         ("P-123", ts(100), proposer, json.dumps(proposal)))
            lead.execute("INSERT OR REPLACE INTO lead_projects VALUES(?,?,?,?,?,?)",
                         (PROJECT, "TTEST", "approved-project", CHANNEL, phase, json.dumps(binding)))
        self.restart()

    def add_handoff(self, version, *, confirmed="첫 선택", choice="A", envelope_id=None, patch=None,
                    option_lines="A · 첫 선택\nB · 두 번째 선택", rich_text=False):
        qts, dts, rts = (ts(version * 10 + i) for i in range(3))
        qid = f"Q-1234-{version}"
        actual = "범위를 어떻게 정할까요?"
        origin = {"type": "message", "channel": CHANNEL, "thread_ts": ROOT, "user": "ULEAD",
                  "bot_id": "BLEAD", "app_id": "ALEAD"}
        question_text = f"{actual}\n{option_lines}"
        body = {"text": question_text}
        if rich_text:
            body = {"text": " ".join(question_text.splitlines()), "blocks": slack_reply(question_text)["blocks"]}
        self.slack.add({**origin, "ts": qts, **body,
                        "metadata": {"event_type": QUESTION, "event_payload": {
                            "id": qid, "question": actual, "schema": "records.meeting.question/v1",
                            "project_id": PROJECT, "agenda_id": AGENDA, "thread_ts": ROOT}}})
        self.slack.add({"ts": dts, "thread_ts": ROOT, "text": f"결정 {qid} {choice}", "user": "UOWNER"})
        payload = {"role": "Records_Coordinator", "sender_role": "Project_Lead", "recipient_app_id": "AREC",
                   "project_id": PROJECT, "agenda_id": AGENDA, "request_id": f"{AGENDA}-record-{version}",
                   "channel_id": CHANNEL, "thread_ts": ROOT, "thread_url": permalink(CHANNEL, ROOT),
                   "question_id": qid, "question_url": permalink(CHANNEL, qts), "decision_url": permalink(CHANNEL, dts),
                   "decision_text": confirmed, "decision_version": version, **(patch or {})}
        event = {**origin, "ts": rts, "metadata": {"event_type": REQUEST, "event_payload": payload}}
        self.slack.add(event)
        return {"event_id": envelope_id or f"EvTest{version}", "type": "event_callback", "team_id": "TTEST",
                "api_app_id": "AREC", "event": event}

    def test_same_page_v2_with_one_history_row_per_version(self):
        first = self.add_handoff(1)
        self.worker.intake(first)
        self.assertTrue(self.worker.process())
        key = next(iter(self.notion.pages))
        original = self.notion.pages[key]
        second = self.add_handoff(2, confirmed="수정한 범위", choice="직접 수정한 범위")
        self.restart()
        self.worker.intake(second)
        self.assertTrue(self.worker.process())
        self.worker.intake({**second, "event_id": "EvDuplicated2"})
        self.assertTrue(self.worker.process())
        self.assertEqual((1, 1, 2), (self.notion.creates, self.notion.updates, self.sheets.writes))
        current = self.notion.pages[key]
        self.assertEqual(original[:3], current[:3])
        self.assertIn("확정 결정\nv2 · 수정한 범위", current[3])
        self.assertIn("v1 · 첫 선택", current[3])
        self.assertEqual([f"{AGENDA}-record-{n}" for n in (1, 2)], [r[5] for r in self.sheets.values[1:]])
        self.assertEqual(2, len(self.slack.posts))
        self.assertTrue(all(r["metadata"]["event_type"] == REPLY and r["channel"] == CHANNEL for r in self.slack.posts))

    def test_different_inferred_value_and_unknown_project_are_ignored(self):
        self.worker.intake(self.add_handoff(1, confirmed="다른 결정"))
        self.assertTrue(self.worker.process())
        self.worker.intake(self.add_handoff(2, patch={"project_id": "UNAPPROVED"}))
        self.assertFalse(self.worker.process())
        self.assertEqual((0, 0, 0), (self.notion.creates, self.sheets.writes, len(self.slack.posts)))

    def verify_owner_kickoff(self, owner_text):
        self.approval_database()
        event = self.add_handoff(1, confirmed="검토 결과를 채택", option_lines="A · 검토 결과를 채택\nB · 수정 요청")
        payload = event["event"]["metadata"]["event_payload"]
        lead = self.worker.lead
        binding = lead.authorization(PROJECT)
        messages = self.slack.messages[ROOT]
        root = messages[0]
        human = next(m for m in messages if m["ts"] == ts(11))
        human["text"] = owner_text
        wire = {"event_type": "lead_project_conversation_v1", "event_payload": {"project_id": PROJECT,
                "approval_ts": ts(100), "delivery_id": "kickoff-P-123"}}
        root.update(user="ULEAD", bot_id="BLEAD", app_id="ALEAD", text="검토 업무 회의", metadata=wire)
        with closing(sqlite3.connect(self.lead_db)) as db, db:
            db.execute("""UPDATE lead_project_proposals SET body=json_set(body,'$.title','검토 업무',
                       '$.conversational',json('true'))""")
            db.execute("""INSERT INTO lead_outbox(delivery,channel,thread,text,metadata,state,slack_ts)
                       VALUES('kickoff-P-123',?,'','',?,'sent',?)""",(CHANNEL,json.dumps(wire),ROOT))
            decision = {"version": 1, "question_id": payload["question_id"], "author": "UOWNER",
                        "source": payload["decision_url"], "text": human["text"], "confirmed": payload["decision_text"],
                        "status": "confirmed"}
            db.execute("INSERT INTO lead_meetings VALUES(?,?,?,?)", (AGENDA, CHANNEL, ROOT,
                       json.dumps({"project_work": 1, "project": PROJECT, "decision_log": [decision]})))
        for item, key, wrong in ((human, "user", "UOTHER"), (human, "text", "좋아"),
                                 (root, "metadata", {**wire, "event_payload": {"project_id": "OTHER"}}),
                                 (root, "bot_id", "BOTHER")):
            saved = item[key]
            item[key] = wrong
            with self.assertRaises(Review):
                lead.source(payload, event["event"]["ts"], binding)
            item[key] = saved
        self.worker.intake(event)
        self.worker.process()
        self.worker.intake({**event, "event_id": "EvReplay"})
        self.worker.process()
        self.assertEqual((1, 1), (self.notion.creates, self.sheets.writes))

    def test_bot_kickoff_requires_matching_local_opener_and_owner_decision_before_recording(self):
        self.verify_owner_kickoff("검토 결과를 채택할게")

    def test_owner_adopts_and_requests_writing_in_one_real_reply(self):
        self.verify_owner_kickoff("해당 자료로 채택할게 작성을 진행해줘")

    def test_home_numbers_and_latest_summary_follow_verified_handoff_and_preserve_reader_edits(self):
        self.notion = HomeNotion()
        self.notion.lose_patch = True
        ledger = self.db.with_name("numbers.sqlite3")
        registry = DisplayNumbers(ledger)
        when = datetime(2026, 11, 28, tzinfo=timezone.utc)
        pj = registry.assign("PJ", PROJECT, when)
        agenda = registry.assign("DF", AGENDA, when)
        self.restart()
        self.worker.lead.number_registry = ledger
        self.worker.intake(self.add_handoff(1, patch={"display_id": "untrusted"}))
        self.worker.process()
        self.assertEqual(0, self.sheets.writes)
        self.restart()
        self.worker.lead.number_registry = ledger
        self.store.delay("EvTest1", 0)
        self.worker.process()

        def current(name):
            return self.notion.properties[name]["rich_text"][0]["plain_text"]

        self.assertEqual((pj, agenda, "v1 · 첫 선택"), tuple(current(name) for name in
                         ("PJ 번호", "안건 번호", "한 줄 요약")))
        self.worker.intake(self.add_handoff(2, confirmed="수정한 범위", choice="직접 수정한 범위"))
        self.worker.process()
        self.assertEqual("v2 · 수정한 범위", current("한 줄 요약"))
        self.worker.intake(self.add_handoff(1, envelope_id="EvReplayHistorical"))
        self.worker.process()
        self.assertEqual("v2 · 수정한 범위", current("한 줄 요약"))
        self.assertEqual([{"PJ 번호", "안건 번호", "한 줄 요약"}, {"한 줄 요약"}], self.notion.patches)
        self.notion.properties["한 줄 요약"]["rich_text"] = [
            {"type": "text", "plain_text": "사람이 작성한 요약", "text": {"content": "사람이 작성한 요약"}}]
        self.notion.properties["안건 번호"]["rich_text"] = []
        self.worker.intake(self.add_handoff(3, confirmed="다음 범위", choice="직접 다음 범위"))
        self.worker.process()
        self.assertEqual("사람이 작성한 요약", current("한 줄 요약"))
        self.assertEqual([], self.notion.properties["안건 번호"]["rich_text"])
        self.assertEqual((1, 3, 2), (self.notion.creates, self.sheets.writes, len(self.notion.patches)))

    def test_missing_or_invalid_catalog_fields_wait_until_fixed_before_completion(self):
        self.notion = HomeNotion()
        self.restart()
        self.worker.lead.number_registry = self.db.with_name("numbers.sqlite3")
        registry = DisplayNumbers(self.worker.lead.number_registry)
        when = datetime(2026, 11, 28, tzinfo=timezone.utc)
        registry.assign("PJ", PROJECT, when)
        registry.assign("DF", AGENDA, when)
        self.worker.intake(self.add_handoff(1))
        for name in ("PJ 번호", "안건 번호", "한 줄 요약"):
            expected = self.notion.properties.pop(name)
            for invalid in ({}, {"type": "select", "select": None}):
                if invalid:
                    self.notion.properties[name] = invalid
                self.store.delay("EvTest1", 0)
                self.assertTrue(self.worker.process())
                self.assertFalse(self.notion.patches)
                self.assertEqual((0, 0), (self.sheets.writes, len(self.slack.posts)))
                self.assertIn(name, self.store.get("lead_meeting", f"RC-{CHANNEL}-{ROOT}")["catalog_issue"])
            self.notion.properties[name] = expected
        self.store.delay("EvTest1", 0)
        self.assertTrue(self.worker.process())
        self.assertEqual((1, 1, 1), (len(self.notion.patches), self.sheets.writes, len(self.slack.posts)))
        self.assertNotIn("catalog_issue", self.store.get("lead_meeting", f"RC-{CHANNEL}-{ROOT}"))

    def test_manual_edit_between_first_read_and_patch_survives_the_retry(self):
        self.notion = HomeNotion()
        self.restart()
        self.worker.lead.number_registry = self.db.with_name("numbers.sqlite3")
        DisplayNumbers(self.worker.lead.number_registry).assign("PJ", PROJECT, datetime(2026, 11, 28, tzinfo=timezone.utc))
        self.worker.intake(self.add_handoff(1))
        human = {"type": "rich_text", "rich_text": [
            {"type": "text", "plain_text": "직접 수정한 요약", "text": {"content": "직접 수정한 요약"}}]}
        self.notion.edit_before_read[2] = {"한 줄 요약": human}
        self.assertTrue(self.worker.process())
        self.assertEqual(([], 0, 0), (self.notion.patches, self.sheets.writes, len(self.slack.posts)))
        self.store.delay("EvTest1", 0)
        self.assertTrue(self.worker.process())
        self.assertEqual(human, self.notion.properties["한 줄 요약"])
        self.assertEqual([{"PJ 번호"}], self.notion.patches)
        self.assertEqual((1, 1), (self.sheets.writes, len(self.slack.posts)))

    def test_numbers_are_read_only_and_match_the_original_sources(self):
        ledger = self.db.with_name("numbers.sqlite3")
        self.assertEqual({}, issued_meeting_numbers(ledger, PROJECT, AGENDA))
        self.assertFalse(ledger.exists())
        registry = DisplayNumbers(ledger)
        when = datetime(2026, 11, 28, tzinfo=timezone.utc)
        pj = registry.assign("PJ", PROJECT, when)
        rv = registry.assign("RV", AGENDA, when)
        self.assertEqual({"PJ 번호": pj, "안건 번호": rv}, issued_meeting_numbers(ledger, pj, AGENDA))
        self.assertEqual({"PJ 번호": pj}, issued_meeting_numbers(ledger, PROJECT, "another-thread"))
        self.assertEqual({}, issued_meeting_numbers(ledger, "another-project", rv))

    def test_slack_formatted_options_keep_one_record_for_the_original_decision(self):
        first = self.add_handoff(1, rich_text=True)
        for event in (first, {**first, "event_id": "EvDuplicateFormatted"}):
            self.worker.intake(event)
            self.assertTrue(self.worker.process())
        self.assertEqual((1, 1, 1), (self.notion.creates, self.sheets.writes, len(self.slack.posts)))
        self.assertIn("v1 · 첫 선택", next(iter(self.notion.pages.values()))[3])

    def test_ambiguous_slack_options_do_not_write_a_record(self):
        self.worker.intake(self.add_handoff(1, option_lines="A · 첫 선택\n• *A :* 다른 선택"))
        self.assertTrue(self.worker.process())
        self.assertEqual((0, 0, 0), (self.notion.creates, self.sheets.writes, len(self.slack.posts)))

    def test_lost_notion_create_and_sheet_write_are_reconciled(self):
        self.notion.lose_create = True
        self.sheets.lose_write = True
        self.worker.intake(self.add_handoff(1))
        self.assertTrue(self.worker.process())
        for _ in range(2):
            self.restart()
            self.store.delay("EvTest1", 0)
            self.assertTrue(self.worker.process())
        self.assertEqual((1, 0, 1, 1), (self.notion.creates, self.notion.updates, self.sheets.writes, len(self.slack.posts)))

    def test_receives_sparse_metadata_only_after_original_is_checked(self):
        envelope = self.add_handoff(1)
        raw = envelope["event"]
        envelope["event"] = {"type": "message_metadata_posted", "team_id": "TTEST", "app_id": "ALEAD",
                             "user_id": "ULEAD", "channel_id": CHANNEL, "message_ts": raw["ts"], "metadata": raw["metadata"]}
        self.worker.intake(envelope)
        self.assertTrue(self.worker.process())
        self.assertEqual(1, self.notion.creates)

    def test_new_approval_activates_live_without_a_static_binding(self):
        self.approval_database(phase="approved")
        first = self.add_handoff(1)
        self.worker.intake(first)
        self.assertFalse(self.worker.process())
        with closing(sqlite3.connect(self.lead_db)) as lead, lead:
            lead.execute("UPDATE lead_projects SET phase='ready'")
        self.worker.intake(first)
        self.assertTrue(self.worker.process())
        page_id = next(iter(self.notion.pages.values()))[0]
        second = self.add_handoff(2, choice="B", confirmed="두 번째 선택")
        self.worker.intake(second)
        self.assertTrue(self.worker.process())
        self.assertEqual(page_id, next(iter(self.notion.pages.values()))[0])
        self.assertEqual((1, 1, 2), (self.notion.creates, self.notion.updates, self.sheets.writes))

    def test_formal_page_keeps_the_discussion_and_does_not_promote_a_suggestion_to_a_decision(self):
        self.slack.add({"ts": ts(6), "thread_ts": ROOT, "user": "UOWNER",
                        "text": "시간이 한 시간이라면 범위를 줄이는 방법도 검토해 보자."})
        self.slack.add({"ts": ts(7), "thread_ts": ROOT, "user": "UOWNER",
                        "text": "`결정 Q-9999-1 A`"})
        self.worker.intake(self.add_handoff(1))
        self.worker.process()
        content = next(iter(self.notion.pages.values()))[3]
        self.assertIn("의견과 근거", content)
        self.assertIn("시간이 한 시간이라면", content)
        self.assertNotIn("Q-9999-1", content)
        self.assertIn("v1 · 첫 선택", content.split("확정 결정\n", 1)[1])
        self.assertNotIn("검토해 보자", content.split("확정 결정\n", 1)[1])

    def test_role_opinion_links_the_requested_edition_only_and_survives_a_revision(self):
        self.scope = replace(self.scope, senders={**self.scope.senders,
            "BCOACH": Sender("Project_Coach", app_id="ACOACH")})
        self.restart()
        shared = {"role": "Project_Coach", "agenda_id": AGENDA, "project_id": PROJECT,
                  "thread_ts": ROOT, "request_id": "R-SAMPLE"}
        page = "00000000-0000-0000-0000-000000000001"
        url = "https://app.notion.com/p/" + page.replace("-", "")
        request = {**shared, "sender_role": "Project_Lead", "recipient_app_id": "ACOACH",
                   "pre_read": {"url": url, "page_id": page, "version": "v1"}}
        self.slack.add({"ts": ts(3), "thread_ts": ROOT, "bot_id": "BLEAD", "app_id": "ALEAD",
                        "metadata": {"event_type": "lead_meeting_role_request_v1", "event_payload": request}})
        reply = {**shared, "pre_read_version": "v1", "pre_read_quote": "검토할 수 있는 시간은 삼십 분이다.",
                 "conclusion": "첫 구간만 점검", "evidence": "가용 시간 삼십 분", "disagreement": "없음",
                 "impact": "다음 구간은 후속 점검"}
        self.approval_database(roles=("Records_Coordinator", "Project_Coach"))
        self.slack.project_members = self.slack.project_members | {"UCOACH"}
        with closing(sqlite3.connect(self.lead_db)) as db, db:
            body = json.loads(db.execute("SELECT body FROM lead_projects").fetchone()[0])
            body["verified"]["Project_Coach"] = {"app_id": "ACOACH", "bot_id": "BCOACH", "bot_user_id": "UCOACH"}
            db.execute("UPDATE lead_projects SET body=?", (json.dumps(body),))
            checked = {"link": permalink(CHANNEL, ts(4)), "pre_read_version": "v1",
                       "pre_read_quote": reply["pre_read_quote"]}
            db.execute("INSERT INTO lead_meetings(id,channel,thread,body) VALUES(?,?,?,?)",
                       (AGENDA, CHANNEL, ROOT, json.dumps({"project": PROJECT, "results": {"Project_Coach": checked}})))
        for stamp, version, quote in ((4, "v1", reply["pre_read_quote"]), (5, "다른개정", "변경 전 문구"),
                                      (6, "v1", "읽은 본문에 없는 인용")):
            self.slack.add({"ts": ts(stamp), "thread_ts": ROOT, "text": "코치 회신",
                            "user": "UCOACH", "bot_id": "BCOACH", "app_id": "ACOACH", "metadata": {
                                "event_type": "lead_meeting_role_reply_v1",
                                "event_payload": {**reply, "pre_read_version": version, "pre_read_quote": quote}}})
        first = self.add_handoff(1)
        second = self.add_handoff(2, confirmed="수정한 범위", choice="직접 수정한 범위")
        for event in (first, second, {**second, "event_id": "EvRepeated"}):
            self.worker.intake(event)
            self.assertTrue(self.worker.process())
        content = next(iter(self.notion.pages.values()))[3]
        self.assertEqual(content.count(f"<{url}|공용 사전자료 v1>"), 1)
        self.assertIn("가용 시간 삼십 분", content)
        self.assertIn("원문 근거 · 검토할 수 있는 시간은 삼십 분이다.", content)
        self.assertEqual(content.count("자료 확인 대기"), 2)
        self.assertNotIn("읽은 본문에 없는 인용", content)
        self.assertIn("영향 · 다음 구간은 후속 점검", content)
        self.assertEqual((1, 1, 2), (self.notion.creates, self.notion.updates, self.sheets.writes))

    def test_static_record_keeps_the_same_page_after_enabling_approvals(self):
        self.worker.intake(self.add_handoff(1))
        self.assertTrue(self.worker.process())
        self.approval_database(keep_explicit=True)
        current = self.worker.lead.authorization(PROJECT)
        self.assertEqual(current.binding, self.scope.lead_projects[PROJECT])
        second = self.add_handoff(2, choice="B", confirmed="두 번째 선택")
        self.worker.intake(second)
        self.assertTrue(self.worker.process())
        self.assertEqual((1, 1, 2), (self.notion.creates, self.notion.updates, self.sheets.writes))

    def test_unapproved_role_or_channel_membership_cannot_write(self):
        self.approval_database(roles=(), keep_explicit=True)
        first = self.add_handoff(1)
        self.worker.intake(first)
        self.assertFalse(self.worker.process())
        self.approval_database()
        self.worker.intake(first)
        self.slack.project_members = self.slack.project_members | {"UOUTSIDE"}
        self.assertTrue(self.worker.process())
        self.assertEqual((0, 0), (self.notion.creates, self.sheets.writes))

    def test_approval_must_come_from_owner_and_match_the_recorder(self):
        first = self.add_handoff(1)
        self.approval_database(proposer="UOUTSIDE")
        self.worker.intake(first)
        self.assertFalse(self.worker.process())
        self.approval_database(recorder="UOTHER")
        self.worker.intake(first)
        self.assertFalse(self.worker.process())
        self.assertEqual((0, 0), (self.notion.creates, self.sheets.writes))
