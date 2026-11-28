import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest


SPEC = importlib.util.spec_from_file_location("policy_manager", Path(__file__).resolve().parents[1] / "main.py")
manager = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manager)


class PolicyManagerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        subprocess.run(["git", "init", "-q", self.root], check=True)
        self.write(manager.POLICY, "# Worktree policy\n")
        for name in ("README.md", "OPERATIONS.md", "VERIFICATION.md", "main.py"):
            self.write(f"Agent/Test_Role/{name}", name)
        self.write(".codex/agents/test_role.toml", 'name = "test_role"')

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def scan(self):
        with manager.database(self.root) as db:
            return manager.scan(self.root, db, "test")

    def proposal(self):
        return {
            "classification": "policy_gap",
            "evidence": ["Agent/Test_Role/OPERATIONS.md conflicts with an example"],
            "reason": "Two reference paths apply to the same artifact.",
            "proposal": {key: f"example {key}" for key in manager.PROPOSAL_FIELDS},
        }

    def test_baseline_and_unchanged_scan(self):
        first = self.scan()
        self.assertTrue(first["pending"])
        self.assertEqual({case["signal"] for case in first["pending"]}, {"baseline"})
        later = self.scan()
        self.assertEqual(later["run"]["added_cases"], 0)
        self.assertEqual(later["pending"], first["pending"])

    def test_added_modified_deleted_and_invalid_names(self):
        self.scan()
        (self.root / "Agent/Test_Role/main.py").unlink()
        self.write("Agent/Test_Role/README.md", "updated")
        self.write("Agent/Test_Role/WrongFile.py", "example")
        self.write(".codex/agents/wrong.toml", 'name = "different"')
        current = self.scan()
        self.assertEqual(current["run"]["change_count"], 4)
        signals = {case["signal"] for case in current["pending"]}
        self.assertTrue({"missing_file", "python_file_name", "codex_name_mismatch", "files_changed"} <= signals)
        self.assertEqual(self.scan()["run"]["added_cases"], 0)

    def test_new_role_and_private_paths(self):
        self.write(".codex/config.example.toml", "# Shared Codex configuration example")
        self.assertIn(".codex/config.example.toml", manager.inventory(self.root))
        self.scan()
        self.write("Agent/Read_Only/README.md", "Codex documents")
        self.write("Agent/Read_Only/OPERATIONS.md", "Codex documents")
        for path in ("Project/Example/record.md", "Agent/Test_Role/.runtime/state.json",
                     "Agent/Test_Role/.venv/private.py", "Agent/Test_Role/settings.toml",
                     "Agent/Test_Role/credentials.json", "Agent/Test_Role/tests/fixtures/raw.md",
                     ".codex/config.toml", manager.AUDIT):
            self.write(path, "excluded")
        self.assertNotIn("Agent/Test_Role/settings.toml", manager.inventory(self.root))
        scan = self.scan()
        changes = [case for case in scan["pending"] if case["signal"] != "baseline"]
        self.assertEqual(scan["run"]["change_count"], 2)
        self.assertEqual([(case["scope"], case["signal"]) for case in changes], [("Read_Only", "files_changed")])

    def test_exception_decision_is_retained_until_new_evidence(self):
        (self.root / "Agent/Test_Role/main.py").unlink()
        self.write("Agent/Test_Role/library.py", "shared API")
        missing = next(case for case in self.scan()["pending"] if case["signal"] == "missing_file")
        with manager.database(self.root) as db:
            manager.review_case(db, missing["id"], {"classification": "justified_exception",
                                                  "evidence": ["Agent/Test_Role/OPERATIONS.md"], "reason": "Library"})
            manager.decide(db, missing["id"], "accepted", "Test decision")
        later = self.scan()
        self.assertEqual(later["run"]["added_cases"], 0)
        self.assertEqual(later["prior_decisions"][0]["decision"], "accepted")
        self.assertNotIn(missing["id"], {case["id"] for case in later["pending"]})
        self.write("Agent/Test_Role/OPERATIONS.md", "Now has a CLI")
        findings = [case for case in self.scan()["pending"] if case["signal"] == "missing_file"]
        self.assertEqual(len(findings), 1)
        self.assertNotEqual(findings[0]["id"], missing["id"])

    def test_gap_requires_proposal_and_cannot_publish_without_scope(self):
        case = self.scan()["pending"][0]["id"]
        with manager.database(self.root) as db:
            with self.assertRaises(ValueError):
                manager.review_case(db, case, {"classification": "policy_gap", "evidence": ["a"], "reason": "Conflict"})
            manager.review_case(db, case, self.proposal())
            with self.assertRaises(ValueError):
                manager.publish_guidance(self.root, db, case, "wrong")
        self.assertEqual((self.root / manager.POLICY).read_text(encoding="utf-8"), "# Worktree policy\n")

    def test_publish_is_version_checked_atomic_and_idempotent(self):
        case = self.scan()["pending"][0]["id"]
        policy = self.root / manager.POLICY
        expected = manager.digest(policy.read_bytes())
        with manager.database(self.root) as db:
            manager.review_case(db, case, {**self.proposal(), "publication": "nonbinding_guidance"})
            with self.assertRaises(ValueError):
                manager.publish_guidance(self.root, db, case, "wrong")
            self.assertEqual(manager.publish_guidance(self.root, db, case, expected)["published"], case)
            self.assertEqual(manager.publish_guidance(self.root, db, case, expected)["already_published"], case)
        self.assertEqual(policy.read_text(encoding="utf-8").count("example rule"), 1)
        self.assertEqual(self.scan()["run"]["change_count"], 0)

    def test_publish_recognizes_marker_from_before_rename(self):
        case = self.scan()["pending"][0]["id"]
        policy = self.write(manager.POLICY, f"# Worktree policy\n\n<!-- Project_Policy_Manager {case} -->\n")
        original = policy.read_bytes()
        with manager.database(self.root) as db:
            manager.review_case(db, case, {**self.proposal(), "publication": "nonbinding_guidance"})
            self.assertEqual(manager.publish_guidance(self.root, db, case, manager.digest(original))["already_published"], case)
        self.assertEqual(policy.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
