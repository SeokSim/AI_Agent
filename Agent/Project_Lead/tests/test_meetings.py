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
PAGE_ID = "4253d1ec-6409-8184-bdfe-d03fc0a0b72a"
PAGE_URL = "https://app.notion.com/p/" + PAGE_ID.replace("-", "")
VERSION = "AA-20261128-v1"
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
        self.invites.append(users)
        if users in self.fail_invitation:
            raise TimeoutError
        self.members[channel].add(users)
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

    def analyze(self, text, history, decisions):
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
