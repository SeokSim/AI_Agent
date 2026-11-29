"""Provision only the private Slack channel and members approved in the hub."""

import json
import re
import time

from slack_sdk.errors import SlackApiError

from Agent.Project_Coach.storage import encode

from .meeting_protocol import CHANNEL, KEY, ROLE_NAMES, USER
from .meeting_store import MeetingStore


GROUPS_WRITE = "groups:write"
MEMBERSHIP_ERRORS = {"missing_scope", "not_allowed_token_type", "restricted_action", "channel_not_found"}


def slack_error(error):
    if isinstance(error, SlackApiError):
        code = error.response.get("error", "")
        if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,80}", code):
            return code
    return "response_unknown"


def trusted_roles(config, scope):
    if not isinstance(config, dict):
        raise ValueError("settings.toml의 meeting_roles 표를 확인해 주세요.")
    result = {}
    used = {scope["bot_id"], scope["bot_user_id"], scope["app_id"], scope["user_id"]}
    for role, item in config.items():
        if role not in ROLE_NAMES or not isinstance(item, dict):
            raise ValueError("meeting_roles의 영문 역할명을 확인해 주세요.")
        keys = ("app_id", "bot_id", "bot_user_id")
        identity = {key: item.get(key) for key in keys}
        if any(not isinstance(identity[key], str) or not re.fullmatch(pattern, identity[key])
               for key, pattern in zip(keys, (r"A[A-Z0-9]+", r"B[A-Z0-9]+", USER))):
            raise ValueError(f"meeting_roles의 {role} 앱·봇 ID를 확인해 주세요.")
        if not used.isdisjoint(identity.values()) or not isinstance(item.get("enabled", False), bool):
            raise ValueError(f"meeting_roles의 {role} 중복 ID 또는 enabled 값을 확인해 주세요.")
        projects = item.get("projects")
        if projects is not None and (not isinstance(projects, list) or
                                     any(not isinstance(p, str) or not re.fullmatch(KEY, p) for p in projects)):
            raise ValueError(f"meeting_roles의 {role}에서 허용할 프로젝트 ID 목록을 확인해 주세요.")
        result[role] = {**identity, "enabled": item.get("enabled", False), "projects": projects}
        used.update(identity.values())
    return result


class ProjectChannels:
    def __init__(self, store, client, scope, roles):
        self.store, self.client, self.scope, self.roles = store, client, scope, roles

    @staticmethod
    def safe_channel(info, name):
        return (info.get("name") == name and info.get("is_private") is True
                and not any(info.get(flag) for flag in
                            ("is_archived", "is_shared", "is_ext_shared", "is_org_shared", "is_im", "is_mpim")))

    def pages(self, method, field, **kwargs):
        seen = set()
        cursor = None
        while True:
            answer = method(cursor=cursor, limit=100, **kwargs)
            yield from answer.get(field, [])
            cursor = (answer.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                if answer.get("has_more"):
                    raise ValueError("Slack 목록의 다음 페이지를 확인할 수 없습니다.")
                return
            if cursor in seen:
                raise ValueError("Slack 목록의 커서가 반복됐습니다.")
            seen.add(cursor)

    def discover(self, name):
        return next((c for c in self.pages(self.client.conversations_list, "channels",
                                         types="private_channel",
                                         exclude_archived=False) if c.get("name") == name), None)

    def members(self, channel):
        return set(self.pages(self.client.conversations_members, "members", channel=channel))

    @staticmethod
    def open_conversation(db, project, channel, body, approval):
        text = (f"{body['title']} 회의\n목표 · {body['goal']}\n이번 범위 · {body['bounds']}\n"
                f"{body['opening']}\n다음 단계 : 승인된 업무를 이 스레드에서 담당자에게 전달하겠습니다.")
        MeetingStore.queue(db, f"kickoff-{approval}", channel, "", text, "lead_project_conversation_v1",
                           {"project_id": project, "approval_ts": approval[2:-6] + "." + approval[-6:],
                            "start_work": 1})

    def save(self, project, phase, body, channel=None, notice=None):
        with self.store.db() as db:
            if channel and db.execute("SELECT 1 FROM lead_projects WHERE channel=? AND project<>?",
                                      (channel, project)).fetchone():
                phase, channel, notice = "review", None, "이 채널 ID는 이미 다른 프로젝트에 연결돼 있습니다."
            db.execute("""UPDATE lead_projects SET phase=?,body=?,channel=COALESCE(?,channel)
                WHERE project=?""", (phase, encode(body), channel, project))
            if phase == "ready" and channel and body.get("conversational"):
                self.open_conversation(db, project, channel, body, body["approval"])
            if notice:
                body["attempt"] = body.get("attempt", 1)
                self.store.queue(db, f"project-{body['approval']}-{body['attempt']}-{phase}",
                                 self.scope["channel_id"], body["hub_thread"],
                                 f"{body.get('title') or project}\n{notice}")

    def process(self):
        with self.store.db() as db:
            row = db.execute("""SELECT * FROM lead_projects WHERE phase IN ('approved','lookup')
                ORDER BY rowid LIMIT 1""").fetchone()
        if row is None:
            return False
        item = self.store.unpack(row)
        try:
            self.provision(item)
        except Exception as error:
            body = item["body"]
            code = slack_error(error)
            with self.store.db() as db:
                persisted = db.execute("SELECT phase,channel FROM lead_projects WHERE project=?",
                                       (item["project"],)).fetchone()
            if persisted["phase"] == "creating" and code not in MEMBERSHIP_ERRORS | {"name_taken", "invalid_name"}:
                self.save(item["project"], "lookup", body)
            else:
                if persisted["phase"] == "creating":
                    body.pop("creating_since", None)
                advice = (f"Slack 권한 또는 멤버십을 확인해 주세요 ({code})."
                          if code in MEMBERSHIP_ERRORS else
                          f"채널 목록·멤버십 확인이 필요합니다 ({code}).")
                self.save(item["project"], "review", body, notice=advice +
                          f" 해결 후 프로젝트 재시도 {item['project']} 를 보내 주세요.")
        return True

    def provision(self, item):
        project, name, body = item["project"], item["name"], item["body"]
        channel = item["channel"] or body.get("existing")
        if channel:
            info = self.client.conversations_info(channel=channel)["channel"]
            if (info.get("id") != channel or not self.safe_channel(info, name)
                    or (not item["channel"] and info.get("creator") not in {self.scope["bot_user_id"], body["owner"]})):
                self.save(project, "review", body, notice="승인한 이름·비공개 상태·소유자를 확인할 수 없습니다.")
                return
        else:
            found = self.discover(name)
            if item["phase"] == "lookup":
                eligible = (found and self.safe_channel(found, name)
                            and found.get("creator") == self.scope["bot_user_id"]
                            and isinstance(found.get("created"), int)
                            and found["created"] >= body.get("creating_since", float("inf")))
                if not eligible:
                    hint = (f"채널 소유와 ID를 확인했다면 프로젝트 채널 확인 {project} <채널 ID>를 보내 주세요. "
                            f"채널이 생성되지 않았음을 운영자가 확인하면 프로젝트 미생성 확인 {project}로 이어갑니다.")
                    self.save(project, "review", body, notice="이전 채널 생성 결과를 확인할 수 없습니다. " + hint)
                    return
                channel = found["id"]
            elif found:
                self.save(project, "review", body, notice=
                          f"같은 이름의 채널이 있습니다. 소유를 확인한 뒤 프로젝트 채널 확인 {project} <채널 ID>를 보내 주세요.")
                return
            else:
                body["creating_since"] = int(time.time())
                self.save(project, "creating", body)
                new_channel = self.client.conversations_create(name=name, is_private=True)["channel"]
                if not re.fullmatch(CHANNEL, str(new_channel.get("id", ""))):
                    raise RuntimeError("Slack did not return a channel id")
                channel = new_channel["id"]
                self.save(project, "inviting", body, channel)
                item["channel"] = channel
        if not re.fullmatch(CHANNEL, str(channel or "")) or channel == self.scope["channel_id"]:
            raise ValueError("invalid project channel")
        info = self.client.conversations_info(channel=channel)["channel"]
        if not self.safe_channel(info, name) or info.get("id") != channel:
            raise ValueError("invalid project channel")
        expected = {self.scope["bot_user_id"], body["owner"]}
        verified, waiting = {}, {}
        for user in body["users"]:
            if user == body["owner"]:
                continue
            try:
                member = self.client.users_info(user=user)["user"]
                if (member.get("id") == user and member.get("team_id") == item["team"]
                        and not any(member.get(flag) for flag in ("deleted", "is_bot", "is_app_user", "is_stranger"))):
                    expected.add(user)
                    continue
            except Exception:
                pass
            waiting[user] = "워크스페이스 사용자 확인 대기"
        for role in body["roles"]:
            registered = self.roles.get(role)
            if registered:
                try:
                    bot = self.client.bots_info(bot=registered["bot_id"])["bot"]
                    same_id = ((bot.get("app_id"), bot.get("user_id")) ==
                               (registered["app_id"], registered["bot_user_id"]) and not bot.get("deleted"))
                    name_ok = bot.get("name") == role
                    if same_id and not name_ok:
                        user = self.client.users_info(user=registered["bot_user_id"])["user"]
                        profile = user.get("profile") or {}
                        name_ok = role in (user.get("real_name"), profile.get("display_name"), profile.get("real_name"))
                    if same_id and name_ok:
                        verified[role] = registered
                        expected.add(registered["bot_user_id"])
                        continue
                except Exception:
                    pass
            waiting[role] = "기존 Slack 앱과 봇 ID 확인 대기"
        members = self.members(channel)
        if self.scope["bot_user_id"] not in members or members - expected:
            self.save(project, "review", body, notice="전용 봇 또는 승인 범위 밖 멤버를 확인해 주세요.")
            return
        # Save the channel before any invite. Each invite is reconciled individually.
        self.save(project, "inviting", body, channel)
        with self.store.db() as db:
            linked = db.execute("SELECT channel FROM lead_projects WHERE project=?", (project,)).fetchone()
        if linked["channel"] != channel:
            return
        invite_errors = {}
        remaining = sorted(expected - members)
        if len(remaining) > 1:
            try:
                self.client.conversations_invite(channel=channel, users=",".join(remaining))
                remaining = []
            except Exception:
                # An error may arrive after Slack admitted part of the roster.
                remaining = sorted(set(remaining) - self.members(channel))
        for user in remaining:
            try:
                self.client.conversations_invite(channel=channel, users=user)
            except Exception as error:
                invite_errors[user] = slack_error(error)
        members = self.members(channel)
        if members - expected or self.scope["bot_user_id"] not in members:
            self.save(project, "review", body, notice="멤버십이 달라졌습니다. 채널 연결을 다시 확인해 주세요.")
            return
        body["verified"] = {role: identity for role, identity in verified.items()
                            if identity["bot_user_id"] in members}
        body["active_users"] = [user for user in body["users"] if user in members & expected and user not in waiting]
        for role, identity in verified.items():
            if role not in body["verified"]:
                waiting[role] = f"초대 대기 ({invite_errors.get(identity['bot_user_id'], 'membership_pending')})"
        for user in body["users"]:
            if user not in members:
                waiting.setdefault(user, f"초대 대기 ({invite_errors.get(user, 'membership_pending')})")
        body["waiting"] = waiting
        lines = [f"비공개 프로젝트 채널 {permalink_channel(channel)}에 연결했습니다.",
                 f"확인된 사용자 {len(body['active_users'])}명. 확인된 봇 {', '.join(body['verified']) or 'Project_Lead'}."]
        lines.extend(f"• {name} · {reason}" for name, reason in waiting.items())
        if waiting:
            lines.append("해결 후 이 스레드에 ‘남은 초대 다시 해줘’라고 말씀해 주세요." if body.get("conversational") else
                         f"필요한 조치 후 프로젝트 재시도 {project} 로 이어갑니다.")
        phase = ("review" if body["owner"] not in members else ("partial" if waiting else "ready"))
        if phase == "review":
            lines[0] = f"비공개 채널 {permalink_channel(channel)}을 찾았습니다. 프로젝트 승인자의 멤버십을 확인해 주세요."
        elif phase == "ready":
            if body.get("conversational"):
                lines.append("다음 단계 : 초대를 마쳤습니다. 프로젝트 채널의 첫 회의 스레드에서 논의를 이어가세요.")
            else:
                lines.append("다음 단계 : 프로젝트 채널에서 ‘회의 <안건 제목>’으로 새 메시지를 열고 목표와 필요한 결정을 적어 주세요.")
        self.save(project, phase, body, channel, "\n".join(lines))


def permalink_channel(channel):
    return f"https://app.slack.com/archives/{channel}"
