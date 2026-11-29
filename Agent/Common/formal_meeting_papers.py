"""Bind formal review requests to published papers and authenticated Slack replies."""

import re

from Agent.Common.meeting_material import MissingMaterial, read_notion_material, write_paper
from Agent.Project_Lead.meeting_protocol import MeetingInput, ROLE_REPLY, ROLE_REQUEST, metadata, pre_read_spec
from Agent.Records_Coordinator.codex_model import STRING, schema
from Agent.Records_Coordinator.meetings import permalink


def valid_request(data):
    return (type(data.get("paper_workflow")) is int and data["paper_workflow"] == 1
            and data.get("paper_phase", "papers") in ("papers", "peers")
            and all(isinstance(data.get(k), str) and 0 < len(data[k].strip()) <= 150
                    for k in ("project_name", "agenda_title")))


def opinion_document(data, fields):
    material = data.get("pre_read")
    if material:
        source = f"<{material['url']}|사전자료 {material['version']}> — " + fields["pre_read_quote"]
    else:
        source = "승인된 회의 요청의 질문과 제약"
    return {"kind": "material", "project": data["project_name"], "topic": data["agenda_title"],
            "heading": data["question"][:100], "summary": fields["conclusion"], "missing": "",
            "body": (f"{fields['conclusion']}\n\n이견\n{fields['disagreement']}\n\n일정·범위 영향\n{fields['impact']}"
                     f"\n\n근거\n{source}\n{fields['evidence']}")}


def finding_preview(text, label):
    """Keep whole sentences in Slack; the full finding is available in the role paper."""
    compact = " ".join(text.split())
    if len(compact) <= 200:
        return compact
    first = re.split(r"(?<=[.!?。！？])\s+", compact, maxsplit=1)[0]
    return first if len(first) <= 200 else f"{label}의 상세 내용은 역할 문서에 있습니다."


def unversioned_paper(role, data, channel, work, executable, generate, *, project_sources=None, owner_brief=""):
    root = permalink(channel, data["thread_ts"])
    task = "\n".join(str(data.get(k, "")) for k in
                     ("agenda_title", "question", "sources", "constraints", "expected"))
    if project_sources is not None and owner_brief:
        task += "\n사용자가 이 역할에 지정한 작업\n" + owner_brief
    sources = [{"name": "Project_Lead", "url": root, "text": task}]
    urls = dict.fromkeys(re.findall(r"https?://[^\s<>|)]+", task)) if project_sources is None else {}
    if len(urls) > 5:
        raise MissingMaterial("이번 판단에 사용할 원문을 다섯 개 이하로 지정해 주세요.")
    for url in urls:
        if url == root:
            continue
        try:
            spec = pre_read_spec(url + " | ref")
        except MeetingInput:
            raise MissingMaterial("지정된 외부 원문을 확인하려면 읽을 수 있는 자료나 발췌가 필요합니다.") from None
        sources.append(read_notion_material(spec["page_id"], url, work, executable))
    if project_sources is not None:
        sources = project_sources
    findings = {}
    def review(author, guide, context, spec):
        guide += (" 이견은 disagreement, 일정·범위 영향은 impact에 핵심 판단부터 쓴다. "
                  "해당 사항을 판단할 근거가 없으면 그 항목은 빈 문자열로 둔다. "
                  "특정 자료를 검토하라는 요청에 자료명이 적힌 것만으로 읽었다고 하지 않는다. "
                  "확인에 필요한 파일·문서 본문이 제공되지 않으면 gaps의 source_material에 표시한다.")
        if project_sources is not None:
            guide += (" 이 답변은 프로젝트의 실제 역할 산출물이다. 판단과 제안은 읽은 자료에서 확인한 내용에 한정한다. "
                      "요약·이견·영향은 비공개 원문과 개인정보를 옮기지 않고 업무상 의미만 설명한다. "
                      "최종 문서나 외부 제출에 대한 사용자 확정을 대신하지 않는다.")
        fields = {**spec["properties"], "disagreement": STRING, "impact": STRING}
        result = generate(author, guide, context, schema(fields))
        for key, empty in (("disagreement", "별도 이견이 제시되지 않았습니다."),
                           ("impact", "일정·범위에 미치는 영향은 제시되지 않았습니다.")):
            value = result.get(key)
            if value is not None and not isinstance(value, str):
                raise RuntimeError("검토 결과의 이견·영향 항목은 텍스트여야 합니다.")
            findings[key] = (value or "").strip() or empty
        return result

    doc = write_paper(role, "material", sources, task, review)
    if doc["missing"] and project_sources is None:
        raise MissingMaterial(doc["missing"])
    doc.update(project=data["project_name"], topic=data["agenda_title"])
    body, _, evidence = doc["body"].rpartition("\n\n근거\n")
    doc["body"] = (f"{body}\n\n이견\n{findings['disagreement']}\n\n일정·범위 영향\n{findings['impact']}"
                   f"\n\n근거\n{evidence}")
    fields = {"conclusion": doc["summary"][:250], "evidence": evidence[:200],
              "disagreement": finding_preview(findings["disagreement"], "이견"),
              "impact": finding_preview(findings["impact"], "일정·범위 영향")}
    if project_sources is not None:
        fields["evidence"] = f"지정된 원문 {len(sources)}건의 본문과 근거를 대조했습니다. 상세 근거는 역할 문서에 있습니다."
    return doc, fields


def verify_shared_papers(role, data, saved, messages, roster, lead_identity, before):
    wanted = data.get("peer_papers")
    if (not isinstance(wanted, dict) or not 2 <= len(wanted) <= 7 or role not in wanted
            or not wanted.keys() <= roster.keys()):
        raise MissingMaterial("상호 검토 참여 명단과 승인된 문서가 일치하지 않습니다.")
    hub = {m["ts"]: m for m in messages if m.get("thread_ts") == data["thread_ts"]
           and isinstance(m.get("ts"), str) and m["ts"] < before and not m.get("edited") and not m.get("hidden")}
    papers, own = {}, None
    for author, ref in wanted.items():
        if not isinstance(ref, dict) or not isinstance(ref.get("ts"), str) or not isinstance(ref.get("url"), str):
            raise MissingMaterial("역할별 문서·요청 위치를 확인해 주세요.")
        paper = next((s for s in saved if s["role"] == author and s["ts"] == ref["ts"] and s["url"] == ref["url"]
                      and s["project"] == data["project_name"] and s["topic"] == data["agenda_title"]), None)
        original = hub.get(ref["ts"], {})
        kind, request = metadata(original)
        if (not paper or kind != ROLE_REQUEST or not lead_identity(original) or not valid_request(request)
                or request.get("paper_phase", "papers") != "papers" or request.get("role") != author
                or request.get("sender_role") != "Project_Lead" or request.get("recipient_app_id") != roster[author]["app_id"]
                or any(request.get(k) != data.get(k) for k in
                       ("project_id", "agenda_id", "thread_ts", "project_name", "agenda_title"))):
            raise MissingMaterial(f"{author}의 원래 검토 요청과 저장된 개인 문서를 확인해야 합니다.")
        identity = roster[author]
        matched = []
        for message in hub.values():
            event, reply = metadata(message)
            app = message.get("app_id") or (message.get("bot_profile") or {}).get("app_id")
            if (message["ts"] > ref["ts"] and event == ROLE_REPLY and app == identity["app_id"]
                    and message.get("bot_id") == identity["bot_id"]
                    and message.get("user") in (None, identity["bot_user_id"])
                    and reply.get("role") == author and type(reply.get("paper_workflow")) is int
                    and reply.get("paper_workflow") == 1
                    and reply.get("paper_phase", "papers") == "papers" and reply.get("paper_url") == paper["url"]
                    and all(reply.get(k) == request[k] for k in ("project_id", "agenda_id", "request_id", "thread_ts"))):
                matched.append(reply)
        if len(matched) != 1:
            raise MissingMaterial(f"{author}가 공유한 검토 자료의 원래 회신을 하나로 확인해야 합니다.")
        papers[author] = paper
        if author == role:
            own = matched[0]
    return papers, own
