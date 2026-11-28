"""Verify the exact review commit's regressions on a GitHub-hosted Windows runner."""

from hashlib import sha256
from pathlib import Path
from urllib.parse import urlencode

from .release_git import BRANCH, REPOSITORY, ReleaseError, checked_sha


WORKFLOW = ".github/workflows/agent-regression.yml"
# The installed release gate, not a candidate's claimed status/name, defines the test program.
WORKFLOW_DIGEST = "fd2832a3740e23ef80c8758997d96c4cdd0376f0c3e3833e4995facb0800f1ed"
SUITES = ("Common", "Agent_Builder", "Application_Writer", "Policy_Manager", "Position_Analyst",
          "Project_Coach", "Project_Lead", "Project_Manager", "Records_Coordinator")
SETUP_STEPS = ("Set up Python", "Install test dependencies", "Check out the exact review commit",
               "Verify checkout and prepare suite runner")
JOB = "Windows agent regression"


class TestPending(ReleaseError):
    """No completed result for the exact head yet. Poll again without starting another run."""


class TestFailed(ReleaseError):
    """The trusted run completed without success. A later attempt may pass for the same head."""


def _matches(run, head):
    return (run.get("head_sha") == head and run.get("event") == "push"
            and run.get("head_branch") == BRANCH and run.get("path") == WORKFLOW
            and all((run.get(key) or {}).get("full_name") == REPOSITORY
                    for key in ("repository", "head_repository")))


def _positive_id(record, key):
    value = record.get(key)
    if type(value) is not int or value <= 0:
        raise ReleaseError("GitHub Actions가 반환한 시험 실행 식별자를 확인해 주세요.")
    return value


def _passed(record):
    return record.get("status") == "completed" and record.get("conclusion") == "success"


def test_final_commit(root, repo, head):
    """Read authenticated Actions results only. Candidate code never runs on the deployment host."""
    checked_sha(head)
    if Path(root).resolve() != repo.root:
        raise ReleaseError("시험 결과를 대조할 운영 저장소가 다릅니다.")
    try:
        program = repo._run("cat-file", "blob", f"{head}:{WORKFLOW}")
    except ReleaseError:
        raise ReleaseError("PR 최종 커밋에서 등록된 Windows 회귀 시험 워크플로를 확인할 수 없습니다.") from None
    if sha256(program.replace(b"\r\n", b"\n")).hexdigest() != WORKFLOW_DIGEST:
        raise ReleaseError("PR의 시험 워크플로가 운영에 등록된 시험 절차와 다릅니다.")

    # The repository-level endpoint also works before this workflow is present on default main.
    query = urlencode({"branch": BRANCH, "event": "push", "head_sha": head, "per_page": 100})
    page = repo.actions_get(f"runs?{query}")
    candidates = [run for run in page.get("workflow_runs", []) if _matches(run, head)]
    if not candidates:
        raise TestPending("PR 최종 커밋의 GitHub Actions Windows 시험이 아직 조회되지 않습니다.")
    run = max(candidates, key=lambda item: _positive_id(item, "id"))
    run_id = _positive_id(run, "id")
    attempt = _positive_id(run, "run_attempt")
    workflow_id = _positive_id(run, "workflow_id")
    _positive_id(run, "check_suite_id")
    label = f"GitHub Actions #{run_id} (시도 {attempt})"
    if run.get("status") != "completed":
        raise TestPending(f"{label}의 Windows 시험 완료를 기다리고 있습니다.")
    if not _passed(run):
        raise TestFailed(f"{label}의 Windows 시험이 통과하지 못했습니다. 해당 실행의 시험 결과를 확인해 주세요.")

    jobs = repo.actions_get(f"runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    entries = jobs.get("jobs") or []
    if jobs.get("total_count") != 1 or len(entries) != 1:
        raise ReleaseError(f"{label}의 Windows 시험 작업을 확인할 수 없습니다.")
    job = entries[0]
    job_id = _positive_id(job, "id")
    if (job.get("name") != JOB or job.get("run_id") != run_id or job.get("head_sha") != head
            or job.get("labels") != ["windows-2025"] or not _passed(job)
            or job.get("runner_group_id") != 0 or job.get("runner_group_name") != "GitHub Actions"
            or job.get("check_run_url") != f"https://api.github.com/repos/{REPOSITORY}/check-runs/{job_id}"):
        raise ReleaseError(f"{label}의 작업·실행 환경·최종 커밋을 확인할 수 없습니다.")
    steps = job.get("steps") or []
    for name in (*SETUP_STEPS, *(f"Test {role}" for role in SUITES)):
        matching = [step for step in steps if step.get("name") == name]
        if len(matching) != 1 or not _passed(matching[0]):
            raise ReleaseError(f"{label}에서 ‘{name}’ 단계의 통과를 확인할 수 없습니다.")

    # A rerun can invalidate the successful attempt between the run list and job lookup.
    current = repo.actions_get(f"runs/{run_id}")
    if (not _matches(current, head) or current.get("id") != run_id
            or current.get("workflow_id") != workflow_id or current.get("check_suite_id") != run["check_suite_id"]):
        raise ReleaseError(f"{label}의 실행 출처를 다시 확인해 주세요.")
    if current.get("run_attempt") != attempt or current.get("status") != "completed":
        raise TestPending("같은 커밋에서 다시 시작된 GitHub Actions 시험 결과를 기다리고 있습니다.")
    if not _passed(current):
        raise TestFailed(f"{label}의 최종 시험 결과가 변경되었습니다.")
    return {"head": head, "run_id": run_id, "attempt": attempt, "suites": list(SUITES),
            "url": f"https://github.com/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}"}
