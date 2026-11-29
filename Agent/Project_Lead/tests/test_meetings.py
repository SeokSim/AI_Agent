from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace


sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from Agent.Project_Lead.codex_model import AnalysisError
from Agent.Project_Lead.meeting_protocol import QUESTION, RECORD_REPLY, RECORD_REQUEST, ROLE_REPLY, ROLE_REQUEST
from Agent.Project_Lead.meetings import Meetings
from Agent.Project_Lead.slack_runtime import Service
from Agent.Project_Lead.storage import Store


SCOPE = dict(team_id="TTEAM", app_id="ALEAD", channel_id="CHUB", user_id="UOWNER",
             bot_id="BLEAD", bot_user_id="ULEAD")
PAGE_ID = "00000000-0000-4000-8000-000000000001"
PAGE_URL = "https://app.notion.com/p/" + PAGE_ID.replace("-", "")
VERSION = "demo-v1"
SOURCE_QUOTE = "첫 단계의 예상 소요 시간은 두 시간입니다."
SOURCE_BODY = f"자료 버전 · {VERSION}\n\n{SOURCE_QUOTE}"
ROLES = {
    "Project_Coach": dict(app_id="ACOACH", bot_id="BCOACH", bot_user_id="UCOACH", enabled=True),
    "Position_Analyst": dict(app_id="APOS", bot_id="BPOS", bot_user_id="UPOS", enabled=True),
    "Application_Writer": dict(app_id="AWRITER", bot_id="BWRITER", bot_user_id="UWRITER", enabled=True),
    "Records_Coordinator": dict(app_id="ARECORD", bot_id="BRECORD", bot_user_id="URECORD", enabled=True),
}


class FakeSlack:
    def __init__(self):
        self.channels = {}
        self.members = {}
        self.posts = []
        self.created = 0
        self.serial = 0
        self.invites = []
        self.fail_invitation = set()
        self.lose_creation = False
        self.lose_post = False

    def timestamp(self):
        self.serial += 1
        return f"1900000000.{self.serial:06}"

    def conversations_list(self, **kwargs):
        return {"channels": list(self.channels.values())}

    def conversations_info(self, *, channel):
        return {"channel": self.channels[channel]}

    def conversations_create(self, *, name, is_private):
        self.created += 1
        channel = f"CNEW{self.created}"
        info = dict(id=channel, name=name, is_private=is_private, creator="ULEAD", created=int(time.time()))
        self.channels[channel] = info
        self.members[channel] = {"ULEAD"}
        if self.lose_creation:
            self.lose_creation = False
            raise TimeoutError
        return {"channel": info}

    def conversations_members(self, *, channel, **kwargs):
        return {"members": sorted(self.members[channel])}

    def conversations_invite(self, *, channel, users):
        targets = users.split(",")
        if self.fail_invitation.intersection(targets) and len(targets) > 1:
            raise ValueError("invite_failed")
        self.invites.extend(targets)
        if self.fail_invitation.intersection(targets):
            raise TimeoutError
        self.members[channel].update(targets)
        return {"ok": True}

    def bots_info(self, *, bot):
        role, ids = next((r, info) for r, info in ROLES.items() if info["bot_id"] == bot)
        return {"bot": dict(name=role, app_id=ids["app_id"], user_id=ids["bot_user_id"])}

    def users_info(self, *, user):
        return {"user": {"id": user, "team_id": "TTEAM", "is_bot": user == "UCOACH"}}

    def chat_postMessage(self, **kwargs):
        post = dict(ts=self.timestamp(), bot_id="BLEAD", **kwargs)
        self.posts.append(post)
        if self.lose_post:
            self.lose_post = False
            raise TimeoutError
        return {"ts": post["ts"]}

    def conversations_replies(self, *, channel, ts, **kwargs):
        return {"messages": [p for p in self.posts if (p["channel"], p["thread_ts"]) == (channel, ts)]}

    def conversations_history(self, *, channel, **kwargs):
        return {"messages": [p for p in self.posts if p["channel"] == channel and not p["thread_ts"]]}


class TestMeetings(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.sqlite3"
        self.slack = FakeSlack()
        self.analysis = []
        self.consultations = []
        self.refine = False
        self.pre_read_body = SOURCE_BODY
        self.pre_read_fetches = []
        self.restart()

    def analyze(self, text, history, decisions, *, project_state=None):
        self.analysis.append((text, history, decisions))
        return {"reply": "기획 결과", "confirmed_decisions": ["가상 안건"]}

    def review(self, meeting):
        self.consultations.append(deepcopy(meeting))
        if self.refine:
            return dict(summary="요약", disagreements="일정 결론이 다름", recommendation="B",
                        recheck=["Project_Coach"], followup_question="선택지 B의 최소 시간을 알려 주세요.")
        return dict(summary="검토 요약", recommendation="A", reason="범위를 확인했습니다.")

    def fetch_pre_read(self, page_id):
        self.pre_read_fetches.append(page_id)
        if self.pre_read_body is None:
            raise AnalysisError("본문 접근 실패")
        return self.pre_read_body

    def restart(self):
        self.base = Store(self.path)
        self.base.bind(SCOPE)
        self.base.recover()
        self.model = SimpleNamespace(ask=self.analyze, review_meeting=self.review, fetch_pre_read=self.fetch_pre_read)
        self.flow = Meetings(self.base, self.slack, SCOPE, self.model, ROLES)
        self.flow.recover()
        self.service = Service(self.base, self.slack, SCOPE, self.model, self.flow)

    def payload(self, channel, text="", thread=None, user="UOWNER", role=None, meta=None):
        ts = self.slack.timestamp()
        event = dict(type="message", ts=ts, channel=channel, text=text, user=user)
        if thread:
            event["thread_ts"] = thread
        if role:
            ids = ROLES[role]
            event.update(bot_id=ids["bot_id"], app_id=ids["app_id"], user=ids["bot_user_id"],
                         subtype="bot_message", metadata=meta)
        return dict(type="event_callback", event_id=f"Ev{self.slack.serial}", team_id="TTEAM",
                    api_app_id="ALEAD", event=event)

    def dispatch(self, channel, text, thread=None, **kwargs):
        event = self.payload(channel, text, thread, **kwargs)
        self.service.receive(event)
        return event

    def run_pending(self, future=0):
        now = time.time() + future
        for _ in range(150):
            if not (self.service.post_next(now) or self.service.process_next()):
                return
        self.fail("meeting queue did not drain")

    def propose(self, project="PM-DEMO", name="private-demo", roles="", extra=""):
        event = self.dispatch("CHUB", f"프로젝트 제안 {project} {name}\n목적: 일정 검토\n범위: 가상 자료 1건"
                              + (f"\n역할: {roles}" if roles else "") + extra)
        self.run_pending()
        thread = event["event"]["ts"]
        return thread, "P-" + thread.replace(".", "")

    def provision(self, roles="", extra=""):
        hub, key = self.propose(roles=roles, extra=extra)
        self.dispatch("CHUB", f"프로젝트 승인 PM-DEMO {key}", hub)
        self.run_pending()
        return hub, "CNEW1"

    def test_kickoff_hold_survives_restart_and_rejects_all_old_project_codes(self):
        old_thread, old_code = self.propose()
        current_thread, current_code = self.propose()
        self.dispatch("CHUB", "프로젝트 보류 PM-DEMO", current_thread)
        self.run_pending()
        self.restart()
        self.dispatch("CHUB", f"프로젝트 승인 PM-DEMO {old_code}", old_thread)
        self.dispatch("CHUB", f"프로젝트 승인 PM-DEMO {current_code}", current_thread)
        self.run_pending()
        self.assertIsNone(self.flow.state.project_for("CNEW1"))
        self.assertEqual(2, sum("보류된 착수 제안" in post["text"] for post in self.slack.posts))
        self.provision()
        self.assertEqual("ready", self.flow.state.project_for("CNEW1")["phase"])

    def start_meeting(self, channel, roles="", tasks=""):
        event = self.dispatch(channel, "회의 실행안\n목표: 범위 선택\n결정: 이번 주 실행 범위"
                              + (f"\n역할: {roles}" if roles else "") + tasks)
        self.run_pending()
        return event["event"]["ts"]

    def posts(self, kind, thread):
        return [post for post in self.slack.posts if post["thread_ts"] == thread
                and (post.get("metadata") or {}).get("event_type") == kind]

    def test_formal_review_waits_for_each_verified_paper_and_each_peer_reply(self):
        roles = ["Project_Coach", "Position_Analyst"]
        papers = []
        receipts = {}
        catalog = SimpleNamespace(saved_papers=lambda *scope: papers if scope == ("TTEAM", "CNEW1", thread) else [],
                                  identifier=lambda *key: key, receipt=receipts.get)
        self.flow.documents = catalog
        _, channel = self.provision(roles=",".join(roles))
        thread = self.start_meeting(channel, ",".join(roles), f"\n사전자료: {PAGE_URL} | {VERSION}")
        initial = self.posts(ROLE_REQUEST, thread)
        source = dict(pre_read_version=VERSION, pre_read_quote=SOURCE_QUOTE, paper_workflow=1)
        self.assertEqual(2, len(initial))
        for number, request in enumerate(initial, 2):
            data = request["metadata"]["event_payload"]
            url = f"https://app.notion.com/p/{number:032x}"
            self.assertEqual("private-demo", data["project_name"])
            self.assertEqual("실행안", data["agenda_title"])
            self.respond(channel, thread, request, paper_url=url, **source)
            self.run_pending()
            self.assertNotIn(data["role"], self.meeting(thread)["paper_results"])
            papers.append(dict(role=data["role"], url=url, ts=request["ts"], project=data["project_name"],
                               topic=data["agenda_title"]))
            self.respond(channel, thread, request, paper_url=url, **source)
            self.run_pending()
        rounds = self.posts(ROLE_REQUEST, thread)
        self.assertEqual(4, len(rounds))
        self.assertFalse(self.posts(QUESTION, thread))
        self.restart()
        self.flow.documents = catalog
        for request in rounds[2:]:
            data = request["metadata"]["event_payload"]
            role = data["role"]
            self.assertEqual("peers", data["paper_phase"])
            self.assertEqual(set(roles), set(data["peer_papers"]))
            own = data["peer_papers"][role]["url"]
            self.respond(channel, thread, request, paper_url=own, paper_phase="peers", peer_roles=[], **source)
            self.run_pending()
            review_url = PAGE_URL + "#" + request["ts"].replace(".", "")
            peers = [name for name in roles if name != role]
            self.respond(channel, thread, request, paper_url=own, paper_phase="peers", peer_roles=peers,
                         peer_review_url=review_url, **source)
            self.run_pending()
            self.assertNotIn(role, self.meeting(thread)["peer_results"])
            receipts["TTEAM", channel, thread, request["ts"], role] = dict(state="saved", url=review_url)
            self.respond(channel, thread, request, paper_url=own, paper_phase="peers",
                         peer_roles=peers, peer_review_url=review_url, **source)
            self.run_pending()
        self.assertEqual(set(roles), set(self.meeting(thread)["peer_results"]))
        self.assertEqual(1, len(self.posts(QUESTION, thread)))
        self.assertEqual(4, len(self.posts(ROLE_REQUEST, thread)))

    def meeting(self, thread):
        with self.flow.state.db() as db:
            return json.loads(db.execute("SELECT body FROM lead_meetings WHERE thread=?", (thread,)).fetchone()[0])

    def respond(self, channel, thread, request, role=None, **patch):
        data = request["metadata"]["event_payload"]
        role = role or data["role"]
        keys = ("project_id", "agenda_id", "request_id", "thread_ts")
        payload = {**{key: data[key] for key in keys}, "role": role, "conclusion": "2시간",
                   "evidence": "가상 비교표 1행", "disagreement": "없음", "impact": "한 흐름만 실행", **patch}
        return self.dispatch(channel, "담당 역할 회신", thread, role=role,
                             meta={"event_type": ROLE_REPLY, "event_payload": payload})

    def test_original_hub_and_thread_continue_without_mention(self):
        root = self.dispatch("CHUB", "개인 과제 두 개의 우선순위")
        self.run_pending()
        self.restart()
        self.dispatch("CHUB", "시간이 2시간 줄었어", root["event"]["ts"])
        self.run_pending()
        self.assertEqual(self.analysis[-1][1][0]["text"], "개인 과제 두 개의 우선순위")
        self.assertEqual(self.analysis[-1][2], ["가상 안건"])

    def roster_model(self, context):
        self.roster_context = context
        roles = (["Project_Coach"] if "코치만" in context["request"] else ["Project_Coach", "Position_Analyst"])
        return {"question": "", "title": "포트폴리오 방향", "project_id": "", "channel_name": "portfolio-planning",
                "goal": "지원 준비", "scope": "첫 주의 범위", "opening": "이번 주에 보여 줄 결과물은 무엇일까요?",
                "discussion": "", "participants": [{"role": role, "reason": "과제와 경험을 비교합니다."} for role in roles]}

    def test_natural_roster_approval_one_batch_and_one_opening(self):
        root = self.dispatch("CHUB", "지원용 포트폴리오가 목적이야.").get("event")["ts"]
        self.run_pending()
        self.model.propose_roster = self.roster_model
        self.dispatch("CHUB", "이제 회의를 시작하자", root)
        self.run_pending()
        self.assertIn("포트폴리오", self.roster_context["thread"][0]["request"])
        self.assertIn("Position_Analyst", self.slack.posts[-1]["text"])
        self.assertEqual(self.slack.created, 0)
        self.dispatch("CHUB", "그 명단으로 초대해도 될까?", root)
        self.run_pending()
        self.dispatch("CHUB", "아직 승인 안 해. 코치만 필요해", root)
        self.run_pending()
        self.assertIn("Project_Coach", self.slack.posts[-1]["text"])
        self.assertNotIn("Position_Analyst", self.slack.posts[-1]["text"])
        self.assertEqual(self.slack.created, 0)
        self.restart()
        self.model.propose_roster = self.roster_model
        self.dispatch("CHUB", "그 명단으로 시작해줘", root, user="UOTHER")
        self.run_pending()
        self.assertEqual(self.slack.created, 0)
        approved = self.dispatch("CHUB", "좋아, 그 명단으로 시작해줘.", root)
        self.run_pending()
        self.service.receive(approved)
        self.run_pending()
        self.assertEqual(self.slack.members["CNEW1"], {"UOWNER", "ULEAD", "UCOACH"})
        self.assertEqual(self.flow.conversation_context(root)["joined_roles"], ["Project_Coach"])
        kickoff = [p for p in self.slack.posts if p["channel"] == "CNEW1" and p["thread_ts"] is None]
        self.assertEqual(len(kickoff), 1)
        self.assertIsNone(kickoff[0]["thread_ts"])
        self.assertIn("결과물", kickoff[0]["text"])
        self.assertIn("담당자에게 전달", kickoff[0]["text"].splitlines()[-1])
        self.assertEqual(["Project_Coach"], [p["metadata"]["event_payload"]["role"]
                         for p in self.posts(ROLE_REQUEST, kickoff[0]["ts"])])
        self.assertTrue(any("첫 회의 스레드에서 논의" in post["text"].splitlines()[-1]
                            for post in self.slack.posts if post["channel"] == "CHUB"))
        self.assertEqual(self.slack.created, 1)

    def test_partial_natural_roster_retries_only_missing_and_opens_after_last_invite(self):
        self.model.propose_roster = self.roster_model
        self.slack.fail_invitation.add("UCOACH")
        root = self.dispatch("CHUB", "포트폴리오 프로젝트 회의를 시작해줘")["event"]["ts"]
        self.run_pending()
        self.dispatch("CHUB", "응", root)
        self.run_pending()
        self.assertFalse(any(p["channel"] == "CNEW1" for p in self.slack.posts))
        self.assertEqual(self.flow.state.project_for("CNEW1")["phase"], "partial")
        self.assertIn("남은 초대 다시 해줘", self.slack.posts[-1]["text"].splitlines()[-1])
        self.restart()
        self.slack.fail_invitation.clear()
        self.dispatch("CHUB", "남은 초대 다시 해줘", root)
        self.run_pending()
        self.assertEqual(self.slack.invites.count("UPOS"), 1)
        self.assertEqual(self.flow.state.project_for("CNEW1")["phase"], "ready")
        self.assertEqual(sum(p["channel"] == "CNEW1" and p["thread_ts"] is None for p in self.slack.posts), 1)

    def test_unchanged_roster_reuses_channel_and_new_thread_without_another_approval(self):
        self.model.propose_roster = self.roster_model
        root = self.dispatch("CHUB", "포트폴리오 프로젝트 회의를 시작하자")["event"]["ts"]
        self.run_pending()
        self.dispatch("CHUB", "그 명단으로 회의 시작해줘", root)
        self.run_pending()
        invites = self.slack.invites[:]
        self.dispatch("CHUB", "다음 주 회의를 열어보자", root)
        self.run_pending()
        meetings = [p for p in self.slack.posts if p["channel"] == "CNEW1" and p["thread_ts"] is None]
        self.assertEqual(len(meetings), 2)
        self.assertTrue(all(post["thread_ts"] is None for post in meetings))
        self.assertEqual(self.slack.invites, invites)
        self.assertEqual(self.slack.created, 1)

    def test_same_title_in_other_threads_requires_project_or_channel_identification(self):
        def named_project(context):
            project = next((key for key in ("DEMO-ONE", "DEMO-TWO") if key in context["request"]), "")
            name = "demo-two" if project == "DEMO-TWO" else "demo-one"
            return {**self.roster_model(context), "title": "전시 설치", "project_id": project, "channel_name": name}

        self.model.propose_roster = named_project
        for project in ("DEMO-ONE", "DEMO-TWO"):
            root = self.dispatch("CHUB", f"{project} 회의를 시작하자")["event"]["ts"]
            self.run_pending()
            self.dispatch("CHUB", "응", root)
            self.run_pending()
        self.assertEqual(self.flow.state.project_for("CNEW2")["project"], "DEMO-TWO")
        self.assertEqual(sum(p["channel"] == "CNEW1" and p["thread_ts"] is None for p in self.slack.posts), 1)
        other = self.dispatch("CHUB", "전시 설치 회의를 시작하자")["event"]["ts"]
        self.run_pending()
        self.assertIn("기존 채널을 지정", self.slack.posts[-1]["text"])
        self.dispatch("CHUB", "<#CNEW2|demo-two>에서 회의를 시작하자", other)
        self.run_pending()
        self.dispatch("CHUB", "응", other)
        self.run_pending()
        self.assertEqual(sum(p["channel"] == "CNEW2" and p["thread_ts"] is None for p in self.slack.posts), 2)
        self.assertEqual(self.slack.created, 2)

    def test_invite_directory_cannot_reassign_a_configured_role_identity(self):
        with self.assertRaisesRegex(ValueError, "중복 ID"):
            Meetings(self.base, self.slack, SCOPE, self.model, {"Project_Coach": ROLES["Project_Coach"]},
                     directory_roles={"Position_Analyst": ROLES["Project_Coach"]})

    def test_mention_directory_invite_and_lost_opening_are_independent_of_formal_reviewer_access(self):
        dedicated = dict(ROLES)
        dedicated.pop("Position_Analyst")
        self.flow = Meetings(self.base, self.slack, SCOPE, self.model, dedicated, directory_roles=ROLES)
        self.service.meetings = self.flow
        self.model.propose_roster = self.roster_model
        root = self.dispatch("CHUB", "포트폴리오 회의를 시작해줘")["event"]["ts"]
        self.run_pending()
        self.dispatch("CHUB", "응", root)
        self.service.process_next()
        self.service.post_next(time.time())
        self.service.process_next()
        self.slack.lose_post = True
        self.service.post_next(time.time())
        self.run_pending(future=600)
        project = self.flow.state.project_for("CNEW1")
        self.assertIn("Position_Analyst", project["body"]["verified"])
        self.assertIsNone(self.flow.participant(project, "Position_Analyst"))
        self.assertEqual(1, sum(not p["thread_ts"] and p["channel"] == "CNEW1" for p in self.slack.posts))
        with self.flow.state.db() as db:
            self.assertEqual("sent", db.execute("SELECT state FROM lead_outbox WHERE thread=''").fetchone()[0])

    def test_natural_roster_cannot_approve_unpublished_list_or_accept_other_thread(self):
        self.model.propose_roster = self.roster_model
        root = self.dispatch("CHUB", "이번 회의를 시작하자")["event"]["ts"]
        self.service.process_next()
        # The request reached Slack before the bot actually published the roster.
        self.dispatch("CHUB", "그대로 초대해줘", root)
        self.run_pending()
        self.dispatch("CHUB", "그대로 초대해줘")
        self.run_pending()
        self.assertEqual(self.slack.created, 0)
        self.dispatch("CHUB", "회의는 보류하자", root)
        self.run_pending()
        self.dispatch("CHUB", "응", root)
        self.run_pending()
        self.assertEqual(self.slack.created, 0)

    def test_new_approved_proposal_adds_a_role_to_the_same_channel(self):
        _, channel = self.provision("Project_Coach")
        root, token = self.propose(roles="Project_Coach, Records_Coordinator", extra=f"\n기존채널: {channel}")
        self.assertNotIn("URECORD", self.slack.members[channel])
        self.dispatch("CHUB", f"프로젝트 승인 PM-DEMO {token}", root)
        self.run_pending()
        self.assertEqual(self.slack.created, 1)
        self.assertEqual(self.slack.members[channel], {"ULEAD", "UOWNER", "UCOACH", "URECORD"})
        linked = self.flow.state.project_for(channel)
        self.assertEqual(linked["body"]["roles"], ["Project_Coach", "Records_Coordinator"])

    def test_shared_pre_read_validates_role_version_and_quote_before_synthesis(self):
        _, channel = self.provision("Project_Coach")
        thread = self.start_meeting(channel, "Project_Coach", f"\n사전자료: <{PAGE_URL}|사전 자료> | {VERSION}")
        request, = self.posts(ROLE_REQUEST, thread)
        data = request["metadata"]["event_payload"]
        self.assertEqual(data["pre_read"], dict(page_id=PAGE_ID, url=PAGE_URL, version=VERSION))
        self.assertNotIn(SOURCE_QUOTE, request["text"])

        self.respond(channel, thread, request, pre_read_version="AA-old", pre_read_quote=SOURCE_QUOTE)
        self.respond(channel, thread, request, pre_read_version=VERSION, pre_read_quote="문서에 없는 근거 문장입니다.")
        self.run_pending()
        self.assertEqual(self.posts(QUESTION, thread), [])
        self.assertEqual(self.meeting(thread)["results"], {})
        notices = [post for post in self.slack.posts if "사전 자료 근거 확인 대기" in post["text"]]
        self.assertEqual(len(notices), 1)

        self.respond(channel, thread, request, pre_read_version=VERSION, pre_read_quote=SOURCE_QUOTE)
        self.run_pending()
        self.assertEqual(len(self.posts(QUESTION, thread)), 1)
        self.assertEqual(self.consultations[0]["pre_read_text"], SOURCE_BODY)
        self.assertEqual(self.consultations[0]["results"]["Project_Coach"]["pre_read_quote"], SOURCE_QUOTE)
        self.assertEqual(self.pre_read_fetches, [PAGE_ID, PAGE_ID])

    def test_shared_pre_read_recovers_after_restart_and_correct_version(self):
        _, channel = self.provision("Project_Coach")
        self.pre_read_body = None
        thread = self.start_meeting(channel, "Project_Coach", f"\n사전자료: {PAGE_URL} | {VERSION}")
        self.assertEqual(self.meeting(thread)["stage"], "material_pending")
        self.assertEqual(self.posts(ROLE_REQUEST, thread), [])

        self.restart()
        self.pre_read_body = SOURCE_BODY.replace(VERSION, "AA-old")
        self.dispatch(channel, "자료 재확인", thread)
        self.run_pending()
        self.assertEqual(self.meeting(thread)["stage"], "material_pending")
        self.assertEqual(self.posts(ROLE_REQUEST, thread), [])
        self.assertEqual(self.posts(QUESTION, thread), [])

        self.pre_read_body = SOURCE_BODY
        self.dispatch(channel, "자료 재확인", thread)
        self.run_pending()
        self.assertEqual(len(self.posts(ROLE_REQUEST, thread)), 1)

    def test_shared_pre_read_blocks_decision_when_body_changes_with_same_version(self):
        _, channel = self.provision("Project_Coach")
        thread = self.start_meeting(channel, "Project_Coach", f"\n사전자료: {PAGE_URL} | {VERSION}")
        request, = self.posts(ROLE_REQUEST, thread)
        self.pre_read_body = f"{SOURCE_BODY}\n후속 검증의 가용 시간이 줄었습니다."
        self.respond(channel, thread, request, pre_read_version=VERSION, pre_read_quote=SOURCE_QUOTE)
        self.run_pending()
        self.assertEqual(self.meeting(thread)["stage"], "material_pending")
        self.assertEqual(self.consultations, [])
        self.assertEqual(self.posts(QUESTION, thread), [])

    def test_revision_checks_new_version_in_same_thread_before_accepting_decision(self):
        _, channel = self.provision("Project_Coach, Records_Coordinator")
        thread = self.start_meeting(channel, "Project_Coach", f"\n사전자료: {PAGE_URL} | {VERSION}")
        request, = self.posts(ROLE_REQUEST, thread)
        self.respond(channel, thread, request, pre_read_version=VERSION, pre_read_quote=SOURCE_QUOTE)
        self.run_pending()
        first, = self.posts(QUESTION, thread)
        previous = first["metadata"]["event_payload"]["id"]
        v2 = "demo-v2"
        self.dispatch(channel, f"수정 {previous} 다음 적용 범위\n사전자료: {PAGE_URL} | {v2}"
                               "\n선택지: 기존 역할부터 적용 | 다음 역할까지 준비", thread)
        self.run_pending()
        self.assertEqual(self.meeting(thread)["stage"], "material_pending")
        self.assertEqual(len(self.posts(QUESTION, thread)), 1)
        self.dispatch(channel, f"결정 {previous} A", thread)
        self.run_pending()
        self.assertEqual(self.meeting(thread)["decision_log"], [])

        self.restart()
        self.pre_read_body = SOURCE_BODY.replace(VERSION, v2)
        self.dispatch(channel, "자료 재확인", thread)
        self.run_pending()
        _, revised = self.posts(QUESTION, thread)
        question_id = revised["metadata"]["event_payload"]["id"]
        self.assertNotEqual(question_id, previous)
        self.assertIn(f"확인한 사전 자료 · {v2}", revised["text"])
        self.assertIn(f"이전 회신 자료 {VERSION}", revised["text"])
        self.dispatch(channel, f"결정 {question_id} A", thread)
        self.run_pending()
        handoff, = self.posts(RECORD_REQUEST, thread)
        self.assertEqual(handoff["metadata"]["event_payload"]["pre_read"]["version"], v2)

    def test_approval_id_another_thread_dedup_and_reuse(self):
        hub, token = self.propose()
        self.dispatch("CHUB", f"프로젝트 승인 PM-DEMO {token}")
        self.run_pending()
        self.assertEqual(self.slack.created, 0)
        event = self.dispatch("CHUB", f"프로젝트 승인 PM-DEMO {token}", hub)
        self.service.receive(event)
        self.run_pending()
        self.assertEqual(self.slack.created, 1)
        self.restart()
        self.dispatch("CHUB", f"프로젝트 승인 PM-DEMO {token}", hub)
        self.propose("PM-DIFFERENT")
        self.run_pending()
        self.assertEqual(self.slack.created, 1)
        self.assertTrue(any("다른 프로젝트" in post["text"] for post in self.slack.posts))
        self.assertEqual(self.analysis, [])

    def test_lost_creation_and_partial_invite_reconcile(self):
        self.slack.lose_creation = True
        self.slack.fail_invitation = {"UCOACH"}
        hub, channel = self.provision("Project_Coach, Position_Analyst")
        self.assertEqual(self.slack.created, 1)
        self.assertEqual(self.flow.state.project_for(channel)["phase"], "partial")
        self.assertIn("Position_Analyst", self.flow.state.project_for(channel)["body"]["verified"])
        self.slack.fail_invitation.clear()
        self.restart()
        self.dispatch("CHUB", "프로젝트 재시도 PM-DEMO", hub)
        self.run_pending()
        self.assertEqual(self.slack.created, 1)
        self.assertEqual(self.slack.invites.count("UPOS"), 1)
        self.assertEqual(self.slack.invites.count("UCOACH"), 2)
        self.assertEqual(self.flow.state.project_for(channel)["phase"], "ready")

    def test_parallel_dependency_and_one_requestion(self):
        self.refine = True
        _, channel = self.provision("Project_Coach, Position_Analyst, Application_Writer")
        thread = self.start_meeting(channel, "Project_Coach, Position_Analyst, Application_Writer",
                                    "\n질문: Project_Coach | 시간? | 비교표 | 2시간 | 계획"
                                    "\n질문: Position_Analyst | 근거? | 공고 | 1건 | 검토"
                                    "\n질문: Application_Writer | 문안? | 공고 | 1문항 | 초안 | Position_Analyst")
        requests = self.posts(ROLE_REQUEST, thread)
        self.assertEqual({x["metadata"]["event_payload"]["role"] for x in requests},
                         {"Project_Coach", "Position_Analyst"})
        by_role = {p["metadata"]["event_payload"]["role"]: p for p in requests}
        self.respond(channel, thread, by_role["Project_Coach"], request_id="R-unrelated")
        self.respond(channel, thread, by_role["Project_Coach"], role="Position_Analyst")
        self.run_pending()
        self.assertEqual(self.meeting(thread)["results"], {})
        event = self.respond(channel, thread, by_role["Position_Analyst"])
        self.service.receive(event)
        self.run_pending()
        self.assertEqual(len(self.posts(ROLE_REQUEST, thread)), 3)
        self.assertTrue(self.posts(ROLE_REQUEST, thread)[-1]["metadata"]["event_payload"]["depends_on"])
        self.respond(channel, thread, self.posts(ROLE_REQUEST, thread)[-1])
        self.respond(channel, thread, by_role["Project_Coach"])
        self.run_pending()
        self.assertEqual(len(self.posts(ROLE_REQUEST, thread)), 4)
        followup = self.posts(ROLE_REQUEST, thread)[-1]
        self.assertEqual(followup["metadata"]["event_payload"]["round"], 2)
        self.restart()
        self.respond(channel, thread, followup)
        self.run_pending()
        self.assertEqual(len(self.posts(ROLE_REQUEST, thread)), 4)
        self.assertEqual(len(self.posts(QUESTION, thread)), 1)
        self.assertIn("권고 · B", self.posts(QUESTION, thread)[0]["text"])

    def test_decision_ambiguity_threads_restart_and_record_reply(self):
        _, channel = self.provision("Records_Coordinator")
        first = self.start_meeting(channel)
        second = self.start_meeting(channel)
        q = self.meeting(first)["question"]["id"]
        posted = self.posts(QUESTION, first)[0]
        data = posted["metadata"]["event_payload"]
        self.assertEqual(data["schema"], "records.meeting.question/v1")
        self.assertIn(data["question"], posted["text"])
        self.dispatch(channel, "그걸로 해", first)
        self.dispatch(channel, f"결정 {q} B", second)
        self.dispatch(channel, f"결정 {q} B", first, user="USTRANGER")
        self.run_pending()
        self.assertEqual(self.meeting(first)["decision_log"], [])
        self.assertEqual(self.meeting(second)["decision_log"], [])
        self.dispatch(channel, f"보류 {q}", first)
        self.run_pending()
        self.restart()
        self.dispatch(channel, f"재개 {q}", first)
        self.run_pending()
        q2 = self.meeting(first)["question"]["id"]
        self.assertNotEqual(q, q2)
        event = self.dispatch(channel, f"결정 {q2} B", first)
        self.service.receive(event)
        self.run_pending()
        self.assertEqual([d["status"] for d in self.meeting(first)["decision_log"]], ["deferred", "confirmed"])
        record = self.posts(RECORD_REQUEST, first)[0]["metadata"]["event_payload"]
        self.assertEqual(record["decision_version"], 2)
        self.assertIn(event["event"]["ts"].replace(".", ""), record["decision_url"])
        keys = ("project_id", "agenda_id", "request_id", "thread_ts", "decision_version", "question_id")
        reply = {key: record[key] for key in keys}
        self.dispatch(channel, "반영 완료", first, role="Records_Coordinator", meta={
            "event_type": RECORD_REPLY, "event_payload": {**reply, "role": "Records_Coordinator",
                "status": "saved", "notion_url": "https://evil.example/notion.so"}})
        self.run_pending()
        self.assertEqual(self.meeting(first)["record"]["status"], "queued")
        self.dispatch(channel, "반영 완료", first, role="Records_Coordinator", meta={
            "event_type": RECORD_REPLY, "event_payload": {**reply, "role": "Records_Coordinator",
                "status": "saved", "notion_url": "https://www.notion.so/meeting-id"}})
        self.run_pending()
        self.assertEqual(self.meeting(first)["record"]["status"], "saved")
        self.assertTrue(any("https://www.notion.so/meeting-id" in post["text"] for post in self.slack.posts))

    def test_draft_and_unknown_delivery_reconcile_without_duplicate(self):
        _, channel = self.provision("Agent_Builder")
        self.slack.lose_post = True
        thread = self.start_meeting(channel, "Agent_Builder",
                                    "\n질문: Agent_Builder | 구현 방식? | 검증표 | 2시간 | 추천안")
        self.assertEqual(self.meeting(thread)["stage"], "agenda")
        self.restart()
        self.run_pending(future=10)
        self.assertEqual(len([p for p in self.slack.posts if p["thread_ts"] == thread
                              and "목표 · " in p["text"]]), 1)
        self.assertEqual(self.meeting(thread)["requests"]["Agent_Builder"]["state"], "draft")
        self.assertEqual(self.posts(ROLE_REQUEST, thread), [])
        q = self.meeting(thread)["question"]["id"]
        self.dispatch(channel, f"결정 {q} A", thread)
        self.run_pending()
        self.assertEqual(self.meeting(thread)["record"]["status"], "draft")
        self.assertFalse(self.posts(RECORD_REQUEST, thread))

    def test_existing_channel_owner_scope_and_reuse(self):
        self.slack.channels["COLD"] = dict(id="COLD", name="private-demo", is_private=True, creator="UOWNER")
        self.slack.members["COLD"] = {"ULEAD", "UOWNER", "UOUTSIDE"}
        hub, token = self.propose(extra="\n기존채널: COLD")
        self.dispatch("CHUB", f"프로젝트 승인 PM-DEMO {token}", hub)
        self.run_pending()
        self.assertIsNone(self.flow.state.project_for("COLD"))
        self.slack.members["COLD"].remove("UOUTSIDE")
        self.dispatch("CHUB", "프로젝트 재시도 PM-DEMO", hub)
        self.run_pending()
        self.assertEqual(self.flow.state.project_for("COLD")["phase"], "ready")
        self.assertEqual(self.slack.created, 0)

    def test_metadata_event_requires_same_thread_original(self):
        _, channel = self.provision("Project_Coach")
        thread = self.start_meeting(channel, "Project_Coach")
        request = self.posts(ROLE_REQUEST, thread)[0]["metadata"]["event_payload"]
        payload = {key: request[key] for key in ("project_id", "agenda_id", "request_id", "thread_ts", "role")}
        payload.update(conclusion="한 흐름", evidence="비교표", disagreement="없음", impact="2시간")
        meta = {"event_type": ROLE_REPLY, "event_payload": payload}
        false = self.payload(channel, thread=thread)
        false["event"].update(type="message_metadata_posted", team_id="TTEAM", channel_id=channel,
                              message_ts=false["event"]["ts"], bot_id="BCOACH", app_id="ACOACH", metadata=meta)
        false["event"].pop("user")
        self.assertTrue(self.service.receive(false))
        self.run_pending()
        self.assertEqual(self.meeting(thread)["results"], {})
        true = self.payload(channel, thread=thread, role="Project_Coach", meta=meta)
        self.slack.posts.append(true["event"])
        notice = dict(true, event_id="EvMetadata")
        notice["event"] = dict(type="message_metadata_posted", team_id="TTEAM", channel_id=channel,
                               message_ts=true["event"]["ts"], bot_id="BCOACH", app_id="ACOACH", metadata=meta)
        self.assertTrue(self.service.receive(notice))
        self.service.receive(true)
        self.run_pending()
        self.assertEqual(set(self.meeting(thread)["results"]), {"Project_Coach"})
        self.assertEqual(len(self.posts(QUESTION, thread)), 1)

    def test_unapproved_member_blocks_project_post(self):
        _, channel = self.provision()
        self.slack.members[channel].add("UOTHER")
        event = self.dispatch(channel, "회의 비공개 검토\n목표: 검토\n결정: 범위")
        self.run_pending()
        thread = event["event"]["ts"]
        self.assertFalse(any(post["thread_ts"] == thread for post in self.slack.posts))
        self.assertEqual(self.meeting(thread)["stage"], "agenda")
        with self.flow.state.db() as db:
            state = db.execute("SELECT state,error FROM lead_outbox WHERE thread=?", (thread,)).fetchone()
        self.assertEqual(tuple(state), ("rejected", "membership_changed"))

    def test_formal_receipt_is_only_for_meeting_action_and_current_members(self):
        from Agent.Common.slack_receipts import SlackReceipts

        _, channel = self.provision(extra="\n사용자: UEXTRA")
        receipts = self.service.receipts = SlackReceipts(self.path.parent, self.slack, SCOPE)
        receipts.register_guard("lead_meeting", self.flow.receipt_scope)
        self.dispatch(channel, "일반 채널 대화", user="UEXTRA")
        self.assertFalse(receipts.post_next())
        root = self.dispatch(channel, "회의 참가자 검증\n목표: 가상\n결정: 범위", user="UEXTRA")
        self.assertTrue(receipts.post_next())
        self.assertIn("안건을 정리", self.slack.posts[-1]["text"])
        self.assertEqual(self.slack.posts[-1]["thread_ts"], root["event"]["ts"])
        self.dispatch(channel, "회의 권한 검증\n목표: 가상\n결정: 범위", user="UEXTRA")
        self.slack.members[channel].add("UOTHER")
        count = len(self.slack.posts)
        self.assertTrue(receipts.post_next())
        self.assertEqual(len(self.slack.posts), count)

    def test_approved_users_do_not_bypass_role_identity(self):
        _, channel = self.provision(extra="\n사용자: UEXTRA,UCOACH")
        scope = self.flow.state.project_for(channel)["body"]
        self.assertEqual(set(scope["active_users"]), {"UOWNER", "UEXTRA"})
        self.assertNotIn("UCOACH", self.slack.members[channel])
        self.assertIn("확인 대기", scope["waiting"]["UCOACH"])
        root = self.dispatch(channel, "회의 참가자 검증\n목표: 가상\n결정: 범위", user="UEXTRA")
        self.run_pending()
        self.assertEqual(self.meeting(root["event"]["ts"])["stage"], "decision")

    def test_record_delay_keeps_meeting_open_for_versioned_revision(self):
        _, channel = self.provision("Records_Coordinator")
        thread = self.start_meeting(channel)
        q1 = self.meeting(thread)["question"]["id"]
        self.dispatch(channel, f"결정 {q1} A", thread)
        self.run_pending()
        first = self.posts(RECORD_REQUEST, thread)[0]["metadata"]["event_payload"]
        keys = ("project_id", "agenda_id", "request_id", "thread_ts", "decision_version", "question_id")

        def record_reply(record, status, url=None):
            body = {key: record[key] for key in keys}
            self.dispatch(channel, "기록 처리 회신", thread, role="Records_Coordinator", meta={
                "event_type": RECORD_REPLY, "event_payload": {**body, "role": "Records_Coordinator",
                    "status": status, "notion_url": url}})
            self.run_pending()

        record_reply(first, "pending")
        self.dispatch(channel, f"수정 {q1} 검증할 흐름 수\n선택지: 두 흐름 | 한 흐름", thread)
        self.run_pending()
        q2 = self.meeting(thread)["question"]["id"]
        self.dispatch(channel, f"결정 {q2} B", thread)
        self.run_pending()
        self.restart()
        second = self.posts(RECORD_REQUEST, thread)[-1]["metadata"]["event_payload"]
        self.assertEqual(second["decision_version"], 2)
        self.assertEqual(self.meeting(thread)["record_history"][0]["status"], "pending")
        record_reply(first, "saved", "https://www.notion.so/older")
        self.assertEqual(self.meeting(thread)["record"]["status"], "queued")
        record_reply(second, "saved", "https://www.notion.so/meeting")
        self.assertEqual(self.meeting(thread)["record"]["notion_url"], "https://www.notion.so/meeting")


if __name__ == "__main__":
    unittest.main()
