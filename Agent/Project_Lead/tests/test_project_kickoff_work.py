"""Durable role assignments on approved conversational kickoffs."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from Agent.Project_Lead.meeting_protocol import QUESTION, RECORD_REQUEST, ROLE_REQUEST, feedback_targets, kickoff_decision_command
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

    def decision_with_draft(self):
        case = self.case
        _, root = self.kickoff()
        self.verified_reply(root, "Position_Analyst", 1)
        meeting = case.meeting(root)
        meeting["draft_folder"] = self.folder
        with case.flow.state.db() as db:
            case.flow.save(db, meeting)
        self.doc = "https://docs.google.com/document/d/demoDoc/edit"
        with patch("Agent.Project_Lead.meetings.verified_draft", return_value={"url": self.doc}):
            self.verified_reply(root, "Application_Writer", 2)
        case.flow.roles["Records_Coordinator"] = {**fixture.ROLES["Records_Coordinator"], "projects": None}
        return root

    def test_natural_adoption_does_not_match_questions_conditions_or_reports(self):
        options = {"A": "검토 결과를 채택"}
        for text in ("해당 자료로 채택할게 작성을 진행해줘", "검토 결과를 채택할게", "이 안으로 채택합니다. 작성해 주세요",
                     "이 안으로 확정할게요", "그 방향으로 결정할게", "이 자료로 결정하고 작성해줘"):
            self.assertEqual(kickoff_decision_command(text, "Q-current", options), "결정 Q-current A")
        for text in ("‘해당 자료로 채택할게’라고 하면 돼?", "이 자료로 채택할게요?", "맞으면 해당 자료로 채택할게",
                     "내일 채택할지 논의하자", "채택하지 말자", "검토 결과를 채택할게라는 말을 들었어",
                     "이 안으로 확정할게요, 단 나중에 확인되면", "그 방향으로 결정하고 나서 생각해보자", "이 자료로 결정하지 않겠어"):
            self.assertEqual(kickoff_decision_command(text, "Q-current", options), text)

    def test_feedback_preserves_question_and_issues_only_approved_role_tasks(self):
        case = self.case
        root = self.decision_with_draft()
        original = case.meeting(root)
        self.assertEqual(feedback_targets("직무 분석 노션의 표를 수정해줘", original), [("Position_Analyst", "revise_paper")])
        self.assertEqual(feedback_targets("지원서 검토 노션의 근거 링크를 정리해줘", original), [("Application_Writer", "revise_paper")])
        self.assertEqual(feedback_targets("구글 독스 검토본의 문장을 다듬어줘", original), [("Application_Writer", "continue_draft")])
        self.assertEqual(feedback_targets("노션 문서를 수정해줘", original), [])
        self.assertEqual(feedback_targets("노션 문서들을 수정하지 말아줘", original), [])
        feedback = case.dispatch("CNEW1", "노션 문서들의 링크를 정리해줘", root)
        case.service.receive(feedback)
        case.run_pending()
        current = case.meeting(root)
        self.assertEqual(current["stage"], "decision")
        self.assertEqual(current["decision_log"], [])
        for key in ("question", "requests", "results", "paper_results"):
            self.assertEqual(current[key], original[key])
        actions = current["work_actions"]
        self.assertEqual(sorted((item["role"], item["action"]) for item in actions.values()),
                         [("Application_Writer", "revise_paper"), ("Position_Analyst", "revise_paper")])
        self.assertEqual({item["owner_ts"] for item in actions.values()}, {feedback["event"]["ts"]})
        case.dispatch("CNEW1", "어떻게 생각해?", root)
        case.run_pending()
        self.assertTrue(any("어떤 자료" in p["text"] for p in self.client.posts))
        self.assertEqual(case.meeting(root)["work_actions"], actions)
        case.dispatch("CNEW1", "해당 자료로 채택할게 작성을 진행해줘", root, user="UOTHER")
        case.run_pending()
        self.assertFalse(case.posts(RECORD_REQUEST, root))
        answer = case.dispatch("CNEW1", "해당 자료로 채택할게 작성을 진행해줘", root)
        case.run_pending()
        case.restart()
        self.enable_work()
        case.service.receive(answer)
        case.run_pending()
        current = case.meeting(root)
        self.assertEqual(current["decision_log"][0]["text"], answer["event"]["text"])
        self.assertEqual(current["stage"], "confirmed")
        self.assertEqual(len(current["decision_log"]), 1)
        self.assertEqual(len(case.posts(RECORD_REQUEST, root)), 1)
        continuation = [a for a in current["work_actions"].values() if a["action"] == "continue_draft"]
        self.assertEqual(len(continuation), 1)
        self.assertEqual(continuation[0]["owner_ts"], answer["event"]["ts"])
        self.assertEqual(continuation[0]["document_url"], self.doc)
        call = next(p for p in case.posts(ROLE_REQUEST, root)
                    if p["metadata"]["event_payload"].get("work_action") == "continue_draft")
        owner_ts = answer["event"]["ts"]
        fields = dict(project_work=1, work_status="ready", work_action="continue_draft", owner_ts=owner_ts,
                      draft_url=self.doc, draft_revision="after")
        key = call["metadata"]["event_payload"]["request_id"]
        with patch("Agent.Common.project_draft.verified_draft_revision", return_value=None):
            case.respond("CNEW1", root, call, **fields)
            case.run_pending()
            self.assertEqual(case.meeting(root)["work_actions"][key]["state"], "proof_pending")
        with patch("Agent.Common.project_draft.verified_draft_revision", return_value={"url": self.doc, "revision": "after"}):
            case.respond("CNEW1", root, call, **{**fields, "owner_ts": root})
            case.run_pending()
            self.assertEqual(case.meeting(root)["work_actions"][key]["state"], "proof_pending")
            case.respond("CNEW1", root, call, **fields)
            case.run_pending()
            self.assertEqual(case.meeting(root)["work_actions"][key]["state"], "answered")

    def test_recovery_requires_unchanged_owner_and_original_question_and_applies_a_separate_pdf_once(self):
        case = self.case
        root = self.decision_with_draft()
        question = case.posts(QUESTION, root)[0]
        message = case.dispatch("CNEW1", "해당 자료로 채택할게 작성을 진행해줘", root)
        with patch.object(case.flow, "user_reply"):
            case.run_pending()  # Simulate the old receiver finishing the event without creating work.
        source = message["event"]
        resume = lambda **kw: case.flow.resume_project_decision("CNEW1", root, source["ts"], **kw)
        for original in ({**source, "edited": {"ts": "1999999999.000001"}}, {**source, "user": "UOTHER"},
                         {**source, "thread_ts": "1999999999.000001"}, {**source, "app_id": "AOTHER"}):
            with patch.object(case.flow, "lookup_thread", return_value=[question, original]):
                self.assertFalse(resume())
        with patch.object(case.flow, "lookup_thread", return_value=[{**question, "edited": True}, source]):
            self.assertFalse(resume())
        with TemporaryDirectory() as folder, patch("Agent.Common.project_sources.ROOT", Path(folder)):
            pdf = Path(folder) / "Project" / "최신 기준.pdf"
            pdf.parent.mkdir()
            pdf.write_bytes(b"%PDF-1.7 dummy data")
            with patch.object(case.flow, "lookup_thread", return_value=[question, source]):
                outside = Path(folder) / "다른 폴더.pdf"
                with self.assertRaises(ValueError):
                    resume(primary_source_ref=str(outside))
                self.assertTrue(resume(primary_source_ref=str(pdf)))
                self.assertFalse(resume(primary_source_ref=str(pdf)))
            meeting = case.meeting(root)
            self.assertEqual(len(meeting["decision_log"]), 1)
            self.assertEqual(meeting["decision_log"][0]["text"], source["text"])
            self.assertNotIn(str(pdf), str(meeting["decision_log"]))
            action, = meeting["work_actions"].values()
            self.assertEqual(action["primary_source_ref"], str(pdf))
            self.assertEqual(action["source_authority"], "operator_amendment")
            self.assertEqual(action["source_refs"], [self.folder, str(pdf)])

    def test_recovery_checks_pages_before_and_after_the_owner_reply(self):
        case = self.case
        channel = "CNEW1"
        root = self.decision_with_draft()
        question = case.posts(QUESTION, root)[0]
        answer = case.dispatch(channel, "이 자료로 결정하고 작성해줘", root)["event"]
        with patch.object(case.flow, "user_reply"):
            case.run_pending()
        later = case.payload(channel, "잠시 보류할게", root)["event"]
        pages = {None: [question], "second": [answer], "last": [later]}
        cursors = {None: "second", "second": "last", "last": ""}

        def replies(**kwargs):
            self.assertEqual((kwargs["channel"], kwargs["ts"]), (channel, root))
            cursor = kwargs["cursor"]
            return {"messages": pages[cursor], "response_metadata": {"next_cursor": cursors[cursor]}}

        with patch.object(self.client, "conversations_replies", side_effect=replies) as api:
            self.assertFalse(case.flow.resume_project_decision(channel, root, answer["ts"]))
            self.assertEqual(api.call_count, 3)
            self.assertEqual(case.meeting(root)["decision_log"], [])
            pages["last"] = []
            self.assertTrue(case.flow.resume_project_decision(channel, root, answer["ts"]))
            self.assertEqual(api.call_count, 6)
            self.assertFalse(case.flow.resume_project_decision(channel, root, answer["ts"]))
        saved = case.meeting(root)
        self.assertEqual(len(saved["decision_log"]), 1)
        self.assertEqual(len(saved["work_actions"]), 1)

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
