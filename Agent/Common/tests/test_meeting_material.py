import unittest

from Agent.Common.meeting_material import write_paper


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
