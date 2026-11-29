from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from Agent.Common.meeting_documents import MeetingDocuments
from Agent.Common.tests.test_mention_meeting import MemoryNotion, ROOT, SECOND, THIRD


class RoleRevisionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.queue = MeetingDocuments(Path(directory.name) / "queue.sqlite3")
        self.notion = MemoryNotion()
        self.original = dict(kind="material", project="현장 교육", topic="운영안", heading="교육 절차",
                             summary="초기 의견", body="초기 자료입니다.")
        self.first = self.submit(ROOT, self.original)
        self.queue.publish("T", self.notion, lambda _: True)
        self.url = self.queue.receipt(self.first)["url"]
        self.edition = {**self.original, "body": "수정된 운영 절차입니다.", "summary": "수정된 의견",
                        "revises_url": self.url, "revision_instruction": "운영 절차를 읽기 쉽게 정리해 줘."}

    def submit(self, ts, doc, role="Project_Coach"):
        return self.queue.submit("T", "C", ROOT, ts, role, "scope", doc)

    def test_reconciles_ambiguous_append_on_same_original(self):
        self.notion.lose_append = True
        revision = self.submit(SECOND, self.edition)
        self.queue.publish("T", self.notion, lambda _: True)
        self.assertEqual("pending", self.queue.receipt(revision)["state"])
        child = self.url.rsplit("/", 1)[-1]
        block_ids = [b["id"] for b in self.notion.children(child)]
        self.queue = MeetingDocuments(self.queue.path)
        with self.queue.db() as db:
            db.execute("UPDATE submissions SET due=0")
        self.queue.publish("T", self.notion, lambda _: True)
        self.assertEqual(self.url, self.queue.receipt(revision)["url"])
        self.assertEqual(block_ids, [b["id"] for b in self.notion.children(child)])
        self.assertEqual(2, len(self.notion.pages))
        self.assertEqual(revision, self.submit(SECOND, self.edition))
        self.assertFalse(self.queue.publish("T", self.notion, lambda _: True))
        home = self.queue.source_page("T", "C", ROOT)
        self.assertEqual(1, self.notion.pages[home][1].count(self.url))

    def test_cannot_revise_another_roles_page(self):
        child = self.url.rsplit("/", 1)[-1]
        before = list(self.notion.children(child))
        revision = self.submit(SECOND, self.edition, "Policy_Manager")
        self.queue.publish("T", self.notion, lambda _: True)
        self.assertEqual("blocked", self.queue.receipt(revision)["state"])
        self.assertEqual(before, list(self.notion.children(child)))

    def test_pending_revision_does_not_hold_other_roles_paper(self):
        self.notion.lose_append = True
        revision = self.submit(SECOND, self.edition)
        self.queue.publish("T", self.notion, lambda _: True)
        second_role = self.submit(THIRD, self.original, "Policy_Manager")
        self.queue.publish("T", self.notion, lambda _: True)
        self.assertEqual("saved", self.queue.receipt(second_role)["state"])
        self.assertEqual("pending", self.queue.receipt(revision)["state"])
