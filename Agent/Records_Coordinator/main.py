"""Windows entry point for Records_Coordinator."""

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys


ROLE = Path(__file__).resolve().parent
ROOT = ROLE.parents[1]
RUNTIME = ROLE / ".runtime"
sys.path.insert(0, str(ROOT))

from Agent.Common.slack_settings import read_settings
from Agent.Records_Coordinator.codex_model import Model
from Agent.Records_Coordinator.contracts import Scope, Review
from Agent.Records_Coordinator.git_records import GitRecords
from Agent.Records_Coordinator.lead_approvals import LeadApprovals
from Agent.Records_Coordinator.meeting_catalog import approve_catalog, historical_original, recover_meeting, require_catalog
from Agent.Records_Coordinator.notion import Notion
from Agent.Records_Coordinator.sheets import Sheets
from Agent.Records_Coordinator.slack_runtime import LOG, Slack, Worker, connect
from Agent.Records_Coordinator.storage import Store, worker_lock


def value(name, label):
    result = os.environ.get(name)
    if not result:
        raise Review(f"{label} 자격 증명을 확인해 주세요.")
    return result


def display_error(error):
    # API libraries may put credentials or source content in exception messages.
    return str(error) if isinstance(error, Review) else type(error).__name__


def main(argv=None):
    parser = argparse.ArgumentParser(description="Records_Coordinator Windows 작업자")
    parser.add_argument("action", choices=["check", "serve", "status", "approve-catalog", "recover-meeting"])
    parser.add_argument("--data-source-id")
    parser.add_argument("--previous-data-source-id")
    parser.add_argument("--thread-url")
    parser.add_argument("--confirm-absent", action="store_true")
    parser.add_argument("--codex")
    parser.add_argument("--workspace-only", action="store_true",
                        help="Slack의 공용 도구 요청을 처리합니다.")
    args = parser.parse_args(argv)
    RUNTIME.mkdir(exist_ok=True)
    handler = RotatingFileHandler(RUNTIME / "agent.log", maxBytes=512_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    for name in ("slack_sdk", "urllib3", "google"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    if args.action == "status":
        from collections import Counter

        store = Store(RUNTIME / "state.sqlite3")
        for kind in ("change", "meeting", "reply", "scope_review"):
            items = [value for _, value in store.states(kind)]
            counts = Counter(item.get("status", "확인" if (item.get("sent") or item.get("page")) and not item.get("pending")
                                      else "대기") for item in items)
            print(f"{kind} {dict(counts)}")
        return 0
    try:
        scope = Scope.read(read_settings(ROLE), app_required=args.action == "serve")
    except (OSError, KeyError, ValueError):
        print("settings.example.toml의 연결 항목을 로컬 settings.toml에서 확인하세요.")
        return 1
    if not scope.approved and args.action == "serve":
        print("승인된 설정을 확인한 뒤 [records] approved = true로 변경하세요.")
        return 1
    git = GitRecords(ROOT, RUNTIME, scope.review_branch)
    approvals = (LeadApprovals(scope, ROOT / "Agent/Project_Lead/.runtime/state.sqlite3")
                 if scope.lead_approval and not args.workspace_only else None)

    def slack_service():
        if "app_id" not in scope.slack:
            raise Review("Slack 전용 앱 등록과 비공개 채널 초대를 마쳐 주세요.")
        service = Slack(scope, value("RECORDS_SLACK_BOT_TOKEN", "Slack"))
        if approvals:
            approvals.check()
        if not args.workspace_only:
            if scope.change_history and not scope.legacy_channel_retired:
                service.bind_change_history(scope.change_history)
            for project in scope.lead_projects.values():
                service.check_project(project["channel_id"], project["lead_user_id"])
        return service

    checks = {
        "Slack": slack_service,
        "Git": lambda: git,
        "Sheets": lambda: Sheets(scope.spreadsheet, scope.tab,
                                  value("RECORDS_GOOGLE_PATH", "Sheets 서비스 계정 경로")),
        "Notion": lambda: Notion(scope.notion_parent, value("RECORDS_NOTION_TOKEN", "Notion"),
                                 scope.meeting_data_source_id),
        "Codex": lambda: Model(args.codex),
    }
    if args.workspace_only:
        checks = {key: checks[key] for key in ("Slack", "Codex")}
    try:
        with worker_lock(RUNTIME / "worker.lock"):
            store = None if args.workspace_only else Store(RUNTIME / "state.sqlite3")
            documents = ROOT / "Agent/Common/.runtime/meeting-documents.sqlite3"
            if args.action in ("approve-catalog", "recover-meeting"):
                if not store or not scope.approved:
                    raise Review("승인된 정식 기록 모드에서 실행해 주세요.")
                notion = checks["Notion"]()
                notion.check()
                if args.action == "approve-catalog":
                    approve_catalog(scope, store, documents, args.data_source_id, args.previous_data_source_id)
                    print("승인된 회의록 저장 대상을 확인했습니다.")
                else:
                    print(recover_meeting(scope, store, notion, documents, args.thread_url or "",
                                          confirm_absent=args.confirm_absent))
                return 0
            if store:
                require_catalog(scope, store)
            services = {}
            for name, factory in checks.items():
                try:
                    service = factory()
                    if name != "Slack":
                        service.check()
                    elif args.action == "check":
                        connect(service, value("RECORDS_SLACK_APP_TOKEN", "Slack 앱"), scope.slack["app_id"], RUNTIME)
                    services[name] = service
                    print(f"{name} 확인", flush=True)
                except Exception as error:
                    status = display_error(error)
                    LOG.warning("%s 확인 필요 (%s)", name, status)
                    print(f"{name} 확인 필요 · {status}", flush=True)
            if len(services) != len(checks):
                return 1
            if args.action == "serve":
                if store:
                    services["Notion"].catalog_store = store
                    services["Notion"].meeting_team = scope.slack["team_id"]
                    services["Notion"].original_history = lambda url: historical_original(scope, store, documents, url)
                worker = None if args.workspace_only else Worker(
                    scope, store, services["Slack"], git,
                    services["Sheets"], services["Codex"], services["Notion"], approvals=approvals)
                pid = RUNTIME / "worker.pid"
                pid.write_text(str(os.getpid()), encoding="ascii")
                if args.workspace_only:
                    LOG.info("Slack 공용 도구 모드 시작")
                try:
                    connect(services["Slack"], value("RECORDS_SLACK_APP_TOKEN", "Slack 앱"),
                            scope.slack["app_id"], RUNTIME, worker, workspace_only=args.workspace_only,
                            executable=services["Codex"].executable)
                finally:
                    pid.unlink(missing_ok=True)
    except Exception as error:
        LOG.warning("Worker 종료 (%s)", display_error(error))
        print(f"작업자 중단 · {display_error(error)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
