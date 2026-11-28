import unittest
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from unittest.mock import Mock

from Agent.Common.slack_reply import slack_reply
from Agent.Records_Coordinator.contracts import Sender
from Agent.Records_Coordinator.meeting_discussion import peer_review_note


class PeerReviewTests(unittest.TestCase):
    thread = "1800000000.000001"
    group = "1800000000.000002"
    coach = "Project_Coach"
    builder = "Agent_Builder"
    url = "https://app.notion.com/p/" + "0" * 32
    other = "https://app.notion.com/p/" + "1" * 32

    def setUp(self):
        self.papers = [dict(ts=self.group, role=self.coach, title="실행 계획", url=self.url),
                       dict(ts=self.group, role=self.builder, title="기술 검토", url=self.other)]
        self.fields = dict(stage="peer_review", thread=self.thread, trigger=self.group, origin=self.group,
                           sources={self.builder: self.other})
        body = (f"*[상호 검토] {self.coach}*\n재현 조건은 같지만, 통합 검증에는 하루가 더 필요합니다.\n\n"
                f"*확인한 자료*\n• <{self.other}|기술 검토> — 근거 “변경된 입력은 두 종류” · 일정에 재시험 포함")
        self.message = {**slack_reply(body), "ts": "1800000000.000010", "thread_ts": self.thread}

    def note(self):
        return peer_review_note(self.message, self.fields, role=self.coach, thread=self.thread, papers=self.papers)

    def test_quotes_peer_opinion_and_links_the_correct_published_paper(self):
        expected = ("상호 검토 · 재현 조건은 같지만, 통합 검증에는 하루가 더 필요합니다.\n참고한 역할 자료 · "
                    f"<{self.other}|기술 검토> — 근거 “변경된 입력은 두 종류” · 일정에 재시험 포함")
        self.assertEqual(self.note(), expected)
        self.message["text"] = " ".join(self.message["text"].splitlines())
        self.assertEqual(self.note(), expected)

    def test_cannot_substitute_another_meetings_or_another_turns_paper(self):
        self.fields["sources"] = {self.builder: self.url}
        self.assertIsNone(self.note())
        self.fields["sources"] = {self.builder: self.other}
        self.papers[1]["ts"] = "1800000000.000003"
        self.assertIsNone(self.note())
        self.papers[1]["ts"] = self.group
        self.message["thread_ts"] = "1800000000.000004"
        self.assertIsNone(self.note())

    def test_incomplete_receipts_and_stale_trigger_are_not_treated_as_peer_agreement(self):
        self.papers.append(dict(ts=self.group, role="Policy_Manager", title="정책", url=self.url))
        self.assertIsNone(self.note())
        self.papers.pop()
        self.fields["origin"] = self.thread
        self.assertIsNone(self.note())

    def test_project_record_validates_discussion_and_keeps_only_the_users_confirmed_decision(self):
        from Agent.Records_Coordinator.tests.test_lead_records import CHANNEL, ROOT, LeadRecordsTests, ts

        case = LeadRecordsTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.scope = replace(case.scope, senders={**case.scope.senders,
            "BCOACH": Sender(self.coach, app_id="ACOACH")})
        case.restart()
        for row in self.papers:
            row["ts"] = ts(2)
        case.worker.lead.documents = Mock()
        case.worker.lead.documents.saved_papers.return_value = self.papers
        case.slack.add({"ts": ts(2), "thread_ts": ROOT, "user": "UOWNER",
                        "text": "코치와 구축 담당이 기술 검토 근거를 비교해 주세요."})

        fields = {**self.fields, "thread": ROOT, "trigger": ts(2), "origin": ts(2)}
        def add(stamp, text, *, app="ACOACH", **overrides):
            msg = {"ts": ts(stamp), "channel": CHANNEL, "thread_ts": ROOT, "bot_id": "BCOACH",
                   "app_id": app, **slack_reply(text),
                   "metadata": {"event_type": "agent_meeting_opinion_v1", "event_payload": {**fields, **overrides}}}
            case.slack.add(msg)

        add(3, self.message["text"])
        add(4, self.message["text"].replace("하루가 더 필요", "잘못된 주소"), sources={self.builder: self.url})
        add(5, self.message["text"].replace("하루가 더 필요", "다른 봇"), app="AOTHER")
        case.slack.add({"ts": ts(6), "thread_ts": ROOT, "user": "UOWNER", "text": "민감한 내용은 채팅에만 남겨."})
        add(7, "비공개 응답 내용", trigger=ts(6), origin=ts(6), stage="opinion")
        case.slack.add(dict(ts=ts(8), thread_ts=ROOT, user=case.slack.user, bot_id=case.slack.bot,
                            app_id="AREC", text="두 역할 문서의 참고 자료를 보존하는 편을 제안합니다.",
                            metadata={"event_type": "agent_meeting_opinion_v1",
                                      "event_payload": dict(thread=ROOT, trigger=ts(2), origin=ts(2), stage="opinion")}))
        first = case.add_handoff(1)
        for event in (first, {**first, "event_id": "EvDuplicateFirst"}):
            case.worker.intake(event)
            self.assertTrue(case.worker.process())
        page = next(iter(case.notion.pages.values()))[3]
        self.assertIn("통합 검증에는 하루가 더 필요", page)
        self.assertEqual(page.count(self.other), 1)
        self.assertNotIn("잘못된 주소", page)
        self.assertNotIn("다른 봇", page)
        self.assertNotIn("비공개 응답 내용", page)
        self.assertNotIn("민감한 내용", page)
        self.assertIn("Records_Coordinator · 두 역할 문서의 참고 자료", page)
        self.assertNotIn("통합 검증", page.split("확정 결정\n")[1])
        self.assertEqual((1, 0, 1), (case.notion.creates, case.notion.updates, case.sheets.writes))

    def test_structured_role_papers_and_comparison_remain_traceable_after_a_revised_decision(self):
        from Agent.Common.meeting_documents import MeetingDocuments
        from Agent.Records_Coordinator.meetings import permalink
        from Agent.Records_Coordinator.tests.test_lead_records import AGENDA, CHANNEL, PROJECT, ROOT, LeadRecordsTests, ts

        case = LeadRecordsTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.scope = replace(case.scope, senders={**case.scope.senders,
            "BCOACH": Sender(self.coach, app_id="ACOACH"), "BBUILD": Sender(self.builder, app_id="ABUILD")})
        case.approval_database(roles=("Records_Coordinator", self.coach, self.builder))
        queue = MeetingDocuments(case.db.with_name("papers.db"))
        case.worker.lead.documents = queue
        team = case.scope.slack["team_id"]
        heading = "검토할 범위"
        common = dict(paper_workflow=1, project_id=PROJECT, agenda_id=AGENDA, thread_ts=ROOT)
        comparison_url = self.url + "#" + "9" * 32
        def seed(stamp, role, url, title, kind):
            doc = dict(topic=heading, project="자료 점검", kind=kind, summary="검토 의견")
            key = queue.submit(team, CHANNEL, ROOT, ts(stamp), role, "scope", doc)
            with queue.db() as db:
                db.execute("UPDATE submissions SET state='saved',url=?,title=? WHERE id=?", (url, title, key))
        seed(2, self.coach, self.url, "코치 실행안", "material")
        seed(3, self.builder, self.other, "구축 검토서", "material")
        seed(6, self.coach, comparison_url, "코치 상호 검토", "peer_review")
        source_url = "https://app.notion.com/p/" + "2" * 32
        quoted = {"pre_read_version": "v1", "pre_read_quote": "두 자료를 먼저 확인한다."}
        source = {"url": source_url, "version": "v1", "page_id": "22222222-2222-2222-2222-222222222222"}
        def request(stamp, role, app, phase, **more):
            data = dict(common, recipient_app_id=app, sender_role="Project_Lead", role=role, pre_read=source,
                        paper_phase=phase, request_id="R" + str(stamp), project_name="자료 점검", agenda_title=heading, **more)
            case.slack.add(dict(ts=ts(stamp), thread_ts=ROOT, user="ULEAD", bot_id="BLEAD", app_id="ALEAD",
                                metadata={"event_type": "lead_meeting_role_request_v1", "event_payload": data}))
        def reply(stamp, req, phase, url, **more):
            data = dict(common, request_id="R" + str(req), role=self.coach, paper_phase=phase, paper_url=url, **quoted,
                        conclusion="1차 판단" if req == 2 else "동료 근거를 대조한 판단", evidence="문서 대조", disagreement="일정",
                        impact="추가 확인", **more)
            case.slack.add(dict(ts=ts(stamp), thread_ts=ROOT, user="UCOACH", bot_id="BCOACH", app_id="ACOACH", text="검토를 마쳤습니다.",
                                metadata={"event_type": "lead_meeting_role_reply_v1", "event_payload": data}))
        request(2, self.coach, "ACOACH", "papers")
        request(3, self.builder, "ABUILD", "papers")
        reply(4, 2, "papers", self.url)
        request(6, self.coach, "ACOACH", "peers", peer_papers={
            self.coach: {"ts": ts(2), "url": self.url}, self.builder: {"ts": ts(3), "url": self.other}})
        reply(7, 6, "peers", self.url, peer_roles=[self.builder], peer_review_url=comparison_url)
        reply(8, 6, "peers", self.other, peer_roles=[self.builder])
        with closing(sqlite3.connect(case.lead_db)) as db, db:
            binding = json.loads(db.execute("SELECT body FROM lead_projects").fetchone()[0])
            binding["verified"][self.coach] = {"app_id": "ACOACH", "bot_id": "BCOACH", "bot_user_id": "UCOACH"}
            db.execute("UPDATE lead_projects SET body=?", (json.dumps(binding),))
            first = {self.coach: dict(link=permalink(CHANNEL, ts(4)), paper_url=self.url, request_ts=ts(2), **quoted)}
            second = {self.coach: dict(link=permalink(CHANNEL, ts(7)), paper_url=self.url, request_ts=ts(2),
                                       peer_roles=[self.builder], **quoted)}
            state = dict(project=PROJECT, paper_results=first, peer_results=second, results=second)
            db.execute("INSERT INTO lead_meetings(id,channel,thread,body) VALUES(?,?,?,?)", (AGENDA, CHANNEL, ROOT, json.dumps(state)))

        one = case.add_handoff(1)
        two = case.add_handoff(2, choice="B", confirmed="두 번째 선택")
        for item in (one, two, {**two, "event_id": "EvDuplicateSecond"}):
            case.worker.intake(item)
            self.assertTrue(case.worker.process())
        body = next(iter(case.notion.pages.values()))[3]
        self.assertIn("1차 판단", body)
        self.assertIn("동료 근거를 대조한 판단", body)
        self.assertIn(f"<{self.url}|코치 실행안>", body)
        self.assertIn(f"<{self.other}|구축 검토서>", body)
        self.assertIn(f"<{comparison_url}|코치 상호 검토>", body)
        self.assertIn("이 검토 요청의 발행 자료와 리드가 접수한 회신을 대조할 수 없습니다.", body)
        self.assertEqual(body.count(quoted["pre_read_quote"]), 2)
        self.assertEqual((1, 1, 2), (case.notion.creates, case.notion.updates, case.sheets.writes))
