"""Slack messages and explicit approval commands for Project_Lead meetings."""

import re
from html import unescape
from urllib.parse import urlsplit
from uuid import UUID


ROLE_NAMES = frozenset({
    "Agent_Builder", "Application_Writer", "Policy_Manager", "Position_Analyst",
    "Project_Coach", "Project_Manager", "Records_Coordinator",
})
ROLE_BRIEFS = {
    "Agent_Builder": ("어떤 구현 방식으로 범위를 충족할 수 있나요?", "구현 선택지·선행 조건·완료 기준"),
    "Application_Writer": ("문안에 반영할 근거와 수정 범위는 무엇인가요?", "문안 범위·표현 근거·검토 항목"),
    "Policy_Manager": ("어떤 공통 기준과 승인 또는 예외가 필요한가요?", "권고 기준·예외·검증 방법"),
    "Position_Analyst": ("요구사항과 대안을 비교했을 때 어떤 선택을 추천하나요?", "요건별 근거·차이·추천이 바뀌는 조건"),
    "Project_Coach": ("주어진 시간에 수행할 가장 작은 과제는 무엇인가요?", "실행 단계·시간·완료 기준"),
    "Project_Manager": ("어떤 프로젝트 사실과 자료를 근거로 사용할 수 있나요?", "확인 사실·원본 위치·미확인 사항"),
}
PROJECT_WORK_ROLES = frozenset(ROLE_BRIEFS)


def owner_role_briefs(text, roles):
    """Only called with the designated owner's in-scope request text."""
    result = {}
    for role in roles:
        matches = re.findall(r"(?im)^\s*(?:[-•*]|\d+[.)])?\s*\*{0,2}" + re.escape(role)
                             + r"\*{0,2}(?:은|는|가|이|도|에게|에겐|[ \t]*(?:[:：—-]))[ \t]*([^\n]+)", text)
        if matches:
            result[role] = " ".join(line.strip() for line in matches)[:900]
    return result


def project_tasks(roles, assignments):
    """Construct only the tasks proposed for this meeting, preserving dependencies."""
    tasks = {}
    for role in roles:
        if role not in ROLE_BRIEFS:
            continue
        question, expected = ROLE_BRIEFS[role]
        assignment = assignments.get(role, {})
        # Legacy approved rosters predate recorded dependencies. A writer can use
        # an analyst's completed review when both took part in the same kickoff.
        depends = assignment.get("depends_on")
        if depends is None:
            depends = ["Position_Analyst"] if role == "Application_Writer" and "Position_Analyst" in roles else []
        tasks[role] = {"question": assignment.get("reason") or question, "expected": expected,
                       "sources": "착수 요청에서 지정한 원본 자료", "depends": depends}
    ready = set()
    while len(ready) < len(tasks):
        following = {role for role, task in tasks.items() if role not in ready and set(task["depends"]) <= ready}
        if not following:
            raise MeetingInput("같은 안건의 검토 역할 사이에서 먼저 완료할 업무를 확인해 주세요.")
        ready.update(following)
    return tasks
KEY = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
TS = r"[0-9]{9,16}\.[0-9]{6}"
USER = r"[UW][A-Z0-9]+"
CHANNEL = r"[CG][A-Z0-9]+"
ROLE_REQUEST = "lead_meeting_role_request_v1"
ROLE_REPLY = "lead_meeting_role_reply_v1"
QUESTION = "records_meeting_question_v1"
RECORD_REQUEST = "lead_meeting_record_request_v1"
RECORD_REPLY = "lead_meeting_record_reply_v1"
BOT_EVENTS = frozenset({ROLE_REPLY, RECORD_REPLY})

# These patterns route a request to *propose* a roster. Only the separate,
# whole-message acceptance below can authorize a change in membership.
MEETING_START = re.compile(
    r"(?:회의|미팅)(?:를|을)?\s*(?:(?:이제|같이|바로)\s*)?"
    r"(?:(?:시작|개최|진행|준비)(?:하자|합시다|해\s*(?:줘(?:요)?|주세요|보자|봅시다)|하죠|해)|"
    r"열자|열어\s*(?:줘(?:요)?|주세요|보자)|잡자|잡아\s*(?:줘(?:요)?|주세요)|하자|합시다|하죠)(?:[.!。\s]*$)"
)
ROSTER_REQUEST = re.compile(r"(?:회의|프로젝트)\s*(?:참여자|참가자|초대|참여)\s*(?:명단|목록|역할)")
PROJECT_START = re.compile(
    r"(?:새(?:로운)?\s*)?프로젝트(?:로|를)?\s*(?:시작|착수)"
    r"(?:하자|합시다|해\s*(?:줘(?:요)?|주세요))(?=\s*(?:[.!。！]|\n|$))"
)
NAMED_ROSTER_ACCEPT = re.compile(
    r"(?:이\s*|그\s*)?(?:초대|참여)\s*명단(?:을)?\s*확정하고\s+"
    r"(?P<title>[^\n]+?)\s+프로젝트(?:를)?\s*(?:시작|진행|착수)(?:하자|합시다|해\s*(?:줘(?:요)?|주세요))"
)
ROSTER_STATUS = re.compile(
    r"(?:(?:지금|현재)\s*)?(?:진행\s*(?:상황|중(?:이야|인가요|이에요)?)|"
    r"초대(?:가|는)?\s*(?:됐(?:어|나요|어요)|되었(?:어|나요|어요)|상태|상황|진행\s*상황))"
    r"(?:\s*알려\s*(?:줘|주세요))?[.?!。？！]*"
)
ROSTER_APPROVAL_HELP = re.compile(
    r"(?:(?:(?:이|그)\s*)?(?:명단(?:을)?\s*)?어떻게\s*승인(?:해(?:요)?|하면\s*(?:돼(?:요)?|되나요))|"
    r"(?:뭐라고|어떻게)\s*(?:답|답변|대답)(?:을\s*)?하면\s*(?:돼(?:요)?|되나요))[?？.!]*"
)


def roster_action(text, *, project_title=None):
    clean = re.sub(r"[.!。！\s]+$", "", text.strip())
    if project_title and (named := NAMED_ROSTER_ACCEPT.fullmatch(clean)):
        named_title = " ".join(unescape(named["title"]).split())
        pending_title = " ".join(unescape(project_title).split())
        return "approve" if named_title == pending_title else "different_project"
    if re.fullmatch(r"(?:지금은\s*|일단\s*|우선\s*)?(?:보류(?:해|하자|해줘|해\s*주세요)?|"
                    r"(?:회의|초대)(?:는|를)?\s*(?:나중에|보류(?:하자|해줘)?|하지\s*마(?:세요)?))", clean):
        return "hold"
    # A meeting-start clause may introduce an explicit acceptance of the same roster.
    # Match the entire remaining reply below, including any condition or amendment.
    clean = re.sub(r"^(?:회의|미팅)(?:를|을)?\s*시작(?:하자|합시다)(?:[,.!，]\s*|\s+)"
                   r"(?:(?:우선|일단)\s*)?(?=그대로|그\s*명단으로|제안한\s*대로)", "", clean)
    assent = r"(?:응|네|예|그래|좋아(?:요)?|알겠(?:어|습니다))"
    if re.fullmatch(assent, clean):
        return "approve"
    lead = rf"(?:{assent}[,.!，]?\s*)?"
    if re.fullmatch(r"맞아(?:요)?[,.!，]?\s*(?:이|그)\s*명단으로\s*(?:시작|진행|초대)"
                    r"(?:하자|합시다|해\s*(?:줘|주세요))", clean):
        return "approve"
    if re.fullmatch(lead + r"(?:이|그)\s*명단으로\s*초대하고\s*첫\s*회의(?:를)?\s*시작(?:하자|합시다|해\s*(?:줘|주세요))", clean):
        return "approve"
    if re.fullmatch(r"제발\s+좀\s+시작하자", clean):
        return "approve"
    if re.fullmatch(lead + r"(?:그렇게|말한\s*대로|제안한\s*대로|그대로|그\s*명단으로|이대로)\s*"
                    r"(?:하자|합시다|해(?:\s*(?:줘(?:요)?|주세요))?|가자|가죠)", clean):
        return "approve"
    if re.fullmatch(lead + r"(?:(?:그|이|이대로|그대로|제안한|말한)\s*)?"
                    r"(?:(?:참여\s*)?(?:명단|멤버|구성|인원|사람들)(?:으로|로|대로|을|를)?\s*)?"
                    r"(?:모두\s*|다\s*|그대로\s*|그렇게\s*)?(?:회의(?:를)?\s*)?"
                    r"(?:초대(?:하고\s*(?:회의(?:를)?\s*)?(?:시작|진행))?|시작|진행|승인|확정)"
                    r"(?:하자|할게(?:요)?|합니다|합시다|해(?:\s*(?:줘(?:요)?|주세요))?|하죠|해도\s*돼(?:요)?)?", clean):
        return "approve"
    return "discuss"


class MeetingInput(ValueError):
    pass


def is_text(value, limit=1500):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def permalink(channel, ts):
    return f"https://app.slack.com/archives/{channel}/p{ts.replace('.', '')}"


def meta(kind, **payload):
    return {"event_type": kind, "event_payload": payload}


def metadata(event):
    item = event.get("metadata")
    if not isinstance(item, dict) or not isinstance(item.get("event_payload"), dict):
        return None, {}
    return item.get("event_type"), item["event_payload"]


def options_for(text):
    parts = [part.strip() for part in text.split("|")]
    if not 2 <= len(parts) <= 5 or len(set(parts)) != len(parts) or not all(is_text(x, 180) for x in parts):
        raise MeetingInput("선택지는 서로 다른 항목 2~5개를 |로 구분해 주세요.")
    return {chr(ord("A") + i): value for i, value in enumerate(parts)}


def kickoff_decision_command(text, question_id, options):
    letter = re.fullmatch(r"([A-Z])(?:안)?(?:으로|로)\s*확정(?:하자|할게(?:요)?|합니다)[.!]?", text)
    if letter and letter[1] in options:
        return f"결정 {question_id} {letter[1]}"
    # Records independently applies this same whole-message grammar to the
    # owner's original Slack reply. Quoted, negated and conditional decisions
    # must not become approvals merely because they contain an acceptance verb.
    subject = (r"(?:(?:저는|제가|나는|내가)\s*)?(?:(?:검토\s*결과|추천안|제안)(?:를|을)?|"
               r"(?:(?:이|그|해당|제안한|검토한)\s*(?:자료|안|방향|내용|결과))(?:를|을|로|으로)?)\s*")
    verb = r"(?:채택|확정|결정)"
    write = (r"(?:(?:지원서|문서|검토본|초안)\s*)?(?:작성|수정)(?:을|를)?\s*"
             r"(?:(?:이어서|계속)\s*)?(?:진행|시작|계속)?\s*해\s*(?:줘(?:요)?|주세요)")
    if re.fullmatch(subject + verb + r"(?:(?:할게(?:요)?|합니다|하겠습니다|하자|합시다)"
                    r"(?:[,.!，。]?\s+" + write + r")?|하고\s+" + write + r")[.!。！]?", text):
        if key := next((k for k, value in options.items() if value == "검토 결과를 채택"), None):
            return f"결정 {question_id} {key}"
    if item := re.fullmatch(r"확정\s*[:：]\s*(.{1,1200})", text, re.DOTALL):
        return f"결정 {question_id} 직접 {item[1]}"
    if re.fullmatch(r"(?:이번\s*안건(?:은|을)?\s*)?보류(?:할게(?:요)?|합니다|하자)[.!]?", text):
        return f"보류 {question_id}"
    return text


def lead_control_text(text, lead):
    return re.sub(rf"^<@{re.escape(lead)}(?:\|[^<>]+)?>\s*", "", text.strip())


def revision_requested(text):
    if re.search(r"(?:하지|하진|하지는)\s*말|하지\s*마|하지\s*않|고치지\s*마|수정하지\s*않", text):
        return False
    return bool(re.search(r"(?:수정|반영|보완|고쳐|다듬|정리|바꿔|개선|추가|넣어|빼|줄여|늘려|나눠)"
                          r"[^.!?。\n]{0,24}(?:줘|주세|부탁|해\s*보자|하자|필요)", text))


def feedback_targets(text, meeting):
    """Limit feedback to already identified, existing deliverables."""
    if not revision_requested(text):
        return []
    originals = meeting.get("paper_results", {})
    named = {role for role in ROLE_NAMES if role.casefold() in text.casefold()}
    if re.search(r"직무\s*분석|포지션\s*분석", text):
        named.add("Position_Analyst")
    if re.search(r"지원서\s*검토|작성\s*담당", text):
        named.add("Application_Writer")
    linked = {role for role, item in originals.items() if item.get("paper_url") and item["paper_url"] in text}
    named.update(linked)
    targets = []
    paper = linked or re.search(r"노션|notion|역할별\s*(?:문서|자료)|검토\s*자료", text, re.I)
    if paper:
        multiple = len(originals) == 1 or re.search(r"모두|전부|전체|각각|각\s*(?:역할|담당)|역할별|두\s*(?:문서|자료)|(?:자료|문서)들", text)
        papers = named or (originals if multiple else ())
        targets.extend((role, "revise_paper") for role in sorted(papers) if notion_url(originals.get(role, {}).get("paper_url")))
    explicit_doc = re.search(r"구글\s*(?:독스|문서)|google\s*docs|docs\.google\.com/document", text, re.I)
    if explicit_doc or not paper and re.search(r"지원서|검토본|초안|자소서", text):
        if meeting.get("draft_folder") and meeting["results"].get("Application_Writer", {}).get("document_url"):
            targets.append(("Application_Writer", "continue_draft"))
    if not targets and len(named) == 1:
        role = next(iter(named))
        if notion_url(originals.get(role, {}).get("paper_url")):
            targets.append((role, "revise_paper"))
    return targets


def kickoff_control(text):
    if text in ("회의 상태", "회의 종합", "자료 재확인"):
        return True
    if re.match(r"(?:결정|보류|수정|재개)\s+Q-[0-9-]+(?:\s|$)", text):
        return True
    choices = {key: "검토 결과를 채택" if key == "A" else "" for key in "ABCDE"}
    return kickoff_decision_command(text, "Q-current", choices) != text or revision_requested(text)


def fields(text, allowed, repeated=()):
    lines = text.splitlines()
    result = {key: [] for key in repeated}
    for line in lines[1:]:
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not sep or key not in allowed or not is_text(value):
            raise MeetingInput(f"한 줄에 항목 하나를 입력해 주세요. 항목은 {', '.join(allowed)}입니다.")
        if key in repeated:
            result[key].append(value)
        elif key in result:
            raise MeetingInput(f"{key} 항목은 한 번만 입력해 주세요.")
        else:
            result[key] = value
    return lines[0].strip(), result


def words(text):
    values = re.split(r"[\s,]+", text.strip()) if text.strip() else []
    return list(dict.fromkeys(values))


def roles_for(value):
    roles = words(value)
    if any(role not in ROLE_NAMES for role in roles):
        raise MeetingInput("역할은 등록된 영문 역할명으로 입력해 주세요.")
    return roles


def project_proposal(text, owner):
    head, data = fields(text, ("목적", "범위", "역할", "사용자", "기존채널"))
    match = re.fullmatch(rf"프로젝트 제안\s+({KEY})\s+([a-z0-9][a-z0-9_-]{{0,79}})", head)
    if not match or not all(data.get(key) for key in ("목적", "범위")):
        raise MeetingInput("프로젝트 제안 <프로젝트 ID> <채널명>과 목적·범위를 입력해 주세요.")
    project, name = match.groups()
    users = list(dict.fromkeys([owner, *words(data.get("사용자", ""))]))
    if len(users) > 10 or any(not re.fullmatch(USER, user) for user in users):
        raise MeetingInput("초대 사용자는 Slack 멤버 ID로 지정해 주세요.")
    channel = data.get("기존채널")
    if channel and not re.fullmatch(CHANNEL, channel):
        raise MeetingInput("기존채널에는 Slack 채널 ID를 입력해 주세요.")
    return {"project": project, "name": name, "goal": data["목적"], "bounds": data["범위"],
            "roles": roles_for(data.get("역할", "")), "users": users, "existing": channel}


def agenda_spec(text, approved, source):
    from Agent.Common.display_numbers import AGENDA_KINDS

    head, data = fields(text, ("목표", "결정", "역할", "제약", "자료", "사전자료", "선택지", "질문", "분류"), ("질문",))
    kind = data.get("분류", "프로젝트 검토")
    if kind not in AGENDA_KINDS:
        raise MeetingInput("안건 분류는 " + ", ".join(AGENDA_KINDS) + " 중에서 선택해 주세요.")
    title = head.removeprefix("회의 ").strip()
    if not is_text(title, 140) or not all(data.get(x) for x in ("목표", "결정")):
        raise MeetingInput("회의 <안건 제목>으로 시작하고 목표와 결정 항목을 입력해 주세요.")
    roles = roles_for(data.get("역할", ""))
    if "Records_Coordinator" in roles or any(role not in approved for role in roles):
        raise MeetingInput("검토 역할에는 이 프로젝트에서 승인한 참여 에이전트만 지정해 주세요.")
    constraints = data.get("제약", "별도 제약 없음")
    pre_read = pre_read_spec(data["사전자료"]) if "사전자료" in data else None
    tasks = {}
    for line in data["질문"]:
        values = [item.strip() for item in line.split("|")]
        if len(values) not in (5, 6) or not all(is_text(value, 500) for value in values[:5]):
            raise MeetingInput("질문: 역할 | 질문 | 자료 위치 | 제약 | 기대 답변 | 선행 역할 순으로 입력해 주세요.")
        role, question, sources, limits, expected = values[:5]
        dependencies = roles_for(values[5]) if len(values) == 6 else []
        if role not in roles or role in tasks or any(x not in roles or x == role for x in dependencies):
            raise MeetingInput("질문에는 선택한 역할과 중복·순환 없는 선행 역할만 지정해 주세요.")
        tasks[role] = {"question": question, "sources": sources, "constraints": limits,
                       "expected": expected, "depends": dependencies}
    for role in roles:
        if role not in tasks:
            question, expected = ROLE_BRIEFS[role]
            default_source = pre_read["url"] if pre_read else source
            tasks[role] = {"question": question, "sources": data.get("자료", default_source)[:500],
                           "constraints": constraints[:500], "expected": expected, "depends": []}
    seen = set()
    while len(seen) < len(tasks):
        ready = {r for r, v in tasks.items() if r not in seen and set(v["depends"]) <= seen}
        if not ready:
            raise MeetingInput("서로 기다리는 역할의 선행 조건을 수정해 주세요.")
        seen.update(ready)
    return {"title": title, "kind": AGENDA_KINDS[kind], "goal": data["목표"], "decision": data["결정"], "constraints": constraints,
            "pre_read": pre_read,
            "tasks": tasks, "options": options_for(data.get("선택지", "제안한 범위로 진행 | 범위를 줄여 진행 | 보류"))}


def role_result(data):
    keys = ("conclusion", "evidence", "disagreement", "impact")
    if not all(is_text(data.get(key), 1500) for key in keys):
        return None
    return {key: data[key] for key in keys}


def notion_url(value):
    if not is_text(value, 1500):
        return False
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        return (url.scheme == "https" and not url.username and not url.password
                and url.port in (None, 443)
                and (host in {"notion.so", "www.notion.so", "app.notion.com", "notion.site"}
                     or host.endswith(".notion.site"))
                and len(url.path.strip("/")) > 0)
    except ValueError:
        return False


def pre_read_spec(value):
    link, separator, version = value.rpartition(" | ")
    link = link.strip().removeprefix("<").removesuffix(">").split("|", 1)[0]
    version = version.strip()
    message = "사전자료: <Notion 페이지 링크> | <자료 버전> 형식으로 입력해 주세요."
    if not separator or not notion_url(link) or not re.fullmatch(KEY, version):
        raise MeetingInput(message)
    last = urlsplit(link).path.rstrip("/").rsplit("/", 1)[-1]
    found = re.search(r"(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$", last, re.I)
    if not found:
        raise MeetingInput(message)
    page_id = str(UUID(found[0]))
    return {"page_id": page_id, "url": f"https://app.notion.com/p/{page_id.replace('-', '')}", "version": version}
