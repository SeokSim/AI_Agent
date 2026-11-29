import unittest
from unittest.mock import Mock

from Agent.Project_Lead.meeting_protocol import roster_action
from Agent.Project_Lead.tests import test_meetings


TITLE = "제품 지원 준비"
KICKOFF = ("제품 팀의 포지션 지원 준비를 새 프로젝트로 시작하자. 내가 최종본을 확인할게.\n"
           "Position_Analyst와 Application_Writer는 근거를 읽고 Records_Coordinator는 기록을 맡아줘.\n"
           "내가 명단을 확인하면 한 번에 초대해서 프로젝트 채널에서 진행하자.")
ACCEPT = f"초대 명단을 확정하고 {TITLE} 프로젝트를 시작해줘"


class RosterRoutingTests(unittest.TestCase):
    def setUp(self):
        # Use the repository's Slack double, real queue, and normal Service entry point.
        self.case = test_meetings.TestMeetings()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.plan = {**self.case.roster_model({"request": KICKOFF}), "title": TITLE,
                     "participants": [{"role": role, "reason": "요청한 근거를 확인합니다."}
                                      for role in ("Position_Analyst", "Application_Writer", "Records_Coordinator")]}
        self.case.model.propose_roster = Mock(return_value=self.plan)

    def test_multiline_kickoff_then_named_consent_executes_once_across_restart(self):
        case = self.case
        root = case.dispatch("CHUB", KICKOFF)["event"]["ts"]
        case.run_pending()
        self.assertFalse(case.analysis)
        self.assertEqual(case.slack.created, 0)
        self.assertIn("그 명단으로 시작해줘", case.slack.posts[-1]["text"].splitlines()[-1])
        case.restart()
        # A real durable proposal can be approved even with the planner unavailable.
        msg = case.dispatch("CHUB", ACCEPT, root)
        case.run_pending()
        case.service.receive(msg)
        case.dispatch("CHUB", ACCEPT, root)
        case.run_pending()
        self.assertEqual(case.slack.created, 1)
        self.assertEqual(case.slack.members["CNEW1"], {"UOWNER", "ULEAD", "UPOS", "UWRITER", "URECORD"})
        self.assertEqual(sum(p["channel"] == "CNEW1" and p["thread_ts"] is None for p in case.slack.posts), 1)
        self.assertIn("초대가 완료", case.slack.posts[-1]["text"])

    def test_same_title_needs_published_proposal_before_owner_reply(self):
        case = self.case
        root = case.dispatch("CHUB", KICKOFF)["event"]["ts"]
        case.service.process_next()
        case.dispatch("CHUB", ACCEPT, root)
        case.run_pending()
        case.dispatch("CHUB", ACCEPT, root, user="UOTHER")
        case.run_pending()
        self.assertEqual(case.slack.created, 0)
        self.assertIn("참여 제안이 보이면", "\n".join(r["text"] for r in case.slack.posts))
        case.dispatch("CHUB", ACCEPT, root)
        case.run_pending()
        self.assertEqual(case.slack.created, 1)

    def test_unchanged_roster_start_replies_each_use_one_published_proposal(self):
        self.assertEqual(roster_action("맞아"), "discuss")
        for reply in ("이 명단으로 초대하고 첫 회의를 시작하자", "제발 좀 시작하자",
                      "좋아, 그 명단으로 시작해줘.", "맞아 그 명단으로 시작해줘"):
            with self.subTest(reply=reply):
                case = test_meetings.TestMeetings()
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.model.propose_roster = Mock(return_value=self.plan)
                root = case.dispatch("CHUB", KICKOFF)["event"]["ts"]
                case.service.process_next()
                case.dispatch("CHUB", reply, root)
                case.run_pending()
                self.assertEqual(case.slack.created, 0, "reply preceding actual publication")
                case.dispatch("CHUB", reply, root, user="UOTHER")
                case.run_pending()
                self.assertEqual(case.slack.created, 0, "wrong sender")
                approval = case.dispatch("CHUB", reply, root)
                case.run_pending()
                case.service.receive(approval)
                case.dispatch("CHUB", reply, root)
                case.run_pending()
                case.model.propose_roster.assert_called_once()
                self.assertEqual(case.slack.created, 1)
                self.assertEqual(len(case.slack.invites), len(set(case.slack.invites)))
                self.assertEqual(sum(p["channel"] == "CNEW1" and p["thread_ts"] is None for p in case.slack.posts), 1)
                self.assertIn("초대가 완료", case.slack.posts[-1]["text"])
                self.assertNotEqual(roster_action(reply + ". 단, 명단은 수정해야 해"), "approve")

    def test_prose_roster_from_legacy_thread_only_generates_a_real_proposal(self):
        case = self.case
        root = case.dispatch("CHUB", "지원 준비를 도와줘")["event"]["ts"]
        case.run_pending()
        case.dispatch("CHUB", ACCEPT, root)
        case.run_pending()
        self.assertEqual(case.slack.created, 0)
        with case.flow.state.db() as db:
            self.assertEqual(case.flow.roster_dialog(db, root, "UOWNER")["state"], "pending")
        self.assertIn("그 명단으로 시작해줘", case.slack.posts[-1]["text"])

    def test_wrong_project_keeps_the_pending_proposal_and_cannot_authorize(self):
        case = self.case
        root = case.dispatch("CHUB", KICKOFF)["event"]["ts"]
        case.run_pending()
        case.dispatch("CHUB", ACCEPT.replace(TITLE, "다른 안건"), root)
        case.run_pending()
        self.assertEqual(case.slack.created, 0)
        self.assertIn(f"프로젝트는 ‘{TITLE}’", case.slack.posts[-1]["text"])
        case.model.propose_roster.assert_called_once()
        case.dispatch("CHUB", ACCEPT, root)
        case.run_pending()
        self.assertEqual(case.slack.created, 1)

    def test_only_unconditional_consent_to_the_displayed_project_is_accepted(self):
        self.assertEqual(roster_action(ACCEPT), "discuss")
        for text in (ACCEPT + "?", "‘" + ACCEPT + "’", ACCEPT + "라고 하면 될까?", "나중에 " + ACCEPT,
                     ACCEPT.replace("확정하고", "확정하면"), ACCEPT.replace("확정하고", "확정하지 말고"),
                     ACCEPT.replace(TITLE, TITLE + "에서 코치를 제외한"), ACCEPT + ". 단, 기록 담당은 빼줘"):
            with self.subTest(reply=text):
                self.assertNotEqual(roster_action(text, project_title=TITLE), "approve")

    def test_status_links_to_sent_proposal_without_superseding_it(self):
        case = self.case
        root = case.dispatch("CHUB", KICKOFF)["event"]["ts"]
        case.run_pending()
        proposal_ts = case.slack.posts[-1]["ts"]
        with case.flow.state.db() as db:
            pending = case.flow.roster_dialog(db, root, "UOWNER")
        for question in ("진행 중이야?", "초대됐어?", "진행 상황"):
            case.dispatch("CHUB", question, root)
            case.run_pending()
            answer = case.slack.posts[-1]["text"]
            self.assertIn(f"p{proposal_ts.replace('.', '')}?thread_ts={root}", answer)
            self.assertIn("그 명단으로 시작해줘", answer.splitlines()[-1])
        with case.flow.state.db() as db:
            self.assertEqual(case.flow.roster_dialog(db, root, "UOWNER"), pending)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM lead_project_proposals").fetchone()[0], 1)
            self.assertFalse(case.flow.latest_roster(db, root, "UOWNER").get("held"))
        case.model.propose_roster.assert_called_once()
        self.assertEqual(case.slack.created, 0)
        case.dispatch("CHUB", ACCEPT, root)
        case.run_pending()
        invites = list(case.slack.invites)
        case.dispatch("CHUB", "초대됐어?", root)
        case.run_pending()
        self.assertIn("초대가 완료", case.slack.posts[-1]["text"])
        self.assertEqual(case.slack.invites, invites)

    def test_status_preserves_generic_decision_lookup_and_compound_replies_are_not_status(self):
        case = self.case
        root = case.dispatch("CHUB", KICKOFF)["event"]["ts"]
        case.run_pending()
        # The existing explicit general status command remains available in a roster thread.
        case.dispatch("CHUB", "현재 요청 진행 상황", root)
        case.run_pending()
        self.assertIn("확정 결정 기록", case.slack.posts[-1]["text"])
        case.dispatch("CHUB", "진행 상황. 코치를 추가할지는 더 생각해볼게", root)
        case.run_pending()
        self.assertEqual(case.model.propose_roster.call_count, 2)
        self.assertEqual(case.slack.created, 0)

    def test_approval_help_keeps_the_posted_roster_but_participant_amendment_gets_a_new_proposal(self):
        case = self.case
        root = case.dispatch("CHUB", KICKOFF)["event"]["ts"]
        case.run_pending()
        original = case.slack.posts[-1]
        self.assertIn("[승인 대기건]", original["text"].splitlines()[0])
        for question in ("어떻게 승인해?", "뭐라고 답하면 돼?", "이 명단을 어떻게 승인하면 되나요?"):
            case.dispatch("CHUB", question, root)
            case.run_pending()
            self.assertIn(f"p{original['ts'].replace('.', '')}?thread_ts={root}", case.slack.posts[-1]["text"])
            self.assertIn("그 명단으로 시작해줘", case.slack.posts[-1]["text"].splitlines()[-1])
        case.model.propose_roster.assert_called_once()
        case.model.propose_roster.return_value = {**self.plan, "participants": self.plan["participants"][:1]}
        case.dispatch("CHUB", "어떻게 승인해? 이번에는 포지션 분석 역할만 남겨줘.", root)
        case.run_pending()
        self.assertEqual(case.model.propose_roster.call_count, 2)
        self.assertEqual(case.slack.created, 0)
        revised = case.slack.posts[-1]["text"]
        self.assertIn("[승인 대기건]", revised.splitlines()[0])
        self.assertIn("Position_Analyst", revised)
        self.assertNotIn("Application_Writer", revised)

    def test_status_exposes_no_proposal_link_until_delivery_confirmed(self):
        case = self.case
        root = case.dispatch("CHUB", KICKOFF)["event"]["ts"]
        case.service.process_next()
        event = dict(channel="CHUB", thread_ts=root, user="UOWNER")
        with case.flow.state.db() as db:
            self.assertNotIn("https://", case.flow.roster_status(db, event))
            self.assertIn("게시는 아직", case.flow.roster_status(db, event))
            pending = case.flow.roster_dialog(db, root, "UOWNER")
            db.execute("UPDATE lead_outbox SET state='rejected',slack_ts=? WHERE delivery=?", (root, pending["delivery"]))
            self.assertNotIn("https://", case.flow.roster_status(db, event))
            self.assertIn("문제를 해결한 뒤", case.flow.roster_status(db, event))

    def test_malformed_model_output_is_repaired_once_without_reasking_user(self):
        case = self.case
        case.model.propose_roster.side_effect = [{**self.plan, "scope": "x" * 401}, self.plan]
        case.dispatch("CHUB", KICKOFF)
        case.run_pending()
        contexts = [args.args[0] for args in case.model.propose_roster.call_args_list]
        self.assertEqual([c["request"] for c in contexts], [KICKOFF, KICKOFF])
        self.assertIn("scope", contexts[1]["validation_error"])
        self.assertIn("회의 참여 제안", case.slack.posts[-1]["text"])
        self.assertEqual(case.slack.created, 0)

    def test_retry_reuses_original_request_after_two_invalid_plans(self):
        case = self.case
        case.model.propose_roster.side_effect = [{}, {}, self.plan]
        root = case.dispatch("CHUB", KICKOFF)["event"]["ts"]
        case.run_pending()
        self.assertIn("명단 다시 준비해줘", case.slack.posts[-1]["text"].splitlines()[-1])
        case.dispatch("CHUB", "명단 다시 준비해줘", root)
        case.run_pending()
        self.assertEqual(case.model.propose_roster.call_args.args[0]["earlier_request"], KICKOFF)
        self.assertIn("회의 참여 제안", case.slack.posts[-1]["text"])
