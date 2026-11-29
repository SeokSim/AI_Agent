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

    def test_verified_drive_source_uses_its_title_as_link_label(self):
        docs = "https://docs.google.com/document/d/template/edit"
        sources = [dict(self.sources[1], kind="drive", url=docs, name="검토 양식")]

        def generate(*args):
            return {"topic": "인계", "heading": "양식 확인", "summary": "양식을 확인했습니다.",
                    "body": "원문을 검토했습니다.", "gaps": [],
                    "evidence": [{"source": 0, "quote": "수신자가 자료 버전을", "basis": "인계 조건"}]}

        body = write_paper("Application_Writer", "material", sources, "양식 검토", generate)["body"]
        self.assertIn(f"<{docs}|검토 양식> — 인계 조건", body)

    def test_source_title_and_body_are_from_the_same_verified_fetch(self):
        page = {"id": "doc", "metadata": {"type": "page"}, "title": "인계 운영 기준",
                "text": "<content>\n검토 본문\n</content>\n</page>"}
        item = {"type": "mcp_tool_call", "server": "codex_apps", "tool": "notion.fetch", "status": "completed",
                "arguments": {"id": "doc"}, "result": {"structured_content": page}}
        process = SimpleNamespace(returncode=0, stdout=json.dumps({"type": "item.completed", "item": item}))
        self.assertEqual(notion_page_document(process, "doc"), ("인계 운영 기준", "검토 본문"))
        self.assertEqual(notion_page_text(process, "doc"), "검토 본문")
        self.assertIsNone(notion_page_document(process, "다른 문서"))

    def test_database_row_fetch_reads_only_the_page_body(self):
        body = "검토 의견<br />근거와 참고 자료"
        page = {"id": "doc", "metadata": {"type": "page"}, "title": "회의록",
                "text": "<page>\n<content>\n" + body + "\n</content>\n</page>\n\n"
                        '<parent-data-source-schema url="https://example.com/test-schema">\n'
                        "DB 속성 설명\n</parent-data-source-schema>"}
        item = {"type": "mcp_tool_call", "server": "codex_apps", "tool": "notion.fetch", "status": "completed",
                "arguments": {"id": "doc"}}

        def read(result):
            event = {"type": "item.completed", "item": {**item, "result": result}}
            return notion_page_document(SimpleNamespace(returncode=0, stdout=json.dumps(event)), "doc")

        for result in ({"structured_content": page}, {"structuredContent": page},
                       {"content": [{"type": "text", "text": json.dumps(page)}]}):
            with self.subTest(format=next(iter(result))):
                self.assertEqual(read(result), ("회의록", body))
        for changes in ({"id": "other"}, {"truncated": True}, {"unknown_block_count": 1},
                        {"unknown_block_ids": ["missing"]}, {"text": page["text"] + "\nunexpected trailer"}):
            with self.subTest(changes=changes):
                self.assertIsNone(read({"structured_content": {**page, **changes}}))
        self.assertIsNone(read({"isError": True, "structured_content": page}))
