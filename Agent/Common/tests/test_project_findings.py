import unittest

from Agent.Common.formal_meeting_papers import unversioned_paper


class ProjectFindingTests(unittest.TestCase):
    def paper(self, disagreement, impact, quote="두 단계로 확인했다."):
        data = {"thread_ts": "1800000000.000001", "agenda_title": "업무 흐름 검토",
                "project_name": "자료 검토", "question": "어떤 인계가 필요한가요?"}
        materials = [{"name": "검토 원본", "text": "담당자가 두 단계로 확인했다.",
                      "external": True, "url": "", "kind": "local"}]

        def generate(*args):
            return {"topic": data["agenda_title"], "heading": "검토 결과", "summary": "두 단계를 대조했습니다.",
                    "body": "두 단계의 담당자를 정합니다.", "gaps": [],
                    "evidence": [{"source": 0, "quote": quote, "basis": "원문에 두 단계가 있습니다."}],
                    "disagreement": disagreement, "impact": impact}

        return unversioned_paper("Position_Analyst", data, "CDEMO", None, None, generate,
                                 project_sources=materials)

    def test_long_findings_keep_full_paper_and_whole_slack_sentence(self):
        first = "두 담당자는 결과를 사용할 시점에 이견이 있습니다."
        disagreement = first + "\n" + "서로 다른 사례의 근거를 구분합니다. " * 20 + "마지막 의견입니다."
        impact = "검토 기간과 다음 담당자의 작업 가능 시간에 따라 " * 15 + "일정이 달라집니다."
        doc, reply = self.paper(disagreement, impact)
        self.assertIn(disagreement, doc["body"])
        self.assertIn(impact, doc["body"])
        self.assertEqual(reply["disagreement"], first)
        self.assertIn("역할 문서", reply["impact"])
        self.assertLessEqual(len(reply["impact"]), 200)

    def test_absent_optional_findings_leave_an_evidence_based_result(self):
        for empty in ("", " \n", None):
            with self.subTest(empty=empty):
                doc, reply = self.paper(empty, empty)
                self.assertIn("두 단계의 담당자", doc["body"])
                self.assertIn("제시되지 않았습니다", reply["disagreement"])
                self.assertIn("제시되지 않았습니다", reply["impact"])
                self.assertEqual(doc["missing"], "")

    def test_uncorroborated_evidence_still_blocks(self):
        with self.assertRaisesRegex(RuntimeError, "근거를 원문과 대조"):
            self.paper("", "영향 검토 중", quote="원문에 없는 근거")
