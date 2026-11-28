from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from Agent.Project_Coach.meeting_receiver import MeetingReceiver
from Agent.Project_Coach.storage import Store
from Agent.Project_Lead.meeting_protocol import ROLE_REPLY, ROLE_REQUEST, meta, pre_read_spec


CHANNEL = "CPROJECT"
THREAD = "1900000000.000001"
TS = "1900000000.000002"
VERSION = "AA-v1"
QUOTE = "가용 시간 안에 실행과 검토를 끝냅니다."
SOURCE = pre_read_spec("https://app.notion.com/p/00000000000040008000000000000abc | " + VERSION)
SCOPE = dict(team_id="TTEAM", app_id="ACOACH", bot_user_id="UCOACH", user_id="UOWNER", channel_id="CCOACH")
CONFIG = dict(app_id="ALEAD", bot_id="BLEAD", bot_user_id="ULEAD", projects={"AA": CHANNEL})


class MeetingReceiverTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.posts, self.reads = [], []
        self.body = f"자료 버전 · {VERSION}\n\n{QUOTE}"
        self.request = dict(project_id="AA", agenda_id="M-CPROJECT-1900000000000001", request_id="R-test",
                            thread_ts=THREAD, role="Project_Coach", sender_role="Project_Lead",
                            recipient_app_id="ACOACH", question="최소 수행은?", constraints="2시간",
                            expected="실행안과 검증", pre_read=SOURCE)
        self.original = dict(type="message", app_id="ALEAD", bot_id="BLEAD", user="ULEAD", channel=CHANNEL,
                             ts=TS, thread_ts=THREAD, metadata=meta(ROLE_REQUEST, **self.request))
        self.members = ["ULEAD", "UCOACH", "UOWNER"]
        self.store = Store(Path(root.name) / "state.sqlite3")
        self.client = SimpleNamespace(
            conversations_info=lambda **kw: {"channel": {"id": kw["channel"], "is_private": True}},
            conversations_members=lambda **kw: {"members": self.members},
            conversations_replies=lambda **kw: {"messages": [self.original]},
            chat_postMessage=self.post,
        )
        self.coach = SimpleNamespace(fetch_pre_read=self.fetch, review_meeting=lambda *args: {
            "conclusion": "가상 입력을 한 번 검증합니다.", "evidence": "사전 자료", "disagreement": "없음",
            "impact": "두 시간 내 마칩니다.", "quote": QUOTE,
        })
        self.receiver = self.restart()

    def restart(self):
        return MeetingReceiver(self.store, self.client, SCOPE, self.coach, CONFIG)

    def fetch(self, page):
        self.reads.append(page)
        return self.body

    def post(self, **kwargs):
        self.posts.append(kwargs)
        return {"ts": "1900000000.000003"}

    def event(self, data):
        return dict(type="event_callback", team_id="TTEAM", api_app_id="ACOACH", event=deepcopy(data))

    def drain(self):
        for _ in range(4):
            if not self.receiver.process_next():
                return
        self.fail("Meeting queue did not drain")

    def test_same_thread_verified_read_and_duplicate_events(self):
        raw = self.event(dict(type="message_metadata_posted", team_id="TTEAM", app_id="ALEAD", user_id="ULEAD",
                              channel_id=CHANNEL, message_ts=TS, metadata=self.original["metadata"]))
        self.assertTrue(self.receiver.receive(raw))
        self.assertTrue(self.receiver.receive(self.event(self.original)))
        self.assertTrue(self.receiver.process_next())
        self.receiver = self.restart()
        self.drain()
        self.assertTrue(self.receiver.receive(raw))
        self.drain()
        self.assertEqual(self.reads, [SOURCE["page_id"]])
        post, = self.posts
        self.assertEqual((post["channel"], post["thread_ts"]), (CHANNEL, THREAD))
        self.assertEqual(post["metadata"]["event_type"], ROLE_REPLY)
        self.assertEqual(post["metadata"]["event_payload"]["pre_read_quote"], QUOTE)
        self.assertEqual(post["metadata"]["event_payload"]["pre_read_version"], VERSION)

    def test_rejects_other_bots_threads_channels_and_absent_member(self):
        for patch in ({"app_id": "AOTHER"}, {"bot_id": "BOTHER"}, {"thread_ts": TS}, {"channel": "COTHER"}):
            self.assertFalse(self.receiver.receive(self.event({**self.original, **patch})))
        self.assertFalse(self.receiver.receive(self.event({**self.original, "metadata": {}})))
        self.assertTrue(self.receiver.receive(self.event(self.original)))
        self.members.remove("UOWNER")
        self.drain()
        self.assertEqual(self.posts + self.reads, [])

    def test_changed_message_never_fetches_notion(self):
        self.assertTrue(self.receiver.receive(self.event(self.original)))
        self.original["metadata"]["event_payload"]["question"] = "수정한 질문"
        self.drain()
        self.assertEqual(self.posts + self.reads, [])

    def test_registered_review_roles_check_the_target_role_and_reply_with_own_identity(self):
        for role, app in (("Agent_Builder", "ABUILDER"), ("Policy_Manager", "APOLICY")):
            with self.subTest(role=role):
                self.receiver = MeetingReceiver(self.store, self.client, {**SCOPE, "app_id": app},
                                                self.coach, CONFIG, role=role)
                self.request.update(role=role, recipient_app_id=app, request_id=f"R-{role}")
                self.original["metadata"] = meta(ROLE_REQUEST, **self.request)
                event = {**self.event(self.original), "api_app_id": app}
                wrong_role = {**self.request, "role": "Project_Coach"}
                wrong = {**event, "event": {**event["event"], "metadata": meta(ROLE_REQUEST, **wrong_role)}}
                self.assertFalse(self.receiver.receive(wrong))
                self.assertTrue(self.receiver.receive(event))
                self.assertTrue(self.receiver.receive(event))
                self.drain()
                message = self.posts[-1]
                self.assertEqual(message["thread_ts"], THREAD)
                self.assertEqual(message["metadata"]["event_payload"]["role"], role)
                self.assertEqual(message["metadata"]["event_payload"]["pre_read_quote"], QUOTE)
        self.assertEqual(len(self.posts), 2)

    def test_mismatched_notion_version_is_not_a_role_reply(self):
        self.body = self.body.replace(VERSION, "AA-v2")
        self.assertTrue(self.receiver.receive(self.event(self.original)))
        self.drain()
        post, = self.posts
        self.assertIn("확인 대기", post["text"])
        self.assertNotIn("metadata", post)

    def test_uncertain_post_does_not_duplicate_after_restart(self):
        def accepted_without_response(**kwargs):
            self.post(**kwargs)
            raise TimeoutError

        self.client.chat_postMessage = accepted_without_response
        self.assertTrue(self.receiver.receive(self.event(self.original)))
        self.drain()
        self.receiver = self.restart()
        self.assertTrue(self.receiver.receive(self.event(self.original)))
        self.drain()
        self.assertEqual(len(self.posts), 1)
