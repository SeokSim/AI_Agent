"""Apply a verified release from the Lead inbox outside the Slack worker's lifetime."""

import argparse
import html
import re
from pathlib import Path

from Agent.Position_Analyst.slack_runtime import single_instance
from Agent.Records_Coordinator.git_records import GitError
from Agent.Records_Coordinator.contracts import Review
from .release_git import ReleaseError, ReleaseGit
from .release_queue import ReleaseQueue
from . import release_windows


REPO = Path(__file__).resolve().parents[2]
QUEUE = Path(__file__).resolve().parent / ".runtime" / "releases.sqlite3"


def apply_request(queue, event_id, repo, windows, root):
    request = queue.get(event_id)
    if not request or request["state"] != "running":
        return
    number = request["pr"]
    progress = request["progress"]

    def save(**fields):
        progress.update(fields)
        queue.checkpoint(event_id, progress)

    def result():
        workers = progress["workers"]
        verified = ", ".join(row["role"] for row in workers)
        return (f"*[운영 반영 완료] PR #{number}*\n"
                f"• *원격 main · 로컬 main :* `{progress['merge_sha'][:12]}` (일치)\n"
                f"• *Windows :* {len(workers)}개 역할 재시작, 역할별 작업자 1개와 새 Slack 연결 로그 확인\n"
                f"    {verified}\n"
                f"• *설정 :* 배포 전후 운영 설정과 인증 파일의 지문 일치\n"
                f"• *자료 :* <https://github.com/SeokSim/AI_Agent/pull/{number}|PR #{number}>")

    step = "PR 조회"
    try:
        info = repo.inspect(number)
        if not progress.get("pinned_at_receipt") or not progress.get("head") or not progress.get("base"):
            raise ReleaseError("접수 당시 검토 버전을 확인할 수 없습니다. 같은 PR의 운영 반영을 다시 요청해 주세요.")
        if progress["head"] != info["head"]:
            raise ReleaseError("접수 후 PR 커밋이 바뀌었습니다. 새 버전으로 요청해 주세요.")
        if not progress.get("windows"):
            prior = queue.previous(number, event_id) or {}
            if (prior.get("head") == info["head"] and prior.get("verified") and info["merged"]
                    and info["merge_sha"] == prior.get("merge_sha")):
                save(**prior)
                queue.finish(event_id, f"*[이미 운영 반영 완료] PR #{number}*\n"
                             f"같은 버전은 앞선 요청에서 `{prior['merge_sha'][:12]}`로 반영하고 "
                             f"{len(prior['workers'])}개 역할의 재연결을 확인했습니다.")
                return
            if (prior.get("head") == info["head"] and prior.get("windows")
                    and (info["merged"] or prior.get("base") == info["base"])):
                progress.update(prior)

        if not info["merged"]:
            step = "병합 전 확인"
            if info["base"] != progress["base"]:
                raise ReleaseError("접수 후 main이 변경됐습니다. 최신 기준으로 요청해 주세요.")
            repo.preflight(progress["head"], progress["base"])
        if "windows" not in progress:
            step = "운영 설정·프로세스 확인"
            save(windows=windows.capture(root))
        step = "원격 병합 확인"
        sha = info["merge_sha"] if info["merged"] else repo.merge(number, progress["head"])
        if progress.get("merge_sha", sha) != sha:
            raise ReleaseError("이미 기록한 병합 커밋과 원격 결과가 다릅니다.")
        save(merge_sha=sha)
        step = "로컬 main 반영"
        if repo.sync(sha, progress["head"]) != sha:
            raise ReleaseError("원격 main과 로컬 main이 일치하지 않습니다.")
        save(local=sha)
        if not progress.get("verified"):
            step = "Windows 재시작·Slack 연결 확인"
            workers = windows.restart_verify(root, progress["windows"], lambda state: save(windows=state))
            if (len(workers) != 8 or len({row["role"] for row in workers}) != 8
                    or any(row["workers"] != 1 or row["connected"] is not True for row in workers)):
                raise ReleaseError("8개 역할의 단일 실행과 재연결 결과를 확인해 주세요.")
            save(workers=workers)
        step = "완료 직전 원격·로컬 재확인"
        if repo.verify(sha, progress["head"]) != sha:
            raise ReleaseError("봇 재시작 후 원격 main과 로컬 main이 일치하지 않습니다.")
        save(verified=True)
        queue.finish(event_id, result())
    except Exception as error:
        # Only operator-safe exception types may reach the Slack thread.
        known = (ReleaseError, GitError, Review, windows.ReleaseWindowsError)
        reason = html.escape(str(error), quote=False) if isinstance(error, known) else "운영 반영 작업자의 실행 상태를 확인해 주세요."
        completed = []
        if progress.get("merge_sha"):
            completed.append(f"원격 병합 `{progress['merge_sha'][:12]}`")
        if progress.get("local"):
            completed.append("로컬 커밋 일치")
        queue.finish(event_id, f"*[운영 반영 보류] PR #{number}*\n• *단계 :* {step}\n"
                     f"• *사유 :* {reason}\n• *확인된 단계 :* {', '.join(completed) or '접수'}\n"
                     "원인을 해소한 뒤 같은 PR의 운영 반영을 다시 요청하면 저장된 단계를 대조합니다.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"Ev[A-Za-z0-9]+", args.request):
        parser.error("Slack 이벤트 ID가 필요합니다.")
    queue = ReleaseQueue(QUEUE)
    try:
        with single_instance(QUEUE.with_suffix(".lock")):
            apply_request(queue, args.request, ReleaseGit(REPO), release_windows, REPO)
    except ValueError:
        # The inbox will check the lease again if a different release is still running.
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
