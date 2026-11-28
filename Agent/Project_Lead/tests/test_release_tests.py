from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import unittest
from unittest.mock import Mock

from Agent.Project_Lead import release_tests as gate
from Agent.Project_Lead.release_git import BRANCH, REPOSITORY, ReleaseError


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parents[3]
        self.head = "b" * 40
        self.workflow = (self.root / gate.WORKFLOW).read_bytes().replace(b"\r\n", b"\n")
        self.repo = Mock(root=self.root)
        self.repo._run.return_value = self.workflow
        self.run = {"id": 12, "run_attempt": 2, "workflow_id": 77, "check_suite_id": 55,
                    "repository": {"full_name": REPOSITORY}, "head_repository": {"full_name": REPOSITORY},
                    "head_branch": BRANCH, "head_sha": self.head, "event": "push", "path": gate.WORKFLOW,
                    "status": "completed", "conclusion": "success"}
        names = [*gate.SETUP_STEPS, *(f"Test {role}" for role in gate.SUITES)]
        self.job = {"id": 99, "run_id": 12, "head_sha": self.head, "name": gate.JOB,
                    "labels": ["windows-2025"], "status": "completed", "conclusion": "success",
                    "runner_group_id": 0, "runner_group_name": "GitHub Actions",
                    "check_run_url": f"https://api.github.com/repos/{REPOSITORY}/check-runs/99",
                    "steps": [{"name": name, "status": "completed", "conclusion": "success"} for name in names]}

    def verify(self, *, runs=None, latest=None):
        def api(path):
            if path.startswith("runs?"):
                self.assertIn("branch=codex%2Frecords-review", path)
                self.assertIn("head_sha=" + self.head, path)
                return {"workflow_runs": runs if runs is not None else [self.run]}
            if path == "runs/12/attempts/2/jobs?per_page=100":
                return {"total_count": 1, "jobs": [self.job]}
            self.assertEqual(path, "runs/12")
            return self.run if latest is None else latest
        self.repo.actions_get.side_effect = api
        return gate.test_final_commit(self.root, self.repo, self.head)

    def test_exact_job_and_all_real_suites(self):
        result = self.verify()
        self.assertEqual(result["head"], self.head)
        self.assertEqual((12, 2), (result["run_id"], result["attempt"]))
        self.assertEqual(9, len(set(result["suites"])))
        self.repo._run.assert_called_once_with("cat-file", "blob", f"{self.head}:{gate.WORKFLOW}")
        self.assertTrue(result["url"].endswith("/runs/12/attempts/2"))

    def test_workflow_digest_and_fixed_role_commands_match_the_installed_gate(self):
        self.assertEqual(gate.WORKFLOW_DIGEST, sha256(self.workflow).hexdigest())
        for role in gate.SUITES:
            entry = f'- name: Test {role}\n        run: python -I -X utf8 "$env:RUNNER_TEMP/regression_suite.py" {role}\n'
            self.assertEqual(self.workflow.decode().count(entry), 1)
        self.assertIn(b"persist-credentials: false", self.workflow)
        self.repo._run.return_value = self.workflow.replace(b"\n", b"\r\n")
        self.assertEqual(self.head, self.verify()["head"])

    def test_stale_status_other_workflow_branch_origin_or_event_cannot_pass(self):
        for field, value in (("path", "other.yml"), ("head_branch", "main"), ("head_sha", "e" * 40),
                             ("head_repository", {"full_name": "another/repo"}), ("event", "pull_request")):
            with self.subTest(field=field), self.assertRaises(gate.TestPending):
                self.verify(runs=[dict(self.run, **{field: value})])

    def test_changed_workflow_or_incomplete_steps_cannot_pass(self):
        self.repo._run.return_value += b"# modified\n"
        with self.assertRaisesRegex(ReleaseError, "워크플로"):
            self.verify()
        self.repo.actions_get.assert_not_called()
        self.repo._run.return_value = self.workflow
        step = self.job["steps"].pop()
        with self.assertRaisesRegex(ReleaseError, "Records_Coordinator"):
            self.verify()
        self.job["steps"].append(dict(step, conclusion="skipped"))
        with self.assertRaisesRegex(ReleaseError, "Records_Coordinator"):
            self.verify()

    def test_self_hosted_runner_and_job_for_a_different_head_are_rejected(self):
        original = deepcopy(self.job)
        for changes in ({"labels": ["self-hosted"]}, {"runner_group_id": 4}, {"head_sha": "e" * 40},
                        {"check_run_url": "https://other.test/99"}):
            self.job = dict(original, **changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ReleaseError, "실행 환경"):
                self.verify()

    def test_latest_attempt_and_latest_matching_run_take_precedence(self):
        pending = dict(self.run, id=13, status="in_progress", conclusion=None)
        with self.assertRaises(gate.TestPending):
            self.verify(runs=[pending, self.run])
        with self.assertRaises(gate.TestPending):
            self.verify(latest=dict(self.run, run_attempt=3))
        with self.assertRaisesRegex(gate.TestFailed, "통과하지"):
            self.verify(runs=[dict(self.run, conclusion="failure")])
