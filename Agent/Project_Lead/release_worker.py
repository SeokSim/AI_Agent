"""Apply a verified release from the Lead inbox outside the Slack worker's lifetime."""

import argparse
import html
import re
from pathlib import Path

from Agent.Position_Analyst.slack_runtime import single_instance
from Agent.Records_Coordinator.git_records import GitError
from Agent.Records_Coordinator.contracts import Review
from .release_git import ReleaseError, ReleaseGit, ReleaseUnavailable
from .release_queue import ReleaseQueue
from . import release_windows
from .release_approvals import ApprovalPending, check_recorded
from .release_tests import TestFailed, TestPending, test_final_commit


REPO = Path(__file__).resolve().parents[2]
QUEUE = Path(__file__).resolve().parent / ".runtime" / "releases.sqlite3"


def apply_request(queue, event_id, repo, windows, root):
    request = queue.get(event_id)
    if not request or request["state"] != "running":
        return
    number = request["pr"]
    progress = request["progress"]
    automatic = progress.get("automatic") is True

    def save(**fields):
        progress.update(fields)
        queue.checkpoint(event_id, progress)

    def result():
        workers = progress["workers"]
        verified = ", ".join(row["role"] for row in workers)
        return (f"*[운영 반영 완료] PR #{number}*\n"
                f"• *최종 커밋 시험 :* `{progress['head'][:12]}` · "
                f"<{progress['test']['url']}|Windows 시험 {len(progress['test']['suites'])}개 묶음 통과>\n"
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
                    and prior.get("test") and (info["merged"] or prior.get("base") == info["base"])):
                progress.update(prior)
                progress["automatic"] = automatic

        if not info["merged"]:
            step = "병합 전 확인"
            if info["base"] != progress["base"]:
                raise ReleaseError("접수 후 main이 변경됐습니다. 최신 기준으로 요청해 주세요.")
            if info.get("mergeable_state") not in ("clean", "has_hooks"):
                raise TestPending("GitHub의 필수 검토와 병합 가능 상태를 기다립니다.")
            tree = repo.tested_tree(progress["head"], progress["base"])
            step = "변경 기록·최종 커밋 시험 확인"
            check_recorded(root, repo, progress["base"], progress["head"])
            receipt = test_final_commit(root, repo, progress["head"])
            if receipt["head"] != progress["head"]:
                raise ReleaseError("시험 결과와 PR 최종 커밋이 다릅니다.")
            save(test=receipt, tree=tree)
        elif not progress.get("merge_intent") or not progress.get("test") or not progress.get("tree"):
            raise ReleaseError("병합 전 이 작업이 확인한 시험·승인 기록을 찾을 수 없습니다.")
        if "windows" not in progress:
            step = "운영 설정·프로세스 확인"
            save(windows=windows.capture(root))
        step = "원격 병합 확인"
        if not info["merged"]:
            # Windows inspection can take time. Recheck the remote and the latest
            # Actions attempt immediately before submitting the SHA-bound merge.
            latest = repo.inspect(number)
            if (latest["merged"] or latest["head"] != progress["head"] or latest["base"] != progress["base"]
                    or latest.get("mergeable_state") not in ("clean", "has_hooks")):
                raise ReleaseError("시험 후 PR 또는 main의 병합 상태가 바뀌었습니다.")
            check_recorded(root, repo, progress["base"], progress["head"])
            if test_final_commit(root, repo, progress["head"]) != progress["test"]:
                raise TestPending("시험 실행이 교체되었습니다. 최신 시험 결과를 다시 확인합니다.")
            save(merge_intent=True)
        sha = info["merge_sha"] if info["merged"] else repo.merge(number, progress["head"])
        if progress.get("merge_sha", sha) != sha:
            raise ReleaseError("이미 기록한 병합 커밋과 원격 결과가 다릅니다.")
        save(merge_sha=sha)
        step = "로컬 main 반영"
        repo.verify_merge_tree(sha, progress["base"], progress["head"], progress["tree"])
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
        if automatic:
            if isinstance(error, TestFailed):
                audience = {f"{key}_id": request[key] for key in ("team", "app", "channel", "user")}
                queue.report_hold(audience, number, {**progress, "merged": False}, "tests", str(error))
                if queue.defer(event_id, pending=True):
                    return
            if isinstance(error, (ApprovalPending, TestPending)) and queue.defer(event_id, pending=True):
                return
            if isinstance(error, ReleaseUnavailable) and queue.defer(event_id):
                return
        followup = ("검토 브랜치와 GitHub 시험 상태는 리드가 계속 확인합니다." if automatic else
                    "원인을 해소한 뒤 같은 PR의 운영 반영을 요청하면 저장된 단계를 대조합니다.")
        queue.finish(event_id, f"*[운영 반영 보류] PR #{number}*\n• *단계 :* {step}\n"
                     f"• *사유 :* {reason}\n• *확인된 단계 :* {', '.join(completed) or '접수'}\n"
                     + followup)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"(?:Ev[A-Za-z0-9]+|Auto[0-9a-f]{32})", args.request):
        parser.error("등록된 운영 반영 요청 ID가 필요합니다.")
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
