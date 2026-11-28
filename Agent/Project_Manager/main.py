import argparse
import logging
import os
import subprocess
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from uuid import UUID, uuid4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from Agent.Common.slack_settings import read_settings
from codex_model import Codex, ModelError
from manager import Manager
from sheets import Sheets, SheetsHTTPError
from slack_runtime import check, identity, serve
from storage import Store, atomic_write, file_lock

RUNTIME = HERE / ".runtime"
LOG = logging.getLogger("project_manager")


def load_google_path():
    if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip():
        return
    legacy = RUNTIME / "google-key-path.txt"
    if (RUNTIME / "google-credential-path.dpapi").is_file():
        helper = HERE.parent / "Common" / "GoogleCredential.ps1"
        if not helper.is_file():
            raise RuntimeError("공통 Google 인증 스크립트를 찾을 수 없습니다")
        # Only a private subprocess pipe carries the decoded path into Python.
        environment = {**os.environ, "PM_GOOGLE_HELPER": str(helper), "PM_CREDENTIAL_DIRECTORY": str(RUNTIME)}
        command = ("$ErrorActionPreference = 'Stop'; [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
                   "Import-Module (Join-Path $PSHOME 'Modules/Microsoft.PowerShell.Security'); "
                   ". $env:PM_GOOGLE_HELPER; Get-AgentGoogleCredentialPath -RuntimeDirectory $env:PM_CREDENTIAL_DIRECTORY")
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command],
                capture_output=True, encoding="utf-8", env=environment, timeout=15, check=True,
            )
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise RuntimeError("같은 Windows 사용자에서 보호된 Google 인증 경로를 확인하세요") from None
        path = result.stdout.strip()
        if not path:
            raise RuntimeError("보호된 Google 인증 경로가 비어 있습니다")
    elif legacy.is_file():
        path = legacy.read_text(encoding="utf-8-sig").strip()
    else:
        return
    if path:
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = path


def application():
    settings = read_settings(HERE)
    load_google_path()
    file = RotatingFileHandler(RUNTIME / "project_manager.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    file.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(file)
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    spreadsheet = settings["google"]["spreadsheet_id"]
    store = Store(RUNTIME / "state.sqlite3")
    return settings, Manager(ROOT, store, Sheets(spreadsheet) if spreadsheet else None,
                             Codex(settings["codex"], RUNTIME, HERE / "OPERATIONS.md"))


def doctor(manager, settings):
    okay = True
    try:
        command = manager.model.login()
        result = subprocess.run([command, "--version"], capture_output=True,
                                encoding="utf-8", env=manager.model.environment(), timeout=20)
        print("Codex:", result.stdout.strip(), "· ChatGPT 로그인")
    except ModelError as error:
        print("Codex:", str(error))
        okay = False
    except (OSError, subprocess.TimeoutExpired) as error:
        print("Codex: 버전 확인 실패", type(error).__name__)
        okay = False
    if manager.sheets:
        try:
            count = len(manager.sheets.index())
            manager.sheets.check_header("업데이트_이력")
            print("Google Sheets: 로컬 인증 읽기 성공 · 프로젝트", count)
        except Exception as error:
            message = str(error) if isinstance(error, SheetsHTTPError) else type(error).__name__
            print("Google Sheets: 로컬 인증 또는 공유 확인 필요", message)
            okay = False
    else:
        print("Google Sheets: 운영 문서 ID 설정 필요")
        okay = False
    try:
        client, bot, _ = check(settings["slack"])
        print("Slack: 비공개 채널과 지정 사용자·봇 멤버십 확인 · 봇", bot)
        scopes = next((value for name, value in client.auth_test().headers.items()
                       if name.lower() == "x-oauth-scopes"), "")
        if not scopes:
            print("Slack 첨부: 현재 토큰의 files:read 확인 필요")
        elif "files:read" in {scope.strip() for scope in scopes.split(",")}:
            print("Slack 첨부: 현재 토큰의 files:read 확인")
        else:
            print("Slack 첨부: files:read 추가 및 앱 재설치 승인 대기")
    except Exception as error:
        response = getattr(error, "response", None)
        code = response.get("error") if response is not None else type(error).__name__
        print("Slack: 토큰 또는 봇 멤버십 확인 필요", code)
        okay = False
    return 0 if okay else 1


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8-sig")
    parser = argparse.ArgumentParser(description="Project_Manager")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("serve", "doctor", "sync", "pending", "slack-identity"):
        commands.add_parser(command)
    desktop = commands.add_parser("desktop")
    desktop.add_argument("--session", type=UUID)
    desktop.add_argument("--event-id", type=UUID)
    desktop.add_argument("--input-file", type=Path)
    args = parser.parse_args()
    RUNTIME.mkdir(exist_ok=True)
    settings, manager = application()
    store = manager.store
    if args.command == "doctor":
        return doctor(manager, settings)
    if args.command == "slack-identity":
        _, bot = identity(settings["slack"])
        print(f"Slack 봇 사용자 ID {bot}")
        return 0
    if args.command == "pending":
        print(f"로컬 복구 대기 {len(store.pending(local=True))}건 · Sheets 반영 대기 {len(store.pending(local=False))}건")
        return 0
    if args.command == "sync":
        with file_lock(RUNTIME / "work.lock"):
            manager.recover()
        return main_status(store)
    if args.command == "serve":
        with file_lock(RUNTIME / "daemon.lock", wait=False):
            manager.model.login()
            pid = RUNTIME / "server.pid"
            atomic_write(pid, str(os.getpid()))
            try:
                with file_lock(RUNTIME / "work.lock"):
                    manager.recover()
                serve(manager, settings["slack"], RUNTIME)
            finally:
                pid.unlink(missing_ok=True)
        return 0
    message = args.input_file.read_text(encoding="utf-8-sig") if args.input_file else sys.stdin.read()
    if not message.strip():
        parser.error("요청을 UTF-8 표준 입력 또는 --input-file로 전달하세요")
    reply, session_id = desktop_turn(manager, message, args.session, args.event_id)
    print(reply)
    print(f"PM 세션 ID {session_id}")
    return 0


def desktop_turn(manager, message, session_id=None, event_id=None):
    session_id = str(UUID(str(session_id))) if session_id else str(uuid4())
    event_id = str(UUID(str(event_id))) if event_id else str(uuid4())
    session = "desktop:" + session_id
    if not message.strip():
        raise ValueError("프로젝트 요청이 비어 있습니다")
    key = session + ":" + event_id
    with file_lock(RUNTIME / "work.lock"):
        manager.store.enqueue(key, session, "desktop", "", "", message)
        reply = manager.process(manager.store.event(key))
    return reply, session_id


def main_status(store):
    local, remote = len(store.pending(local=True)), len(store.pending(local=False))
    print(f"로컬 복구 대기 {local}건 · Sheets 반영 대기 {remote}건")
    return int(bool(local or remote))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyboardInterrupt, BrokenPipeError):
        raise SystemExit(130) from None
    except ModelError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2) from None
    except Exception as error:
        response = getattr(error, "response", None)
        code = response.get("error") if response is not None else type(error).__name__
        LOG.error("실행 중단 (%s)", code)
        print(f"실행 중단 ({code}). .runtime/project_manager.log를 확인하세요.", file=sys.stderr)
        raise SystemExit(1) from None
