import json
import logging
import re
from datetime import datetime
from urllib.parse import urlsplit
from uuid import uuid4

from Agent.Common.display_numbers import DisplayNumbers
from codex_model import ModelError
from evidence import (
    IMAGES, MEDIA, SECTIONS, SUMMARY, archive, extract, inventory, is_reparse,
    project_dir, section_baseline, sections, update_archive,
)
from storage import KST, atomic_write, digest


LOG = logging.getLogger("project_manager")
LABELS = ("[파일 확인]", "[사용자 설명]", "[확인 필요]")
CONFIRM = {"이 방향으로 확정", "확정", "저장 확정"}
SEQUENCE_REQUEST = re.compile(
    r"(?:앞서안내한|앞서보여준|위에나온|그)?순서대로(?:진행|처리|정리)(?:해줘|해주세요|해|하자)"
)
SEQUENCE_REPLY = "여러 프로젝트의 자동 순차 정리는 지원하지 않습니다. 먼저 정리할 프로젝트 하나의 이름이나 ID를 알려 주세요."
ARCHIVE_CONTEXT_LIMIT = 26_000
REGISTRATION_QUESTIONS = {
    "name": "등록할 프로젝트 이름이 무엇인가요?",
    "purpose": "어떤 문제를 해결하려고 했나요?",
    "role": "그중 직접 맡거나 한 일은 무엇인가요?",
    "outcome": "어디까지 진행됐고 어떤 결과가 있었나요?",
}


def compact(value):
    return re.sub(r"[\W_]+", "", value.casefold())


def include_local_folders(root, index):
    result = dict(index)
    base = root / "Project"
    if not base.is_dir() or is_reparse(base):
        return result
    known = {item.get("folder", "").replace("\\", "/").casefold() for item in index.values()}
    for folder in sorted(base.iterdir()):
        relative = "Project/" + folder.name
        if folder.is_dir() and not is_reparse(folder) and relative.casefold() not in known:
            key = "folder-" + digest(relative.casefold())[:14]
            result[key] = {"id": key, "name": folder.name, "folder": relative}
    return result


def resolve_reference(reference, files, user_messages, root):
    reference = reference.strip()
    path = files.get(reference)
    if path is None and reference and not reference.startswith("https://"):
        relative = reference.replace("\\", "/")
        matches = [path for key, path in files.items() if relative in (
            key.partition("::")[2], path.relative_to(root).as_posix(), path.as_posix(), path.as_uri(),
        )]
        path = matches[0] if len(matches) == 1 else None
    if path is not None:
        return path.relative_to(root).as_posix(), path.as_uri()
    if reference.startswith("https://") and not any(char.isspace() for char in reference):
        url = urlsplit(reference)
        if url.hostname and not (url.username or url.password) and any(reference in text for text in user_messages):
            return reference, reference
    return "", ""


def draft_sources(draft):
    if "history_sources" in draft:
        return draft["history_sources"]
    # Drafts waiting for confirmation from before the two fields were separated.
    evidence = draft.get("evidence")
    return [evidence] if evidence and draft.get("original") else []


class Manager:
    def __init__(self, root, store, sheets, model):
        self.root, self.store, self.sheets, self.model = root, store, sheets, model
        self.numbers = DisplayNumbers.for_workspace(root)

    def candidates(self, refresh=False):
        if refresh and self.sheets:
            try:
                self.store.cache(self.sheets.index())
            except Exception as error:
                LOG.info("Sheets 색인 오프라인 (%s)", type(error).__name__)
        result = include_local_folders(self.root, self.store.index())
        for source, number in self.numbers.projects().items():
            if source in result:
                result[source]["display_id"] = number
        return result

    def process(self, event, notify=None):
        if event["reply"] is not None:
            return event["reply"]
        state = self.store.state(event["session"])
        message = event["message"].strip()
        command = message.rstrip(" .!?。").strip()
        key = event["event_key"]
        def progress(stage):
            self.store.save_request_stage(key, stage)
            if notify is not None:
                notify(stage)

        self.store.save_request_stage(key, "대상 프로젝트와 필요한 자료 범위를 확인하고 있습니다.")
        outcome = "요청에 대한 답변을 작성했습니다."
        try:
            existing = self.store.operation(key)
            if existing or command in CONFIRM:
                answer = self.commit(state, key, progress)
            elif command == "우선 보류":
                state["held"] = True
                answer = "이 안건을 보류했습니다. 다시 진행할 내용이 있으면 알려 주세요."
                outcome = "이 안건을 보류했습니다."
            elif SEQUENCE_REQUEST.fullmatch(compact(message)):
                answer = SEQUENCE_REPLY
            else:
                answer = self.respond(state, message, progress)
        except ModelError:
            LOG.warning("모델 호출 지연 (%s)", key)
            self.store.save_request_stage(key, "Codex 호출에서 답변을 받지 못했습니다.")
            raise
        except (ValueError, OSError) as error:
            LOG.warning("요청 검증 실패 (%s, %s)", key, type(error).__name__)
            answer = "기록을 처리하지 못했습니다. 대상 폴더, 근거, 수정 항목을 확인한 뒤 다시 요청해 주세요."
            outcome = "요청 검증에서 오류가 발생했습니다."
        state["history"] = (state["history"] + [{"user": message, "assistant": answer}])[-24:]
        self.store.finish(event, state, answer, outcome)
        return answer

    def respond(self, state, message, progress):
        candidates = self.candidates(refresh=not state.get("bound"))
        if state.get("bound"):
            bound = state["bound"]
            if bound not in candidates and bound.startswith("folder-"):
                replacements = [pid for pid, item in candidates.items()
                                if item.get("folder") == state.get("folder")]
                if len(replacements) == 1:
                    bound = state["bound"] = replacements[0]
            if bound not in candidates:
                return "이 안건에 연결된 프로젝트를 색인에서 찾지 못했습니다. 운영 시트의 프로젝트 ID를 확인해 주세요."
            targets = [bound]
            named = [item["name"] for key, item in candidates.items() if key != bound and
                     (key.casefold() in message.casefold() or
                      len(compact(item["name"])) >= 3 and compact(item["name"]) in compact(message))]
            if named:
                return "이 안건에는 기존 프로젝트가 연결돼 있습니다. 다른 프로젝트나 비교 건은 새 안건으로 시작해 주세요."
        elif state.get("compare"):
            targets = [key for key in state["compare"] if key in candidates]
            if len(targets) < 2:
                return "비교 대상 프로젝트를 운영 시트에서 확인해 주세요."
        elif state.get("new"):
            targets = []
        else:
            rows = [{**item, "registered": not key.startswith("folder-")} for key, item in candidates.items()]
            route, _ = self.model.ask("route", {"current_request": message, "history": state["history"], "index": rows})
            mode = route["mode"]
            if mode == "sequence":
                return SEQUENCE_REPLY
            by_number = {row["display_id"]: row["id"] for row in rows if row.get("display_id")}
            targets = list(dict.fromkeys(by_number.get(value, value) for value in route["ids"]))
            if mode == "list":
                if not rows:
                    return "조회할 프로젝트가 없습니다."
                return "\n".join(f"• {row['name']} | {row.get('display_id', row['id']) if row['registered'] else '미등록'} | {row.get('status') or '진행 상태 미확인'}"
                                 for row in rows)
            if mode in {"select", "compare"}:
                if not all(key in candidates for key in targets):
                    return "프로젝트명 또는 목록의 정확한 프로젝트 ID를 알려 주세요."
                if mode == "compare" and 2 <= len(targets) <= 5:
                    state["compare"] = targets
                elif mode == "select" and len(targets) == 1:
                    state["bound"] = targets[0]
                    state["folder"] = candidates[targets[0]]["folder"]
                else:
                    return "대상 프로젝트의 이름이나 ID를 확인해 주세요."
            elif mode == "new":
                state["new"] = True
                state["name"] = route["name"]
                targets = []
            else:
                return route["reply"] or "프로젝트 이름과 원하는 작업을 알려 주세요."
        projects, materials, snapshots = [], {}, {}
        comparison = len(targets) > 1
        if targets:
            if comparison:
                progress(f"대상 프로젝트 {len(targets)}개의 정리본과 관련 자료를 확인하고 있습니다.")
            else:
                progress("대상 프로젝트를 찾았습니다. 정리본과 관련 자료 목록을 확인하고 있습니다.")
        else:
            progress("등록에 필요한 질문과 확인 사항을 정리하고 있습니다.")
        explicit_inventory = not comparison
        for key in targets:
            item = candidates[key]
            folder = project_dir(self.root, item["folder"])
            content = archive(folder)
            project = {**item, "archive": content[:ARCHIVE_CONTEXT_LIMIT]}
            reviewed = set(SECTIONS)
            if not comparison and len(content) > ARCHIVE_CONTEXT_LIMIT:
                nearby = {}
                remaining = ARCHIVE_CONTEXT_LIMIT
                for name, (begin, end) in sections(content).items():
                    if name not in reviewed or end <= ARCHIVE_CONTEXT_LIMIT:
                        continue
                    if compact(name) in compact(message) and end - begin <= remaining:
                        nearby[name] = content[begin:end].strip()
                        remaining -= end - begin
                    else:
                        reviewed.remove(name)
                if nearby:
                    project["archive_sections"] = nearby
            snapshots[key] = (content, reviewed)
            projects.append(project)
            if explicit_inventory:
                materials.update({f"{key}::{relative}": path for relative, path in inventory(folder).items()})
        payload = {
            "current_request": message, "history": state["history"][-12:], "projects": projects,
            "candidate_name": state.get("name", ""), "new_case": bool(state.get("new")),
            "draft": state.get("draft", {}).get("edits", {}), "held": bool(state.get("held")),
            "file_keys": list(materials)[:500], "read_only": comparison,
        }
        read_materials = {}
        result, thread = self.model.ask("work", payload, state.get("codex"))
        if result["mode"] == "inspect":
            if comparison:
                allowed = set(targets)
                for key in result["paths"][:5]:
                    project_id, _, relative = key.partition("::")
                    if project_id in allowed and relative == "*":
                        item = candidates[project_id]
                        folder = project_dir(self.root, item["folder"])
                        materials.update({f"{project_id}::{rel}": path for rel, path in inventory(folder).items()})
                if materials:
                    payload["file_keys"] = list(materials)[:500]
                    result, thread = self.model.ask("work", payload, thread)
            excerpts, images = {}, []
            if result["mode"] == "inspect" and any(key in materials for key in result["paths"][:5]):
                progress("관련 원본 파일을 골라 내용을 읽고 있습니다.")
            for key in dict.fromkeys(result["paths"][:5]):
                if key not in materials:
                    continue
                path = materials[key]
                extension = path.suffix.lower()
                if extension in IMAGES:
                    if len(images) < 3 and path.stat().st_size <= 10_000_000:
                        images.append(path)
                        excerpts[key] = f"첨부 이미지 {len(images)}"
                        read_materials[key] = path
                    else:
                        excerpts[key] = "크기 또는 개수 제한으로 내용 미확인"
                elif extension in MEDIA:
                    excerpts[key] = "영상 파일의 존재만 확인. 영상 내용 미확인."
                else:
                    try:
                        excerpt = extract(path).strip()[:8500]
                        excerpts[key] = excerpt or "텍스트 추출 결과 없음"
                        if excerpt:
                            read_materials[key] = path
                    except Exception as error:
                        excerpts[key] = f"내용 미확인 ({type(error).__name__})"
            if result["mode"] == "inspect" and excerpts:
                progress("확인한 자료와 추가 확인이 필요한 자료를 구분해 답변을 작성하고 있습니다.")
                payload["materials"] = excerpts
                result, thread = self.model.ask("work", payload, thread, images)
        if thread:
            state["codex"] = thread
        if result["mode"] == "sequence":
            return SEQUENCE_REPLY
        if state.get("new") and result["registration_missing"]:
            missing = set(result["registration_missing"])
            if state.get("name") or result["name"].strip():
                missing.discard("name")
            questions = [question for field, question in REGISTRATION_QUESTIONS.items() if field in missing]
            if questions:
                return "\n".join(questions)
        if result["mode"] == "draft" and not comparison:
            snapshot = snapshots[targets[0]] if targets else ("", set(SECTIONS))
            answer = self.propose(state, result, projects, candidates, materials, read_materials, message, snapshot)
            if answer:
                return answer
        if result["mode"] == "inspect":
            return "자료 파일을 정확히 지정해 주세요. 파일명이나 프로젝트 안의 상대 경로를 알려 주시면 해당 자료를 확인하겠습니다."
        return result["reply"] or "현재 요청에서 추가로 확인해야 할 내용을 알려 주세요."

    def propose(self, state, result, projects, candidates, materials, read_materials, message, snapshot):
        content, reviewed = snapshot
        narrow = "이 부분만 수정" in message
        edits = {}
        for edit in result["edits"]:
            section, text = edit["section"], edit["text"].strip()
            paragraphs = re.split(r"\n\s*\n", text)
            if (section not in SECTIONS or section in edits or not text or len(text) > 2600
                    or any(not paragraph.lstrip("- *\t").startswith(LABELS) for paragraph in paragraphs)
                    or re.search(r"^#{1,2}(?:\s|$)", text, re.MULTILINE)):
                return "저장 전에 수정 항목의 내용과 근거를 더 확인해 주세요."
            edits[section] = text
        status = result["status"].strip()[:80]
        if narrow and (len(edits) != 1 or status):
            return "어느 항목 하나를 바꿀지와 새 내용을 알려 주세요."
        if edits.keys() - reviewed:
            return "대표 정리본이 길어 수정 대상 항목 전체를 확인하지 못했습니다. 먼저 수정할 항목 이름을 정확히 알려 주세요."
        if projects:
            project = {k: v for k, v in projects[0].items() if k not in {"archive", "archive_sections"}}
        elif state.get("new"):
            name = (result["name"] or state.get("name") or "").strip()
            if not name:
                return "등록할 프로젝트 이름을 알려 주세요."
            matches = [item for item in candidates.values()
                       if compact(item["name"]) == compact(name) or compact(item["folder"].split("/")[-1]) == compact(name)]
            if matches:
                return "이 이름의 프로젝트 또는 폴더가 있습니다. 새 안건에서 대상 ID를 지정해 자료 정리를 요청해 주세요."
            project = {"id": "PM-" + uuid4().hex[:16].upper(), "name": name, "folder": "Project/" + name}
            if state.get("draft", {}).get("project", {}).get("folder") == project["folder"]:
                project["id"] = state["draft"]["project"]["id"]
        else:
            return "저장 대상 프로젝트의 이름이나 ID를 알려 주세요."
        registering = state.get("new") or project["id"].startswith("folder-")
        if project["id"].startswith("folder-"):
            project["id"] = "PM-" + digest(project["folder"].casefold())[:16].upper()
        project_dir(self.root, project["folder"])
        user_messages = [message, *(turn["user"] for turn in state["history"])]
        normalized = compact(message)
        preserving_original = re.search(
            r"대표원본(?:링크)?(?:은|는|을|를)?(?:기존값(?:은|는|을|를)?)?"
            r"(?:그대로|유지|보존|건드리지|변경하지|바꾸지|수정하지)", normalized,
        )
        original_label, original = "", ""
        if not narrow and not preserving_original and (registering or "대표원본" in normalized):
            original_label, original = resolve_reference(result["original"], materials, user_messages, self.root)
        if not edits and not status and not original:
            return result["reply"] or "기록할 내용과 근거를 알려 주세요."
        file_based = any(
            paragraph.lstrip("- *\t").startswith("[파일 확인]") and paragraph not in section_baseline(content, section)
            for section, text in edits.items() for paragraph in re.split(r"\n\s*\n", text)
        )
        history_sources = []
        for reference in result["evidence"][:5]:
            label, _ = resolve_reference(reference, read_materials, user_messages, self.root)
            if label and label not in history_sources:
                history_sources.append(label)
        if file_based and not any(not source.startswith("https://") for source in history_sources):
            if len(read_materials) != 1:
                return "이번 정정의 근거 파일을 확인해야 합니다. 사용한 파일 이름이나 경로를 알려 주세요."
            path, = read_materials.values()
            history_sources.append(path.relative_to(self.root).as_posix())
        change = " ".join(result["change"].split())[:300]
        if not change:
            fields = list(edits)
            if status:
                fields.append("진행 상태")
            if original:
                fields.append("대표 원본 링크")
            change = ", ".join(fields) + " 항목 기록"
        draft = {
            "project": project, "edits": edits, "base": {name: section_baseline(content, name) for name in edits},
            "status": status, "base_status": project.get("status", ""), "change": change,
            "original": original, "base_original": project.get("original", ""),
            "original_label": original_label, "history_sources": history_sources,
        }
        previous = state.get("draft")
        if narrow and previous and previous["project"]["id"] == project["id"]:
            if previous["edits"].keys() - edits.keys() or previous["status"] or previous["original"]:
                history_sources = list(dict.fromkeys(draft_sources(previous) + history_sources))
            draft = {**previous, "edits": {**previous["edits"], **edits},
                     "base": {**previous["base"], **draft["base"]},
                     "history_sources": history_sources,
                     "change": (" / ".join((previous["change"], draft["change"])))[:300]}
        state["draft"] = draft
        state["held"] = False
        preview = [f"• {section}\n{value}" for section, value in draft["edits"].items()]
        if draft["status"]:
            preview.append(f"• 진행 상태 — {draft['status']}")
        if draft["original"]:
            preview.append(f"• 대표 원본 — {draft.get('original_label') or draft['original']}")
        if sources := draft_sources(draft):
            preview.append("• 이번 변경의 근거\n" + "\n".join(sources))
        details = "\n\n".join(preview)
        return (f"{project['name']} 저장 제안\n{details}\n\n"
                + (result["reply"][:4000] + "\n\n" if result["reply"] else "")
                + "저장하려면 ‘이 방향으로 확정’이라고 답해 주세요.")

    def commit(self, state, key, progress):
        entry = self.store.operation(key)
        if entry:
            data = json.loads(entry["data"])
        else:
            draft = state.get("draft")
            if not draft:
                return "이 안건에 저장을 기다리는 초안이 없습니다."
            if state.get("held"):
                return "이 안건은 보류 중입니다. 진행할 내용을 다시 알려 주시면 초안을 확인하겠습니다."
            project = draft["project"].copy()
            index = self.candidates(refresh=True)
            registered = [row for pid, row in index.items()
                          if not pid.startswith("folder-") and row["folder"].casefold() == project["folder"].casefold()]
            if registered and registered[0]["id"] != project["id"]:
                state.pop("draft")
                return "다른 안건에서 이 폴더를 먼저 등록했습니다. 해당 프로젝트 ID로 다시 요청해 주세요."
            if state.get("new"):
                existing = project_dir(self.root, project["folder"])
                if existing.exists():
                    return "이름이 같은 폴더가 생겼습니다. 기존 폴더를 대상으로 새 안건에서 요청해 주세요."
            latest = index.get(project["id"], {})
            if latest and latest.get("folder") != project["folder"]:
                state.pop("draft")
                return "색인의 폴더 경로가 변경됐습니다. 대상 프로젝트를 다시 조회해 주세요."
            project.update(latest)
            path = project_dir(self.root, project["folder"])
            before = archive(path)
            current_original = project.get("original", "")
            conflicts = [name for name, base in draft["base"].items() if section_baseline(before, name) != base]
            if draft["status"] and project.get("status", "") != draft["base_status"]:
                conflicts.append("진행 상태")
            if draft["original"] and current_original not in (draft.get("base_original", current_original), draft["original"]):
                conflicts.append("대표 원본 링크")
            if conflicts:
                state.pop("draft")
                return "다른 안건에서 변경된 항목이 있습니다. 최신 내용을 기준으로 다시 요청해 주세요. " + ", ".join(conflicts)
            updated = update_archive(before, project, draft["edits"])
            when = datetime.now(KST)
            project.update(status=draft["status"] or project.get("status") or "미확인",
                           material="정리 완료" if all(
                               section_baseline(updated, name) for name in SECTIONS
                           ) else "추가 확인 필요",
                           original=draft["original"] or current_original,
                           updated=when.date().isoformat())
            if updated == before and project["status"] == draft["base_status"] and project["original"] == current_original:
                state.pop("draft")
                return "저장된 내용과 같습니다."
            if not latest:
                project["display_id"] = self.numbers.assign("PJ", project["id"], when)
            data = {"project": project, "content": updated, "before": digest(before), "when": when.isoformat(timespec="seconds"),
                    "change": draft["change"], "evidence": "\n".join(draft_sources(draft)) or (
                        f"{project['folder']}/{SUMMARY} · 사용자 설명")}
            self.store.stage(key, data)
        progress("확정한 변경을 로컬 정리본에 반영하고 있습니다.")
        if not self.apply_local(key, data):
            return "정리본 변경을 보류했습니다. 미반영 기록이 남아 있습니다. 충돌 여부를 확인한 뒤 다시 시도해 주세요."
        project = data["project"]
        state.update(bound=project["id"], folder=project["folder"], held=False)
        for name in ("draft", "new"):
            state.pop(name, None)
        progress("로컬 반영을 확인했습니다. Google Sheets 반영 상태를 확인하고 있습니다.")
        self.flush_sheets()
        sheet_ok = bool(self.store.operation(key)["sheet_done"])
        if digest(data["content"]) != data["before"]:
            file_note = f"수정 파일 · {project['folder']}/{SUMMARY}"
        else:
            file_note = "수정 파일 · 로컬 파일 변경 없음"
        sheet_note = "Google Sheets 목록과 이력에 반영했습니다." if sheet_ok else "Google Sheets 반영은 재시도 대기 중입니다."
        return f"{project['name']} ({project.get('display_id', project['id'])})\n{file_note}\n변경 내용 · {data['change']}\n{sheet_note}"

    def apply_local(self, key, data):
        if self.store.operation(key)["local_done"]:
            return True
        project = data["project"]
        try:
            folder = project_dir(self.root, project["folder"])
            current = archive(folder)
            if current != data["content"]:
                if digest(current) != data["before"]:
                    LOG.warning("로컬 정리본 충돌 (%s)", key)
                    return False
                folder.mkdir(exist_ok=True)
                atomic_write(folder / SUMMARY, data["content"])
        except (ValueError, OSError) as error:
            LOG.warning("로컬 정리본 저장 대기 (%s, %s)", key, type(error).__name__)
            return False
        self.store.local_done(key, project)
        return True

    def flush_sheets(self):
        if not self.sheets:
            return
        for item in self.store.pending(local=False):
            key = item["event_key"]
            data = json.loads(item["data"])
            try:
                self.sheets.apply(key, data)
            except Exception as error:
                LOG.warning("Sheets 반영 대기 (%s, %s)", key, type(error).__name__)
                break
            self.store.sheet_done(key, data["project"])

    def recover(self):
        for item in self.store.pending(local=True):
            self.apply_local(item["event_key"], json.loads(item["data"]))
        self.flush_sheets()
