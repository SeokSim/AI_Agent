"""Durable role assignments on approved conversational kickoffs."""

import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Agent.Project_Lead.meeting_protocol import QUESTION, RECORD_REQUEST, ROLE_REQUEST
from Agent.Project_Lead.meetings import Meetings
from Agent.Project_Lead.tests import test_meetings as fixture


class KickoffWorkTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.TestMeetings()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.client = self.case.slack
        self.folder = "https://drive.google.com/drive/folders/demoInput"
        self.roles = ["Position_Analyst", "Application_Writer", "Records_Coordinator"]
        self.enable_work()

    def enable_work(self):
        case = self.case
        papers = getattr(self, "papers", [])
        self.papers = papers
        case.flow = Meetings(case.base, self.client, fixture.SCOPE, case.model, {}, directory_roles=fixture.ROLES,
                             documents=SimpleNamespace(saved_papers=lambda *_: papers))
        case.service.meetings = case.flow
        assignments = [{"role": name, "reason": "원본을 분석해 주세요.",
                        "depends_on": ["Position_Analyst"] if name == "Application_Writer" else []}
                       for name in self.roles]
        case.model.propose_roster = Mock(return_value={
            **case.roster_model({"request": "회의"}), "participants": assignments})

    def kickoff(self, *, legacy=False):
        case = self.case
        message = f"프로젝트를 시작하자. 지정한 폴더의 자료를 확인해줘.\n{self.folder}"
        hub = case.dispatch("CHUB", message)["event"]["ts"]
        case.run_pending()
        if legacy:
            with case.flow.state.db() as db:
                db.execute("""UPDATE lead_project_proposals SET body=json_remove(body, '$.source_refs',
                           '$.assignments', '$.draft_folder') WHERE hub_thread=?""", (hub,))
        case.dispatch("CHUB", "그 명단으로 시작해줘", hub)
        with patch.object(case.flow, "resume_kickoff", return_value=False):
            case.run_pending()
        root = next(p["ts"] for p in self.client.posts if p["channel"] == "CNEW1" and not p["thread_ts"])
        if legacy:
            with case.flow.state.db() as db:
                db.execute("""UPDATE lead_outbox SET metadata=json_remove(metadata, '$.event_payload.start_work')
                            WHERE channel='CNEW1' AND thread=''""")
        case.run_pending()
        return hub, root

    def verified_reply(self, root, role, index):
        case = self.case
        call = next(post for post in case.posts(ROLE_REQUEST, root)
                    if post["metadata"]["event_payload"]["role"] == role)
        data = call["metadata"]["event_payload"]
        url = f"https://app.notion.com/p/{index:032x}"
        self.papers.append(dict(role=role, url=url, ts=call["ts"], project=data["project_name"], topic=data["agenda_title"]))
        reply = case.respond("CNEW1", root, call, paper_url=url, paper_workflow=1, project_work=1, work_status="ready")
        case.service.receive(reply)
        case.run_pending()

    def test_missing_static_config_starts_one_request_then_waits_for_verified_dependency(self):
        case = self.case
        _, root = self.kickoff()
        requests = case.posts(ROLE_REQUEST, root)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["metadata"]["event_payload"]["role"], "Position_Analyst")
        self.assertEqual(case.meeting(root)["source_refs"], [self.folder])
        self.assertNotIn(self.folder, json.dumps(self.client.posts, ensure_ascii=False))
        self.assertFalse(case.flow.resume_kickoff("CNEW1", root))
        case.respond("CNEW1", root, requests[0], project_work=1, work_status="ready", paper_workflow=1,
                     paper_url="https://app.notion.com/p/12345678")
        case.run_pending()
        self.assertEqual(len(case.posts(ROLE_REQUEST, root)), 1)
        self.verified_reply(root, "Position_Analyst", 1)
        calls = case.posts(ROLE_REQUEST, root)
        self.assertEqual([p["metadata"]["event_payload"]["role"] for p in calls], self.roles[:2])
        self.assertEqual(calls[1]["metadata"]["event_payload"]["depends_on"], self.roles[:1])
        self.assertFalse(case.posts(QUESTION, root))
        case.restart()
        self.enable_work()
        self.verified_reply(root, "Application_Writer", 2)
        self.assertEqual(len(case.posts(QUESTION, root)), 1)
        self.assertFalse(case.posts(RECORD_REQUEST, root))
        self.assertEqual(len(case.posts(ROLE_REQUEST, root)), 2)
        summaries = [post for post in self.client.posts if post["thread_ts"] == root and "[검토 결과]" in post["text"]]
        self.assertEqual(len(summaries), 1)
        question = case.posts(QUESTION, root)[0]
        self.assertLess(summaries[0]["ts"], question["ts"])
        self.assertNotIn("Q-", question["text"])
        case.dispatch("CNEW1", "좋아요", root)
        case.run_pending()
        self.assertFalse(case.meeting(root)["decision_log"])
        answer = case.payload("CNEW1", "<@ULEAD> A로 확정하자", root)
        self.assertTrue(case.flow.receive({**answer, "event_id": "EvMention", "event": {
            **answer["event"], "type": "app_mention"}}))
        case.service.receive(answer)
        case.run_pending()
        self.assertEqual(len(case.meeting(root)["decision_log"]), 1)
        self.assertEqual(case.meeting(root)["decision_log"][0]["confirmed"], "검토 결과를 채택")

    def test_blocked_role_does_not_trigger_drafting_or_signoff_and_owner_can_retry(self):
        case = self.case
        _, root = self.kickoff()
        first = case.posts(ROLE_REQUEST, root)[0]
        case.respond("CNEW1", root, first, project_work=1, work_status="blocked")
        case.run_pending()
        self.assertEqual(case.meeting(root)["requests"]["Position_Analyst"]["state"], "blocked")
        self.assertEqual(len(case.posts(ROLE_REQUEST, root)), 1)
        self.assertFalse(case.posts(QUESTION, root))
        case.dispatch("CNEW1", "자료 재확인", root, user="UOTHER")
        case.run_pending()
        self.assertEqual(len(case.posts(ROLE_REQUEST, root)), 1)
        case.dispatch("CNEW1", "자료 재확인", root)
        case.run_pending()
        self.assertEqual([p["metadata"]["event_payload"]["role"] for p in case.posts(ROLE_REQUEST, root)],
                         ["Position_Analyst", "Position_Analyst"])
        self.assertEqual(case.meeting(root)["stage"], "roles")

    def test_existing_opening_explicit_recovery_reads_only_original_owner_input(self):
        case = self.case
        hub, root = self.kickoff(legacy=True)
        self.assertFalse(case.posts(ROLE_REQUEST, root))
        old = {"ts": hub, "user": "UOWNER", "text": f"이 자료를 검토해줘. {self.folder}\n"
               f"• Position_Analyst는 {self.folder}에서 원본과 경험 항목을 대조해 줘."}
        messages = [old, {**old, "user": "UOTHER", "text": self.folder + "Other"},
                    {**old, "bot_id": "BBOT", "text": self.folder + "Bot"},
                    {**old, "ts": "1999999999.000001", "text": self.folder + "Later"},
                    {**old, "edited": {"ts": "1999999999.000002"}, "text": self.folder + "Edited"}]
        original = next(p.copy() for p in self.client.posts if p["ts"] == root)
        original["metadata"] = {**original["metadata"], "event_payload": {
            key: value for key, value in original["metadata"]["event_payload"].items() if key != "start_work"}}
        original["app_id"] = fixture.SCOPE["app_id"]
        with patch.object(case.flow, "lookup_thread", side_effect=lambda c, t: messages if c == "CHUB" else [original]) as lookup:
            self.assertFalse(case.flow.resume_kickoff("COTHER", root, recover_owner_sources=True))
            self.assertTrue(case.flow.resume_kickoff("CNEW1", root, recover_owner_sources=True))
            self.assertFalse(case.flow.resume_kickoff("CNEW1", root, recover_owner_sources=True))
            self.assertEqual(lookup.call_count, 2)
            lookup.assert_any_call("CNEW1", root)
            lookup.assert_any_call("CHUB", hub)
        case.run_pending()
        self.assertEqual(case.meeting(root)["source_refs"], [self.folder])
        self.assertIn("경험 항목", case.meeting(root)["tasks"]["Position_Analyst"]["owner_brief"])
        self.assertNotIn(self.folder, case.posts(ROLE_REQUEST, root)[0]["text"])
        self.assertEqual(len(case.posts(ROLE_REQUEST, root)), 1)
