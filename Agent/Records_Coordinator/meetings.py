"""Build a meeting page from the current Slack thread and its confirmed replies."""

import re

from Agent.Common.slack_reply import title_link
from Agent.Common.slack_receipts import RECEIPT_EVENT

from .contracts import CHANGE, IDENTIFIER, QUESTION, Review, TS, Uncertain, digest, fits, line
from .notion import save_managed_page


def permalink(channel, ts):
    return f"https://app.slack.com/archives/{channel}/p{ts.replace('.', '')}"


def reader_text(text):
    """Keep the source message IDs in the ledger and link only the thread in the minutes."""
    slack = r"https://(?:[\w-]+\.)?slack\.com/archives/[^\s<>|]+"
    text = re.sub(rf"<{slack}(?:\|([^<>]*))?>", lambda match: match[1] or "Slack 원문", text)
    return re.sub(slack, "Slack 원문", text).strip()


def metadata(event):
    value = event.get("metadata") or {}
    return (value.get("event_type"), value.get("event_payload", {})) if isinstance(value, dict) else (None, {})


def chat_only_turn(event, private_turns):
    from Agent.Common.mention_meeting import chat_only
    text = event.get("text")
    if (event.get("user") and not any(event.get(k) for k in ("bot_id", "app_id", "bot_profile"))
            and isinstance(text, str) and chat_only(text)):
        private_turns.add(event["ts"])
        return True
    fields = metadata(event)[1]
    return isinstance(fields, dict) and any(isinstance(fields.get(k), str) and fields[k] in private_turns
                                           for k in ("trigger", "origin"))


class Meetings:
    def __init__(self, scope, store, slack, model, notion, notify):
        self.scope, self.store, self.slack, self.model, self.notion, self.notify = (
            scope, store, slack, model, notion, notify)

    def question(self, event):
        event_type, data = metadata(event)
        sender = self.scope.senders.get(event.get("bot_id"))
        if (event_type == QUESTION and sender and sender.role == "Project_Lead" and isinstance(data, dict)
                and fits(IDENTIFIER, data.get("id")) and line(data.get("question"), 1000)
                and data.get("thread_ts", event.get("thread_ts")) == event.get("thread_ts")
                and isinstance(event.get("text"), str) and data["question"] in event["text"]):
            return data["id"], data["question"]
        return None

    def read(self, thread):
        records, private_turns = [], set()
        for event in self.slack.thread(thread):
            ts = event.get("ts")
            if (not fits(TS, ts) or event.get("user") == self.slack.user or event.get("bot_id") == self.slack.bot
                    or (event.get("bot_id") and metadata(event)[0] == RECEIPT_EVENT)):
                continue
            sender = self.scope.senders.get(event.get("bot_id"))
            if (event.get("bot_id") or event.get("app_id") or event.get("subtype") == "bot_message") and not sender:
                continue
            if chat_only_turn(event, private_turns):
                continue
            text = event.get("text", "")
            who = sender.role if sender else event.get("user", "미정")
            if ts != thread and isinstance(text, str) and text.strip() in {
                    "회의록 갱신", "회의록 상태", "회의록 재시도", "회의록 미생성 확인", "답글 미전송 확인"}:
                continue
            if isinstance(text, str) and text and metadata(event)[0] != CHANGE:
                records.append({"ts": ts, "author": who, "text": text, "link": permalink(self.slack.channel, ts)})
        return records

    def run(self, thread, state):
        if state.get("scope") != self.scope.version:
            raise Review("회의록의 연결 범위가 변경됐습니다. 저장 대상을 다시 확인해 주세요.")
        if ("rendered" in state and not any(state.get(flag) for flag in ("creating", "adding_managed", "attempted_update"))
                and digest(self.read(thread)) != state["source_hash"]):
            state.pop("rendered")
        if "rendered" not in state:
            sources = self.read(thread)
            if not sources or sources[0]["ts"] != thread:
                raise RuntimeError("Slack에서 원문 스레드를 다시 확인해야 합니다.")
            if sum(len(item["text"]) for item in sources) > 110_000:
                raise Review("회의 원문이 자동 작성 한도를 넘었습니다. 같은 스레드에서 범위를 확인해 주세요.")
            minutes = self.model.minutes(state["title"], sources)
            content = self.render(thread, state, sources, minutes)
            if self.read(thread) != sources:
                raise RuntimeError("작성 중 Slack 원문이 변경됐습니다. 갱신 또는 재시도로 다시 대조해 주세요.")
            state["rendered"] = content
            state["source_hash"] = digest(sources)
            self.store.put("meeting", thread, state)
        key = f"RC-{self.slack.channel}-{thread}"
        save_managed_page(self.notion, key, state["title"], state["rendered"], state,
                          lambda: self.store.put("meeting", thread, state))
        state["pending"] = False
        state.pop("error", None)
        self.store.put("meeting", thread, state)
        self.notify(thread, f"meeting:{thread}:{state['revision']}",
                    f"회의록 : {title_link(state['title'], state['url'])}")

    def render(self, thread, state, sources, minutes):
        source_by_id = {item["ts"]: item for item in sources}
        sections = {key: [] for key in ("의견과 근거", "주요 이견", "미결 사항", "후속 작업")}
        summary = minutes["summary"].strip()
        if len(summary) > 2000:
            raise RuntimeError("회의 핵심 요약이 저장 분량을 초과했습니다.")
        for item in minutes["items"]:
            source = source_by_id.get(item["source"])
            if (not source or not item["quote"].strip() or item["quote"] not in source["text"]
                    or item["section"] not in sections or not item["text"].strip()):
                raise RuntimeError("회의 초안의 근거 구절이 원문과 일치하지 않습니다.")
            value = f"• {source['author']} · {reader_text(item['text'])}\n  근거 “{reader_text(item['quote'])}”"
            if value not in sections[item["section"]]:
                sections[item["section"]].append(value)
        confirmed, history = [], []
        for decision_id, entries in state["decisions"].items():
            current = entries[-1]
            registered = state["questions"].get(decision_id, {})
            label = reader_text(registered.get("question", "")) or "이전 결정"
            if current["state"] == "confirmed":
                confirmed.append(f"• {label} · {reader_text(current['quote'])}")
            else:
                sections["미결 사항"].append(f"• {label} · 미정")
            if len(entries) > 1:
                history.extend(f"• {label if entry['question_ts'] == registered.get('ts') else '이전 질문'} · "
                               f"{'확정' if entry['state'] == 'confirmed' else '보류'} · "
                               f"{reader_text(entry['quote'])}" for entry in entries)
        for decision_id, question in state["questions"].items():
            previous = state["decisions"].get(decision_id, [])
            if not previous or previous[-1]["question_ts"] != question["ts"]:
                sections["미결 사항"].append(f"• {reader_text(question['question'])} · 미정")
        groups = [("핵심 요약", [reader_text(summary)] if summary else []), ("안건", [reader_text(state["title"])]),
                  ("확정 결정", confirmed), *sections.items(), ("결정 변경 이력", history),
                  ("회의 원문", [permalink(self.slack.channel, thread)])]
        parts = ["\n".join([heading, "\n".join(values) if values else "미정"]) for heading, values in groups]
        return "\n\n".join(parts)

    def sync_questions(self, messages, state):
        for event in messages:
            question = self.question(event)
            ts = event.get("ts")
            if not question or not fits(TS, ts):
                continue
            decision_id, body = question
            prior = state["questions"].get(decision_id)
            if prior is None or prior["ts"] <= ts:
                if prior and prior["ts"] == ts and prior["question"] != body:
                    raise Review("등록된 결정 질문의 원문이 수정됐습니다. Project_Lead가 질문을 새로 올려 주세요.")
                state["questions"][decision_id] = {"ts": ts, "question": body,
                                                   "link": permalink(self.slack.channel, ts)}

    def verify_answer_sources(self, messages, key, question, ts, text):
        by_ts = {message.get("ts"): message for message in messages}
        original = by_ts.get(question["ts"], {})
        if self.question(original) != (key, question["question"]):
            raise Review("Slack에서 결정 질문 원문을 다시 확인해 주세요. 필요한 경우 Project_Lead가 질문을 새로 올려 주세요.")
        reply = by_ts.get(ts, {})
        if (not isinstance(reply.get("text"), str) or reply["text"].strip() != text
                or reply.get("user") != self.scope.slack["user_id"] or reply.get("bot_id") or reply.get("app_id")):
            raise Review("Slack에서 사용자 답변 원문을 다시 확인해 주세요.")

    @staticmethod
    def open_questions(state, ts):
        return [key for key, question in state["questions"].items() if question["ts"] < ts and not any(
            entry["question_ts"] == question["ts"] for entry in state["decisions"].get(key, []))]

    def answer(self, thread, state, event, verified=None):
        text, ts = event["text"].strip(), event["ts"]
        parsed = re.fullmatch(r"결정\s+([A-Za-z0-9_.-]+)\s+(.+)", text, re.DOTALL)
        for entries in state["decisions"].values():
            if any(entry["ts"] == ts for entry in entries):
                return False
        messages = list(self.slack.thread(thread))
        self.sync_questions(messages, state)
        if parsed:
            key, reply = parsed.groups()
            if key not in state["questions"] or state["questions"][key]["ts"] >= ts:
                raise Review("이 답변보다 먼저 같은 스레드에 올라온 Project_Lead 결정 질문 ID를 확인해 주세요.")
        else:
            open_ids = self.open_questions(state, ts)
            if not open_ids:
                return False
            if len(open_ids) != 1:
                raise Review("열린 질문이 여러 개입니다. ‘결정 <질문 ID> <답변>’으로 알려 주세요.")
            key, reply = open_ids[0], text
        question = state["questions"][key]
        self.verify_answer_sources(messages, key, question, ts, text)
        if verified:
            verified()
        result = self.model.decision(question["question"], reply)
        status, quote = result.get("state"), result.get("quote")
        if status not in {"confirmed", "deferred"} or not isinstance(quote, str) or not quote.strip() or quote not in reply:
            raise Review("확정 또는 보류할 결정과 후속 행동을 같은 스레드에 구체적으로 알려 주세요.")
        self.verify_answer_sources(self.slack.thread(thread), key, question, ts, text)
        entries = state["decisions"].setdefault(key, [])
        entries.append({"state": status, "quote": quote, "ts": ts, "question_ts": question["ts"],
                        "link": permalink(self.slack.channel, ts)})
        return True
