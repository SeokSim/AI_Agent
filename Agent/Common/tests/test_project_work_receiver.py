import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from Agent.Common.meeting_documents import MeetingDocuments
from Agent.Common.meeting_material import MissingMaterial
from Agent.Common.mention_meeting import MentionMeeting
from Agent.Common.tests.test_mention_meeting import MemoryNotion, Slack
from Agent.Project_Lead.meeting_protocol import PROJECT_WORK_ROLES, ROLE_REQUEST, meta
from Agent.Project_Lead.meeting_store import SCHEMA


ANALYST, WRITER, LEAD = 'Position_Analyst', 'Application_Writer', 'Project_Lead'
ROLES = {role: dict(app_id=f'A{i}', bot_id=f'B{i}', bot_user_id=f'U{i}')
         for i, role in enumerate((LEAD, ANALYST, WRITER), start=1)}
CHANNEL, ROOT = 'CPROJECT', '1910000000.000001'
AGENDA = 'M-' + CHANNEL + '-' + ROOT.replace('.', '')


class ProjectWorkReceiverTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = self.root / 'projects.sqlite3'
        self.registry = self.root / 'roles.json'
        self.registry.write_text(json.dumps(dict(team_id='T1', user_id='U99', roles=ROLES, channels={})))
        self.docs = MeetingDocuments(self.root / 'papers.sqlite3')
        self.slack, self.notion = Slack(), MemoryNotion()
        self.slack.conversations_members = lambda **k: {'members': ['U1', 'U2', 'U3', 'U99']}
        self.slack.messages.append(dict(channel=CHANNEL, ts=ROOT, user='U99', text='자료를 검토해 주세요.'))
        self.refs = ['Project/material.txt']
        self.project = dict(owner='U99', active_users=['U99'], roles=[ANALYST, WRITER], verified=ROLES)
        self.meeting = dict(project='PJ1', project_work=1, stage='roles', source_refs=self.refs,
                            requests={}, tasks={}, results={})
        with closing(sqlite3.connect(self.projects)) as db, db:
            db.executescript(SCHEMA)
            db.execute('INSERT INTO lead_projects VALUES(?,?,?,?,?,?)',
                       ('PJ1', 'T1', '자료 검토', CHANNEL, 'ready', json.dumps(self.project)))
        self.sources = [dict(name='원본', kind='local', url='', text='지정 원본의 검증용 문장입니다.', external=True)]
        self.read = self.enterContext(patch('Agent.Common.project_sources.read_project_sources', return_value=self.sources))
        self.generate = self.enterContext(patch('Agent.Common.meeting_receiver.structured', side_effect=self.analyze))

    @staticmethod
    def analyze(role, guide, context, spec, **kwargs):
        return dict(topic='프로젝트 자료 검토', heading='검토 결과', summary='기준을 나눠 반영했습니다.',
                    body='자료의 근거와 역할별 판단입니다.', gaps=[], disagreement='이견 없음', impact='결과를 확인함',
                    evidence=[dict(source=i, quote=s['text'][:10], basis='본문에서 확인한 업무 기준')
                              for i, s in enumerate(context['자료'])])

    def engine(self, role):
        return MentionMeeting(role, self.root / role, self.slack,
                              {**ROLES[role], 'team_id':'T1', 'user_id':'U99', 'channel_id':'CPRIVATE'},
                              registry_path=self.registry, projects_path=self.projects, documents=self.docs)

    def assign(self, role, *, depends=(), state='sent', suffix=''):
        key = 'R-' + ROLES[role]['app_id'] + suffix
        ts = f'{int(self.slack.messages[-1]["ts"].split(".")[0]) + 1}.000002'
        payload = dict(project_work=1, paper_workflow=1, project_id='PJ1', project_name='자료 검토',
                       agenda_id=AGENDA, agenda_title='원문 검토', thread_ts=ROOT, request_id=key, role=role,
                       recipient_app_id=ROLES[role]['app_id'], sender_role=LEAD, question='무엇이 필요한가요?',
                       constraints='원본을 기준으로 작성', expected='판단과 근거', delivery_id=key)
        msg = dict(channel=CHANNEL, type='message', ts=ts, thread_ts=ROOT, app_id='A1', bot_id='B1',
                   user='U1', text='검토 요청', metadata=meta(ROLE_REQUEST, **payload))
        self.slack.messages.append(msg)
        self.meeting['requests'][role] = dict(id=key, state='sent')
        self.meeting['tasks'][role] = dict(depends=list(depends))
        with closing(sqlite3.connect(self.projects)) as db, db:
            db.execute('INSERT OR REPLACE INTO lead_meetings VALUES(?,?,?,?)',
                       (AGENDA, CHANNEL, ROOT, json.dumps(self.meeting)))
            db.execute('INSERT INTO lead_outbox(delivery, channel, thread, text, metadata, state, slack_ts) '
                       'VALUES(?,?,?,?,?,?,?)', (key, CHANNEL, ROOT, '검토 요청', json.dumps(msg['metadata']), state,
                                                  ts if state=='sent' else None))
        return dict(type='event_callback', team_id='T1', api_app_id=ROLES[role]['app_id'], event=msg)

    def drain(self, engine):
        self.slack.identity = ROLES[engine.role]
        for _ in range(12):
            with engine.db() as db:
                db.execute(f'UPDATE {engine.project_receiver.table} SET due=0')
            worked = engine.process_next()
            self.docs.publish('T1', self.notion, lambda row: True)
            if not worked:
                return
        self.fail('참여 역할 작업이 완료되지 않았습니다.')

    def test_missing_socket_event_recovers_real_request_and_writer_reads_saved_analyst_page(self):
        event = self.assign(ANALYST)
        analyst = self.engine(ANALYST)
        self.drain(analyst)
        self.assertTrue(self.engine(ANALYST).accept(event))
        self.drain(analyst)
        self.assertEqual(len(self.slack.posts), 2)
        self.assertIn('[접수]', self.slack.posts[0]['text'])
        result = self.slack.posts[-1]['metadata']['event_payload']
        self.assertEqual(result['work_status'], 'ready')
        self.assertIn(result['paper_url'], self.slack.posts[-1]['text'])
        self.assertNotIn(self.sources[0]['text'], str(self.slack.posts))
        self.read.assert_called_once()
        self.assertEqual(self.read.call_args.args[0], self.refs)
        self.meeting['results'][ANALYST] = dict(paper_url=result['paper_url'], request_ts=event['event']['ts'])
        self.sources.append(dict(name='분석 결과', kind='notion', url=result['paper_url'],
                                 text='검증된 분석 자료의 내용입니다.', external=True))
        writer = self.engine(WRITER)
        self.assertTrue(writer.accept(self.assign(WRITER, depends=[ANALYST])))
        self.drain(writer)
        self.assertEqual(self.read.call_args.args[0], [result['paper_url'], *self.refs])
        self.assertEqual(len(self.slack.posts), 4)
        self.assertEqual(self.slack.posts[-1]['app_id'], ROLES[WRITER]['app_id'])
        self.assertEqual(self.slack.posts[-1]['thread_ts'], ROOT)

    def test_unreadable_source_gives_lead_a_blocked_result_without_fabricating_a_paper(self):
        self.read.return_value = [dict(name='원본', text='', unavailable='읽기 권한 없음')]
        agent = self.engine(ANALYST)
        agent.accept(self.assign(ANALYST))
        self.drain(agent)
        self.assertEqual(len(self.slack.posts), 2)
        data = self.slack.posts[-1]['metadata']['event_payload']
        self.assertEqual(data['work_status'], 'blocked')
        self.assertNotIn('paper_url', data)
        self.assertNotIn('첨부', self.slack.posts[-1]['text'])
        self.generate.assert_not_called()

    def test_delivery_race_waits_for_verified_lead_timestamp_and_rejects_substituted_assignment(self):
        agent = self.engine(ANALYST)
        event = self.assign(ANALYST, state='sending')
        msg = event['event']
        self.assertFalse(agent.accept({**event, 'event': {**msg, 'bot_id':'BOTHER'}}))
        replaced = {**msg['metadata']['event_payload'], 'sources':'an unapproved new source'}
        self.assertFalse(agent.accept({**event, 'event': {**msg, 'metadata':meta(ROLE_REQUEST, **replaced)}}))
        self.assertTrue(agent.accept(event))
        self.assertTrue(agent.process_next())
        self.read.assert_not_called()
        with closing(sqlite3.connect(self.projects)) as db, db:
            db.execute("UPDATE lead_outbox SET state='sent',slack_ts=?", (msg['ts'],))
        self.drain(agent)
        self.assertEqual(len(self.slack.posts), 2)

    def test_approved_kickoff_runs_real_lead_and_role_receivers_to_owner_question(self):
        from Agent.Project_Lead.meeting_protocol import QUESTION, RECORD_REQUEST
        from Agent.Project_Lead.tests.test_project_kickoff_work import KickoffWorkTests
        from Agent.Project_Lead.tests.test_meetings import ROLES as members, SCOPE

        scenario = KickoffWorkTests()
        scenario.setUp()
        self.addCleanup(scenario.doCleanups)
        case = scenario.case
        case.flow.documents = self.docs
        roster = {**members, LEAD: SCOPE}
        self.registry.write_text(json.dumps(dict(team_id=SCOPE['team_id'], user_id=SCOPE['user_id'],
                                                 roles=roster, channels={})))
        active = [LEAD]
        def post(**message):
            identity = roster[active[0]]
            ts = case.slack.timestamp()
            case.slack.posts.append({**message, 'ts':ts, 'type':'message', 'app_id':identity['app_id'],
                                     'bot_id':identity['bot_id'], 'user':identity['bot_user_id']})
            return {'ts':ts}
        case.slack.chat_postMessage = post
        _, root = scenario.kickoff()
        for role in (ANALYST, WRITER):
            active[0] = role
            engine = MentionMeeting(role, self.root / role, case.slack,
                {**SCOPE, **members[role], 'channel_id':'CPRIVATE'}, registry_path=self.registry,
                projects_path=case.path, documents=self.docs)
            call = next(p for p in case.posts(ROLE_REQUEST, root) if p['metadata']['event_payload']['role']==role)
            self.assertTrue(engine.accept(dict(type='event_callback', team_id=SCOPE['team_id'],
                                               api_app_id=members[role]['app_id'], event=call)))
            for _ in range(12):
                with engine.db() as db:
                    db.execute('UPDATE meeting_requests SET due=0')
                ran = engine.process_next()
                self.docs.publish(SCOPE['team_id'], self.notion, lambda r: True)
                if not ran:
                    break
            result = case.slack.posts[-1]
            data = result['metadata']['event_payload']
            self.assertEqual((data.get('work_status'), result['user']), ('ready', members[role]['bot_user_id']))
            self.assertIn(data['paper_url'], result['text'])
            if role == ANALYST:
                self.sources.append(dict(name='선행 역할 원본', kind='notion', url=data['paper_url'],
                                         external=True, text='승인된 프로젝트의 분석 결과입니다.'))
            active[0] = LEAD
            self.assertTrue(case.service.receive(dict(type='event_callback', event_id=f'Ev{case.slack.serial}', team_id=SCOPE['team_id'],
                                                      api_app_id=SCOPE['app_id'], event=result)))
            case.run_pending()
        self.assertEqual(set(case.meeting(root)['results']), {ANALYST, WRITER})
        self.assertEqual(len(case.posts(QUESTION, root)), 1)
        self.assertFalse(case.posts(RECORD_REQUEST, root))
        lead_mentions = MentionMeeting(LEAD, self.root / LEAD, case.slack, SCOPE, registry_path=self.registry,
                                      projects_path=case.path, documents=self.docs)
        discussion = case.payload('CNEW1', '<@ULEAD> 다른 선택지도 비교해줘', root)
        self.assertTrue(lead_mentions.accept(discussion))
        confirmed = case.payload('CNEW1', '<@ULEAD> A로 확정하자', root)
        self.assertFalse(lead_mentions.accept(confirmed))
        self.assertTrue(case.service.receive(confirmed))
        case.run_pending()
        self.assertEqual(len(case.meeting(root)['decision_log']), 1)

    def test_writer_uses_same_draft_assignment_after_a_new_request_in_the_same_agenda(self):
        self.meeting['draft_folder'] = 'https://drive.google.com/drive/folders/demoInput'
        draft = dict(title='검토용 초안', url='https://docs.google.com/document/d/demoDoc/edit')
        with patch('Agent.Common.project_draft.create_review_draft', side_effect=[MissingMaterial('본문 확인 대기'), draft]) as create:
            writer = self.engine(WRITER)
            for suffix in ('', '-again'):
                self.assertTrue(writer.accept(self.assign(WRITER, suffix=suffix)))
                self.drain(writer)
                if suffix:
                    self.assertIn(draft['url'], self.slack.posts[-1]['text'])
                else:
                    self.assertEqual(self.slack.posts[-1]['metadata']['event_payload']['work_status'], 'blocked')
            self.assertEqual([call.kwargs['assignment'] for call in create.call_args_list],
                             [AGENDA + ':Application_Writer'] * 2)
            self.assertEqual(create.call_args.kwargs['refs'], self.refs)

    def test_unregistered_sender_and_revoked_membership_cannot_trigger_private_reads(self):
        role = self.engine(ANALYST)
        event = self.assign(ANALYST)
        self.assertTrue(role.accept(event))
        self.slack.conversations_members = lambda **kw: {'members':['U1','U2','U3','U99','UOUTSIDER']}
        self.drain(role)
        self.read.assert_not_called()
        self.assertFalse(self.slack.posts)

    def test_lost_reply_response_after_lead_advanced_recovers_once_without_rerunning_work(self):
        agent = self.engine(ANALYST)
        self.slack.identity = ROLES[ANALYST]
        agent.accept(self.assign(ANALYST))
        post = self.slack.chat_postMessage
        def lose_result(**message):
            response = post(**message)
            if message['metadata']['event_payload'].get('work_status') == 'ready':
                raise TimeoutError()
            return response
        self.slack.chat_postMessage = lose_result
        for _ in range(12):
            with agent.db() as db:
                db.execute('UPDATE meeting_requests SET due=0')
                if db.execute('SELECT state FROM meeting_requests').fetchone()[0] == 'unknown':
                    break
            agent.process_next()
            self.docs.publish('T1', self.notion, lambda row: True)
        self.meeting['stage'] = 'decision'
        with closing(sqlite3.connect(self.projects)) as db, db:
            db.execute('UPDATE lead_meetings SET body=?', (json.dumps(self.meeting),))
        agent = self.engine(ANALYST)
        self.drain(agent)
        with agent.db() as db:
            self.assertEqual(db.execute('SELECT state FROM meeting_requests').fetchone()[0], 'sent')
        self.assertEqual(len(self.slack.posts), 2)
        self.read.assert_called_once()

    def test_each_approved_substantive_role_handles_only_its_own_assignment(self):
        extra = {name: dict(app_id=f'A{i}', bot_id=f'B{i}', bot_user_id=f'U{i}')
                 for i, name in enumerate(sorted(PROJECT_WORK_ROLES - ROLES.keys()), start=10)}
        with patch.dict(ROLES, extra):
            self.project.update(roles=sorted(PROJECT_WORK_ROLES), verified=ROLES)
            self.registry.write_text(json.dumps(dict(team_id='T1', user_id='U99', roles=ROLES, channels={})))
            with closing(sqlite3.connect(self.projects)) as db, db:
                db.execute('UPDATE lead_projects SET body=?', (json.dumps(self.project),))
            self.slack.conversations_members = lambda **kw: {'members':['U99', *(m['bot_user_id'] for m in ROLES.values())]}
            engines = {role:self.engine(role) for role in PROJECT_WORK_ROLES}
            for role, engine in engines.items():
                event = self.assign(role)
                for other, receiver in engines.items():
                    self.assertEqual(receiver.accept({**event, 'api_app_id':ROLES[other]['app_id']}), role == other)
                self.drain(engine)
                self.assertEqual(self.slack.posts[-1]['metadata']['event_payload']['work_status'], 'ready')
                self.assertEqual(self.slack.posts[-1]['app_id'], ROLES[role]['app_id'])
        self.assertEqual(self.read.call_count, len(PROJECT_WORK_ROLES))
