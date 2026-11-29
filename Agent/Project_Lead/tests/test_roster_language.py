import unittest

from Agent.Project_Lead.meeting_protocol import roster_action


class RosterLanguageTests(unittest.TestCase):
    def test_meeting_start_with_explicit_acceptance_of_the_same_roster(self):
        for reply in ("회의를 시작하자 우선 그대로 진행해줘",
                      "회의를 시작하자. 그 명단으로 시작해줘.",
                      "미팅을 시작합시다, 일단 제안한 대로 하자"):
            with self.subTest(reply=reply):
                self.assertEqual(roster_action(reply), "approve")

    def test_compound_reply_with_question_condition_or_change_is_not_approval(self):
        for reply in ("회의를 시작하자 우선 그대로 진행해줘?",
                      "회의를 시작하자? 우선 그대로 진행해줘",
                      "가능하면 회의를 시작하자 우선 그대로 진행해줘",
                      "회의를 시작하자 우선 그대로 진행해줘, 인원이 맞으면",
                      "회의를 시작하자 우선 그대로 진행하지 마",
                      "회의를 시작하자 우선 그대로 진행해줘. 그런데 초대는 보류해",
                      "회의를 시작하자 우선 그대로 진행해줘. 코치도 추가해",
                      "회의를 시작하자 우선 코치는 빼고 그대로 진행해줘"):
            with self.subTest(reply=reply):
                self.assertNotEqual(roster_action(reply), "approve")
