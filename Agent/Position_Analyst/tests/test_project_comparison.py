import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from Agent.Position_Analyst.codex_model import valid_answer
from Agent.Position_Analyst.slack_runtime import Service
from Agent.Position_Analyst.storage import Store
from Agent.Position_Analyst.tests.test_slack_runtime import FOLLOWUP, ROOT, SCOPE, MockSlack, event, message_url


class ProjectComparisonTests(unittest.TestCase):
    def test_project_comparison_keeps_thread_context_without_creating_a_hiring_case(self):
        original = {"project_reply": "마감이 오늘이라 설치가 가능한 A를 선택합니다.", "cases": []}
        changed = {"project_reply": "마감이 이틀 늘어 더 저렴한 B를 추천합니다.", "cases": []}
        self.assertTrue(valid_answer(original))
        self.assertFalse(valid_answer({"project_reply": " ", "cases": []}))

        model = Mock()
        model.analyze.side_effect = [original, changed]
        slack = MockSlack()
        with tempfile.TemporaryDirectory() as folder:
            service = Service(Store(Path(folder) / "slack.sqlite3"), slack, "fake", SCOPE, model)
            service.receive(event(text="행사 장비 두 곳을 비교해 줘."))
            service.analyze_next()
            service.receive(event(ts=FOLLOWUP, thread=ROOT, text="준비 시간이 이틀 늘었어."))
            service.analyze_next()
            while service.post_next():
                pass

        _, _, history, cases = model.analyze.call_args.args
        self.assertEqual(history[-1]["answer"], original)
        self.assertEqual(cases, [])
        self.assertEqual(slack.posts[-1]["text"],
                         f"{changed['project_reply']}\n\n<{message_url(FOLLOWUP)}|Slack 요청 메시지>")
        self.assertEqual(slack.posts[-1]["thread_ts"], ROOT)
