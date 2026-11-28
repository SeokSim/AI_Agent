import os
import re
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from evidence import MEDIA, SUPPORTED, is_reparse, project_dir


COMMAND = re.compile(r"자료\s+보관(?:\s+(.+))?")
MAX_FILES = 5
MAX_BYTES = 50 * 1024 * 1024


def target_text(message):
    match = COMMAND.fullmatch(message.strip())
    return (match[1] or "").strip() if match else None


def file_id_valid(value):
    return isinstance(value, str) and re.fullmatch(r"F[A-Z0-9]{2,31}", value) is not None


class ArchiveError(ValueError):
    pass


def validate_url(url):
    if not isinstance(url, str):
        raise ArchiveError("Slack 다운로드 주소를 확인할 수 없습니다.")
    address = urlsplit(url)
    if (address.scheme != "https" or address.netloc.lower() not in {"files.slack.com", "files.slack.com:443"}
            or not address.path.startswith("/files-pri/")):
        raise ArchiveError("Slack이 직접 보관하는 비공개 첨부만 받을 수 있습니다.")


class FileRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def save_download(url, token, size, target):
    validate_url(url)
    request = Request(url, headers={"Authorization": f"Bearer {token}"})
    opener = build_opener(FileRedirect())
    temporary = None
    try:
        with opener.open(request, timeout=15) as response:
            if response.status != 200:
                raise ArchiveError("Slack이 첨부 원문을 보내지 않았습니다.")
            with NamedTemporaryFile(dir=target.parent, prefix=".download-", delete=False) as stream:
                temporary = Path(stream.name)
                received = 0
                while chunk := response.read(min(65536, size - received + 1)):
                    received += len(chunk)
                    if received > size:
                        raise ArchiveError("Slack에 표시된 크기와 파일 본문이 다릅니다.")
                    stream.write(chunk)
                if received != size:
                    raise ArchiveError("Slack 파일 전송이 끝나기 전에 연결이 끊겼습니다.")
                stream.flush()
                os.fsync(stream.fileno())
        if os.name == "nt":
            os.rename(temporary, target)
        else:
            os.link(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def archive_file(client, user_id, folder, file_id):
    if not file_id_valid(file_id):
        raise ArchiveError("Slack 파일 ID를 확인할 수 없습니다.")
    slot = folder / "Slack_원본" / file_id
    for directory in (slot.parent, slot):
        if os.path.lexists(directory) and (is_reparse(directory) or not directory.is_dir()):
            raise ArchiveError("보관 위치의 링크 또는 연결을 확인해 주세요.")
    existing = [entry for entry in slot.iterdir() if not entry.name.startswith(".")] if slot.is_dir() else []
    if existing:
        if len(existing) == 1 and existing[0].is_file() and not is_reparse(existing[0]):
            return existing[0], "이미 보관"
        raise ArchiveError("같은 Slack 파일 ID의 보관 위치를 확인해 주세요.")
    info = client.files_info(file=file_id).get("file") or {}
    if (info.get("id") != file_id or info.get("user") != user_id
            or info.get("is_external") or info.get("mode") not in {"hosted", "snippet"}):
        raise ArchiveError("지정 사용자가 Slack에 직접 올린 원본만 보관할 수 있습니다.")
    name, size = info.get("name"), info.get("size")
    if (not isinstance(name, str) or not name or name.startswith(".") or len(name) > 180
            or name != name.rstrip(" .") or re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
            or os.path.isreserved(name) or Path(name).suffix.lower() not in SUPPORTED | MEDIA):
        raise ArchiveError("파일 이름이나 자료 형식을 확인해 주세요.")
    if type(size) is not int or not 0 <= size <= MAX_BYTES:
        raise ArchiveError("파일 1개당 50 MiB까지 보관할 수 있습니다.")
    for directory in (slot.parent, slot):
        directory.mkdir(exist_ok=True)
        if is_reparse(directory):
            raise ArchiveError("보관 위치의 링크 또는 연결을 확인해 주세요.")
    target = slot / name
    save_download(info.get("url_private_download") or info.get("url_private"), client.token, size, target)
    return target, "보관 완료"


def process_archive(manager, client, settings, event, target, notify):
    from slack_sdk.errors import SlackApiError

    store = manager.store
    if event["reply"] is not None:
        return event["reply"]
    state = store.state(event["session"])
    key = event["event_key"]
    received = store.attachment_ids(key)
    pending = state.get("slack_archive", {})
    file_ids = pending.get("files", []) or received

    def finish(text):
        store.finish(event, state, text, text.splitlines()[0])
        return text

    if not file_ids:
        return finish("파일을 첨부하고 메시지에 ‘자료 보관 <프로젝트명 또는 ID>’를 적어 주세요.")
    if len(file_ids) > MAX_FILES:
        return finish("한 요청에서 파일 5개까지 보관할 수 있습니다. 파일을 나눠 새 요청으로 보내 주세요.")
    if pending and received and set(received) != set(file_ids):
        return finish("이 스레드에 아직 처리할 첨부가 있습니다. 새 파일은 새 스레드에 보내 주세요.")

    state["slack_archive"] = {**pending, "files": file_ids}
    projects = manager.candidates(refresh=True)
    locked_folder = pending.get("folder") or state.get("folder")
    if target:
        exact_id = next((item for pid, item in projects.items() if pid.casefold() == target.casefold()), None)
        matches = [exact_id] if exact_id else [item for item in projects.values()
                                               if item["name"].casefold() == target.casefold()]
    else:
        matches = [item for item in projects.values() if item["folder"] == locked_folder]
    if len(matches) != 1:
        return finish("프로젝트를 하나로 확인할 수 없습니다. 같은 스레드에 ‘자료 보관 <정확한 프로젝트 ID 또는 이름>’을 보내 주세요.")
    project = matches[0]
    if locked_folder and project["folder"] != locked_folder:
        return finish("이 스레드에 연결된 프로젝트에만 자료를 보관할 수 있습니다. 다른 프로젝트는 새 스레드에서 요청해 주세요.")
    try:
        folder = project_dir(manager.root, project["folder"])
        if not folder.is_dir():
            raise ValueError
    except (OSError, ValueError):
        return finish("프로젝트의 기존 로컬 폴더를 확인할 수 없습니다. 폴더를 확인한 뒤 다시 요청해 주세요.")

    stage = "Slack 첨부를 지정한 프로젝트 폴더에 보관하고 있습니다."
    state["slack_archive"]["folder"] = project["folder"]
    store.save_request_stage(key, stage, state=state)
    notify(stage)
    lines, remaining = [], []
    for file_id in file_ids:
        try:
            path, result = archive_file(client, settings["user_id"], folder, file_id)
            lines.append(f"• {result} · {path.relative_to(manager.root).as_posix()}")
        except (SlackApiError, HTTPException, OSError, ValueError) as error:
            remaining.append(file_id)
            if isinstance(error, ArchiveError):
                reason = str(error)
            elif isinstance(error, SlackApiError) and error.response.get("error") == "missing_scope":
                reason = "Project_Manager 앱의 files:read 권한과 재설치 승인이 필요합니다."
            else:
                reason = "파일 접근 또는 로컬 저장에 실패했습니다."
            lines.append(f"• 보관 대기 · {file_id} · {reason}")
    if remaining:
        state["slack_archive"] = {"folder": project["folder"], "files": remaining}
        lines.append("접근이나 저장 문제를 해결한 뒤 같은 스레드에서 ‘자료 보관’을 보내면 대기 파일을 다시 처리합니다.")
    else:
        state.pop("slack_archive")
    saved = len(file_ids) - len(remaining)
    return finish("\n".join([f"Slack 첨부 확인 · {project['name']} · 보관 {saved}건 · 대기 {len(remaining)}건", *lines]))
