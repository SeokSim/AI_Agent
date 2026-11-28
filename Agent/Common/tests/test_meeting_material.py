import unittest
import json
from types import SimpleNamespace

from Agent.Common.meeting_material import write_paper
from Agent.Common.workspace_tools import notion_page_document, notion_page_text


class MeetingMaterialTest(unittest.TestCase):
    sources = [
        {"name": "사용자", "text": "인계 기준을 검토해 줘.", "url": "thread"},
        {"name": "사전자료", "text": "수신자가 자료 버전을 대조한다.", "url": "page", "external": True},
    ]

    def paper(self, gaps, source=1):
        def generate(role, guide, request, spec):
            self.assertIn("gaps", spec["required"])
            return {"topic": "인계", "heading": "버전 대조", "summary": "버전이 맞는지 확인합니다.",
                    "body": "제공된 원문의 버전과 수신한 버전을 대조합니다.", "gaps": gaps,
                    "evidence": [{"source": source, "quote": self.sources[source]["text"]}]}
        return write_paper("Agent_Builder", "material", self.sources, "자료를 검토해 줘.", generate)

    def test_delivery_is_reported_by_the_publisher(self):
        paper = self.paper([{"kind": "delivery", "detail": "작성 모델은 본문을 게시하지 않았습니다."}])
        self.assertEqual(paper["missing"], "")
        self.assertNotIn("추가로 필요한 자료", paper["body"])
        self.assertNotIn("게시하지 않았습니다", paper["body"])
        self.assertIn("사전자료 · page", paper["body"])

    def test_delivery_and_a_genuine_gap_can_coexist(self):
        needed = "사전자료가 바뀐 시각을 확인할 편집 이력이 필요합니다."
        paper = self.paper([{"kind": "delivery", "detail": "링크 전달 대기"},
                            {"kind": "source_material", "detail": needed}])
        self.assertEqual(paper["missing"], needed)
        self.assertIn(needed, paper["body"])
        self.assertNotIn("링크 전달 대기", paper["body"])

    def test_no_gap_waives_evidence_for_a_supplied_external_source(self):
        for kind in ("delivery", "source_material"):
            with self.subTest(kind=kind), self.assertRaisesRegex(RuntimeError, "외부 자료"):
                self.paper([{"kind": kind, "detail": "추가 항목"}], source=0)

    def test_verified_source_title_is_linked_with_its_finding_and_reply_permalink_is_omitted(self):
        page = "https://app.notion.com/p/" + "a"*32
        sources = [dict(self.sources[0], url="https://app.slack.com/archives/C1/p1234567890123456"),
                   dict(self.sources[1], kind="notion", url=page, name="인계 운영 기준")]
        def generate(*args):
            return {"topic": "인계", "heading": "대조 방법", "summary": "수신자가 대조합니다.", "body": "자료를 비교했습니다.",
                    "gaps": [], "evidence": [{"source": 0, "quote": "검토", "basis": "요청 범위를 확인했습니다."},
                                             {"source": 1, "quote": "버전을 대조", "basis": "수신자가 버전을 대조해야 합니다."}]}
        body = write_paper("Agent_Builder", "material", sources, "인계 조건", generate)["body"]
        self.assertIn(f"<{page}|인계 운영 기준> — 수신자가 버전을 대조", body)
        self.assertNotIn("slack.com", body)

    def test_source_title_and_body_are_from_the_same_verified_fetch(self):
        page = {"id": "doc", "metadata": {"type": "page"}, "title": "인계 운영 기준",
                "text": "<content>\n검토 본문\n</content>\n</page>"}
        item = {"type": "mcp_tool_call", "server": "codex_apps", "tool": "notion.fetch", "status": "completed",
                "arguments": {"id": "doc"}, "result": {"structured_content": page}}
        process = SimpleNamespace(returncode=0, stdout=json.dumps({"type": "item.completed", "item": item}))
        self.assertEqual(notion_page_document(process, "doc"), ("인계 운영 기준", "검토 본문"))
        self.assertEqual(notion_page_text(process, "doc"), "검토 본문")
        self.assertIsNone(notion_page_document(process, "다른 문서"))
