import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from Agent.Common.meeting_documents import MeetingDocuments
from Agent.Common.meeting_receiver import MeetingReceiver
from Agent.Common.tests.test_mention_meeting import MemoryNotion, Slack
from Agent.Project_Coach.storage import Store
from Agent.Project_Lead.meeting_protocol import ROLE_REQUEST, meta, permalink, pre_read_spec
from Agent.Records_Coordinator.notion import stored_text


TEAM, CHANNEL, ROOT = "T1", "CPROJECT", "1900000000.000001"
LEAD, COACH, POLICY = "Project_Lead", "Project_Coach", "Policy_Manager"
ROLES = {role: {"app_id": f"A{i}", "bot_id": f"B{i}", "bot_user_id": f"U{i}"}
         for i, role in enumerate((LEAD, COACH, POLICY), start=1)}
QUOTE = "가용 시간 안에 작은 업무부터 검증합니다."
SOURCE = pre_read_spec("https://app.notion.com/p/" + "a" * 32 + " | V1")


class FormalPapers(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.documents = MeetingDocuments(self.directory / "papers.sqlite3")
        self.notion, self.client = MemoryNotion(), Slack()
        self.client.conversations_members = lambda **kw: {"members": ["U1", "U2", "U3", "U99"]}
        self.client.messages.append({"ts": ROOT, "user": "U99", "text": "공통 적용 범위를 검토합시다."})
        self.reads = []

    def receiver(self, role):
        reviewer = SimpleNamespace(fetch_pre_read=lambda page: "자료 버전 : V1\n" + QUOTE,
                                   review_meeting=lambda data, body: self.first_opinion(role))
        return MeetingReceiver(Store(self.directory / (role + ".sqlite3")), self.client,
                               {**ROLES[role], "team_id": TEAM, "user_id": "U99", "channel_id": "CPRIVATE"},
                               reviewer, {**ROLES[LEAD], "projects": {"PJ1": CHANNEL}}, role=role,
                               documents=self.documents, audience=lambda *_: (ROLES, {"U99"}))

    def first_opinion(self, role):
        self.reads.append(role)
        return {"quote": QUOTE, "conclusion": role + "의 우선 과제", "evidence": "작게 시작할 근거",
                "disagreement": "이견 없음", "impact": "검토 후 확대"}

    def request(self, role, **extra):
        ts = f"{int(self.client.messages[-1]['ts'].split('.')[0]) + 1}.000002"
        data = dict(project_id="PJ1", project_name="공통 운영", agenda_id="M-CPROJECT-" + ROOT.replace(".", ""),
                    agenda_title="공통 적용 범위", thread_ts=ROOT, sender_role=LEAD, recipient_app_id=ROLES[role]["app_id"],
                    role=role, request_id=f"R-{ts.replace('.', '')}", question="어디부터 적용할까요?", sources=SOURCE["url"],
                    constraints="두 시간", expected="근거와 일정", paper_workflow=1, pre_read=SOURCE)
        data.update(extra)
        message = dict(type="message", channel=CHANNEL, ts=ts, thread_ts=ROOT, metadata=meta(ROLE_REQUEST, **data),
                       app_id=ROLES[LEAD]["app_id"], bot_id=ROLES[LEAD]["bot_id"], user=ROLES[LEAD]["bot_user_id"])
        self.client.messages.append(message)
        return ts, dict(type="event_callback", team_id=TEAM, api_app_id=ROLES[role]["app_id"], event=message)

    def drain(self, role, receiver):
        self.client.identity = ROLES[role]
        for _ in range(12):
            with receiver.store.db() as db:
                db.execute(f"UPDATE {receiver.table} SET due=0")
            ran = receiver.process_next()
            self.documents.publish(TEAM, self.notion, lambda row: True)
            if not ran:
                return
        self.fail("역할별 발신 대기열이 끝나지 않았습니다.")

    def first_round(self):
        refs = {}
        for role in (COACH, POLICY):
            receiver = self.receiver(role)
            ts, event = self.request(role)
            self.assertTrue(receiver.receive(event))
            self.assertTrue(receiver.process_next())
            # A restarted process must resume its original, already prepared evidence.
            receiver = self.receiver(role)
            self.assertTrue(receiver.receive(event))
            self.drain(role, receiver)
            post = self.client.posts[-1]
            fields = post["metadata"]["event_payload"]
            self.assertEqual((post["thread_ts"], post["app_id"], fields["paper_phase"]), (ROOT, ROLES[role]["app_id"], "papers"))
            self.assertIn(fields["paper_url"], post["text"])
            self.assertNotIn("#", fields["paper_url"])
            refs[role] = {"url": fields["paper_url"], "ts": ts}
        self.assertEqual(self.reads, [COACH, POLICY])
        self.assertEqual(len(self.notion.pages), 3)
        return refs

    def test_each_role_reads_both_papers_and_shares_one_durable_peer_review(self):
        refs = self.first_round()
        examined = []

        def read(page_id, url, *_):
            key = page_id.replace("-", "")
            examined.append(url)
            return {"name": self.notion.pages[key][0], "url": url,
                    "text": "\n".join(stored_text(b) for b in self.notion.children(key) if b["type"] == "paragraph")}

        def generate(role, _guide, data, _schema, **_):
            other, = data["자료"].keys() - {role}
            return {"assessment": role + "는 상대 근거에 따라 점검 단계를 추가합니다.",
                    "evidence": [{"author": other, "quote": other + "의 우선 과제", "impact": "한 차례 함께 확인합니다."}]}

        with patch("Agent.Common.meeting_peer_review.read_notion_material", side_effect=read), \
                patch("Agent.Common.meeting_receiver.structured", side_effect=generate):
            for role in (COACH, POLICY):
                other, = refs.keys() - {role}
                receiver = self.receiver(role)
                _, event = self.request(role, paper_phase="peers", peer_papers=refs)
                self.assertTrue(receiver.receive(event))
                self.client.drop_response = True
                self.drain(role, receiver)
                self.client.drop_response = False
                restarted = self.receiver(role)
                restarted.receive(event)
                self.drain(role, restarted)
                post = self.client.posts[-1]
                fields = post["metadata"]["event_payload"]
                self.assertEqual((fields["paper_url"], fields["peer_roles"], fields["pre_read_quote"]),
                                 (refs[role]["url"], [other], QUOTE))
                self.assertIn(other + "의 우선 과제", fields["evidence"])
                self.assertIn("한 차례 함께 확인", fields["impact"])
                self.assertIn("#", fields["peer_review_url"])
                self.assertIn(refs[other]["url"], post["text"])
                self.assertIn(fields["peer_review_url"], post["text"])
                self.assertEqual(post["app_id"], ROLES[role]["app_id"])
        self.assertCountEqual(examined, [ref["url"] for ref in refs.values()] * 2)
        self.assertEqual(len(self.client.posts), 4)
        with self.documents.db() as db:
            docs = [json.loads(row[0]) for row in db.execute("SELECT document FROM submissions WHERE state='saved'")]
        self.assertEqual([d["kind"] for d in docs].count("peer_review"), 2)
        self.assertEqual(len(self.notion.pages), 3)

    def test_rejects_unshared_or_wrong_author_page_before_comparison(self):
        refs = self.first_round()
        self.client.posts[-1]["app_id"] = "AOTHER"
        receiver = self.receiver(COACH)
        with patch("Agent.Common.meeting_receiver.compare_papers") as compare:
            for peer in (refs, {**refs, POLICY: {**refs[POLICY], "url": refs[COACH]["url"]}}):
                _, event = self.request(COACH, paper_phase="peers", peer_papers=peer)
                receiver.receive(event)
                self.drain(COACH, receiver)
                self.assertNotIn("metadata", self.client.posts[-1])
            compare.assert_not_called()

    def test_signed_agenda_without_version_and_unavailable_external_source(self):
        receiver = self.receiver(COACH)
        def generate(role, guide, data, schema, **kw):
            self.assertIn("두 시간", data["자료"][0]["text"])
            return dict(topic="범위", heading="제약 확인", summary="우선 한 건을 적용합니다.", body="한 건을 검증합니다.",
                        disagreement="범위를 먼저 합의합니다.", impact="검토를 두 시간으로 제한합니다.",
                        gaps=[], evidence=[dict(source=0, quote="두 시간", basis="시간 제약")])
        with patch("Agent.Common.meeting_receiver.structured", side_effect=generate):
            _, event = self.request(COACH, pre_read=None, sources=permalink(CHANNEL, ROOT))
            receiver.receive(event)
            self.drain(COACH, receiver)
            fields = self.client.posts[-1]["metadata"]["event_payload"]
            self.assertIn("paper_url", fields)
            self.assertNotIn("pre_read_quote", fields)
            _, event = self.request(COACH, pre_read=None, sources="https://example.invalid/material")
            receiver.receive(event)
            self.drain(COACH, receiver)
            self.assertIn("확인 대기", self.client.posts[-1]["text"])
            self.assertNotIn("metadata", self.client.posts[-1])
        self.assertEqual(len(self.notion.pages), 2)
