"""Discover a review PR from the existing Project_Lead receiver."""

import argparse
import logging
from pathlib import Path

from Agent.Common.slack_settings import read_slack_settings
from Agent.Position_Analyst.slack_runtime import single_instance
from .release_approvals import ApprovalPending, check_recorded
from .release_git import ReleaseError, ReleaseGit, ReleaseUnavailable
from .release_queue import ReleaseQueue
from .release_tests import TestPending, test_final_commit


ROLE = Path(__file__).resolve().parent
ROOT = ROLE.parents[1]
QUEUE = ROLE / ".runtime/releases.sqlite3"


def discover(root, repo, queue, scope):
    candidate = repo.open_review_pr()
    if not candidate:
        return "no_open_pr"
    number, info = candidate
    if info["merged"]:
        return "waiting_for_github"
    # Only fetch objects from the fixed private origin. No code from the PR is
    # executed in the Slack process or on the production Windows account.
    repo._fetch(review=True)
    try:
        check_recorded(root, repo, info["base"], info["head"])
    except ApprovalPending:
        return "waiting_for_records"
    except ReleaseUnavailable:
        return "waiting_for_connection"
    except ReleaseError as error:
        queue.report_hold(scope, number, info, "records", str(error))
        return "records_blocked"
    try:
        test_final_commit(root, repo, info["head"])
    except (TestPending, ReleaseUnavailable):
        return "waiting_for_tests"
    except ReleaseError as error:
        queue.report_hold(scope, number, info, "tests", str(error))
        return "tests_blocked"
    if info.get("mergeable_state") not in ("clean", "has_hooks"):
        return "waiting_for_github"
    try:
        repo.tested_tree(info["head"], info["base"])
    except ReleaseUnavailable:
        return "waiting_for_connection"
    except ReleaseError as error:
        queue.report_hold(scope, number, info, "preflight", str(error))
        return "preflight_blocked"
    return "queued" if queue.enqueue_auto(scope, number, info) else "already_queued"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--discover", action="store_true", required=True)
    parser.parse_args()
    try:
        with single_instance(QUEUE.with_name("release-discovery.lock")):
            scope = read_slack_settings(ROLE)
            if scope.get("channel_name") != "project-lead" or not scope.get("team_id"):
                raise ReleaseError("Project_Lead의 운영 결과 채널과 워크스페이스를 확인해 주세요.")
            discover(ROOT, ReleaseGit(ROOT), ReleaseQueue(QUEUE), scope)
    except ValueError:
        return 1
    except ReleaseError as error:
        logging.warning("자동 배포 조회 보류: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
