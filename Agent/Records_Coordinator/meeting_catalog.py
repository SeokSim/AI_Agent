"""Operator maintenance for the approved minutes catalogue and unresolved creation."""

import json
from pathlib import Path
import re
import sqlite3
from contextlib import closing
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from Agent.Common.meeting_documents import MeetingDocuments, section_matches
from .contracts import Review, digest
from .notion import DiscussionPage


def target(value):
    if value == "legacy":
        return value
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise Review("승인할 홈 자료 목록의 정확한 데이터 원본 ID를 지정하세요.") from None


def require_catalog(scope, store):
    pin = store.get("catalog_approval", "meetings")
    configured = scope.meeting_data_source_id or "legacy"
    if (pin or {}).get("target", "legacy") != configured:
        raise Review("홈 회의록 대상과 저장된 승인이 다릅니다. 기존 연결을 복원하거나 ApproveMeetingCatalog로 승인하세요.")


def pending_meetings(scope, store, documents_db):
    if any(s.get("creating") or s.get("retry_authorized") for _, s in store.states("meeting_original")):
        return True
    for kind in ("meeting", "lead_meeting"):
        if any(any(s.get(k) for k in ("pending", "creating", "adding_managed", "attempted_update"))
               for _, s in store.states(kind)):
            return True
    with store.connection() as db:
        for row in db.execute("SELECT payload FROM inbox WHERE done=0 AND scope=?", (scope.version,)):
            event = json.loads(row[0])
            if event.get("lead_record") or (not event.get("channel") and
                   (str(event.get("text", "")).startswith("회의록") or store.get("meeting", event.get("thread_ts", "")))):
                return True
    return bool(documents_db.execute("SELECT 1 FROM submissions WHERE team=? AND state IN ('pending','blocked') LIMIT 1",
                                     (scope.slack["team_id"],)).fetchone())


def approve_catalog(scope, store, documents, requested, previous=None):
    requested = target(requested)
    configured = scope.meeting_data_source_id or "legacy"
    if not scope.approved or requested != configured:
        raise Review("승인 요청의 대상과 운영 설정의 회의록 대상이 일치해야 합니다.")
    pin = store.get("catalog_approval", "meetings")
    if pin and pin["target"] == requested:
        return
    if pin:
        if previous is None or target(previous) != pin["target"]:
            raise Review("저장 위치 이관에는 이전에 승인한 데이터 원본 ID도 지정하세요.")
    # The first pin is a move from the legacy parent too. Keep concurrent submissions
    # on the same side of the cutover as the queue check and the persisted approval.
    with MeetingDocuments(documents).db() as db:
        db.execute("BEGIN IMMEDIATE")
        if (pin or requested != "legacy") and pending_meetings(scope, store, db):
            raise Review("기존 대상에서 미완료 회의록을 먼저 대조하고 처리한 뒤 이관하세요.")
        store.put("catalog_approval", "meetings", {"target": requested})


def source_thread(url):
    location = urlsplit(url)
    match = re.fullmatch(r"/archives/([CG][A-Z0-9]+)/p([0-9]{10})([0-9]{6})/?", location.path)
    if (location.scheme != "https" or not re.fullmatch(r"(?:[\w-]+\.)?slack\.com", location.netloc)
            or not match):
        raise Review("회의를 시작한 Slack 원문 링크를 지정하세요.")
    channel, seconds, micros = match.groups()
    thread = seconds + "." + micros
    if parse_qs(location.query).get("thread_ts", [thread]) != [thread]:
        raise Review("후속 댓글 대신 원래 회의 스레드 링크를 지정하세요.")
    return channel, thread, f"https://app.slack.com/archives/{channel}/p{seconds}{micros}"


def historical_original(scope, store, documents, source):
    """Reconcile pre-binding checkpoints from both authorized queues before a new POST."""
    channel, thread, _ = source_thread(source)
    states = [store.get("lead_meeting", f"RC-{channel}-{thread}") or {}]
    if channel == scope.slack["channel_id"]:
        states.append(store.get("meeting", thread) or {})
    if Path(documents).is_file():
        with closing(sqlite3.connect(Path(documents).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT data FROM pages WHERE team=? AND channel=? AND thread=?",
                             (scope.slack["team_id"], channel, thread)).fetchone()
            if row:
                states.append(json.loads(row[0]))
    pages = {state["page"] for state in states if state.get("page")}
    if len(pages) > 1:
        raise Review("같은 Slack 원문에 이미 서로 다른 회의록이 저장돼 원본 확인이 필요합니다.")
    return next(iter(pages), None), any(state.get("creating") for state in states)


def authorize_managed_retry(state, found, intended, confirm_absent):
    if not found or found[0] != state.get("page") or state.get("written") or not isinstance(intended, str):
        raise Review("저장 시도한 관리 문단의 본문과 원본 페이지를 확인해 주세요.")
    if found[2]:
        if found[3] != intended:
            raise Review("기존 관리 문단이 시도한 본문과 다릅니다. 사람이 편집한 내용을 확인해 주세요.")
        state.pop("retry_managed", None)
    elif confirm_absent:
        state["retry_managed"] = digest(intended)
    else:
        raise Review("관리 문단이 조회되지 않았습니다. 미생성을 확인한 뒤 -ConfirmAbsent로 재개하세요.")


def recover_meeting(scope, store, notion, documents, url, *, confirm_absent):
    """Reconcile the page and its pending blocks, then wake only this source's stored work."""
    require_catalog(scope, store)
    channel, thread, source = source_thread(url)
    binding = store.get("meeting_original", source)
    if not scope.approved or not binding:
        raise Review("이 원문에 기록 담당의 기존 생성 의도 또는 저장된 원본이 없습니다.")
    team = scope.slack["team_id"]
    if (binding.get("catalog", scope.meeting_data_source_id) != scope.meeting_data_source_id
            or binding.get("team", team) not in (None, team) or binding.get("parent", notion.parent) != notion.parent):
        raise Review("이 원문을 처음 접수한 승인 대상에서 복구하세요.")
    meeting_key = f"RC-{channel}-{thread}"
    page = notion.locate(meeting_key, None, binding.get("page"))
    if page:
        recovered = {"page": page[0], "catalog": scope.meeting_data_source_id}
    elif binding.get("page") or not (binding.get("creating") or binding.get("retry_authorized")):
        raise Review("저장된 페이지와 실제 원본을 먼저 확인하세요.")
    elif not confirm_absent:
        raise Review("원본이 조회되지 않았습니다. 직접 미생성을 확인한 뒤 -ConfirmAbsent로 한 번 재개하세요.")
    else:
        recovered = {"retry_authorized": True, "catalog": scope.meeting_data_source_id}
    own = store.get("meeting", thread) if channel == scope.slack["channel_id"] else None
    official = store.get("lead_meeting", meeting_key)
    states = (("meeting", thread, own, "rendered"), ("lead_meeting", meeting_key, official, "content"))
    for _, _, state, field in states:
        if state and state.get("adding_managed"):
            authorize_managed_retry(state, page, state.get(field), confirm_absent)

    doc_key = (scope.slack["team_id"], channel, thread)
    doc_state = {}
    if Path(documents).is_file():
        with closing(sqlite3.connect(Path(documents).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            doc = db.execute("SELECT data FROM pages WHERE team=? AND channel=? AND thread=?", doc_key).fetchone()
        doc_state = json.loads(doc[0]) if doc else {}
    if doc_state.get("adding_managed") or doc_state.get("adding_section"):
        if not page or doc_state.get("page") != page[0]:
            raise Review("역할 자료의 저장 시도와 회의록 원본 페이지가 다릅니다.")
        if doc_state.get("adding_managed"):
            paper = DiscussionPage(notion, doc_state["title"], source, doc_state)
            found = paper.locate(source, page_id=page[0])
            authorize_managed_retry(doc_state, found, doc_state.get("content"), confirm_absent)
        if section := doc_state.get("adding_section"):
            entry = doc_state.get("entries", {}).get(section)
            if not entry or section in doc_state.get("sections", {}):
                raise Review("추가 중인 역할 자료의 원래 제출 내용과 문단 위치를 확인해 주세요.")
            matches = section_matches(notion, doc_state, entry)
            if len(matches) > 1:
                raise Review("같은 역할 자료 문단이 여러 개입니다. 원본을 확인해 주세요.")
            if not matches and not confirm_absent:
                raise Review("역할 자료 문단이 조회되지 않았습니다. 미생성 확인 후 -ConfirmAbsent로 재개하세요.")
            if not matches:
                doc_state["retry_section"] = digest([section, entry])
            else:
                doc_state.pop("retry_section", None)
    store.put("meeting_original", source, {**recovered, "team": team, "parent": notion.parent})
    for kind, identifier, state, _ in states:
        if state and state.get("adding_managed"):
            store.put(kind, identifier, state)
    with store.connection() as db:
        # Only original stored inputs are replayed. Never synthesize a user's Slack post.
        if own and own.get("pending") and own.get("event"):
            db.execute("UPDATE inbox SET done=0 WHERE id=? AND scope=?", (own["event"], scope.version))
        db.execute("""DELETE FROM inbox_retry WHERE id IN (SELECT id FROM inbox WHERE scope=? AND done=0 AND
                   ((json_extract(payload,'$.lead_record.channel_id')=? AND json_extract(payload,'$.lead_record.thread_ts')=?)
                   OR id=?))""", (scope.version, channel, thread, (own or {}).get("event", "")))
    if Path(documents).is_file():
        # Durable queue belongs to the role submitters; touch only this team's matching thread.
        with closing(sqlite3.connect(documents)) as db, db:
            db.execute("UPDATE submissions SET due=0 WHERE team=? AND channel=? AND thread=? AND state='pending'", doc_key)
            if doc_state.get("adding_managed") or doc_state.get("adding_section"):
                db.execute("UPDATE pages SET data=? WHERE team=? AND channel=? AND thread=?",
                           (json.dumps(doc_state, ensure_ascii=False), *doc_key))
            if any(doc_state.get(k) for k in ("creating", "adding_managed", "adding_section")):
                db.execute("""UPDATE submissions SET state='pending',attempts=0,due=0,error=''
                           WHERE team=? AND channel=? AND thread=? AND state='blocked' AND error=?""",
                           (*doc_key, "Notion의 회의 페이지 또는 역할 자료 생성 여부를 확인해야 합니다."))
    return "기존 원본과 미완료 문단을 대조했습니다." if page else "미생성을 확인해 같은 원문 한 건의 재시도를 허용했습니다."
