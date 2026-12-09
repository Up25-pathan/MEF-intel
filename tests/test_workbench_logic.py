import unittest
from types import SimpleNamespace
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.api import evaluate_acceptance, grade_deterministic
from app.database import Base
from app.bootstrap_env import apply_environment_bootstrap
from app.models import Organization, User
from app.runner import allowed_tools, fixture_read
from app.security import verify_password


class WorkbenchLogicTests(unittest.TestCase):
    def test_environment_bootstrap_creates_accounts_once(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        env = {
            "SINAMONT_BOOTSTRAP_ID": "test-setup-v1",
            "SINAMONT_BOOTSTRAP_ORG": "SINAMONT org",
            "SINAMONT_BOOTSTRAP_ADMIN_EMAIL": "umar@sinamont.com",
            "SINAMONT_BOOTSTRAP_ADMIN_NAME": "Umar",
            "SINAMONT_BOOTSTRAP_ADMIN_PASSWORD": "Admin-password-123!",
            "SINAMONT_BOOTSTRAP_SECOND_EMAIL": "khalid@sinamont.com",
            "SINAMONT_BOOTSTRAP_SECOND_NAME": "Khalid",
            "SINAMONT_BOOTSTRAP_SECOND_ROLE": "SME Reviewer",
            "SINAMONT_BOOTSTRAP_SECOND_PASSWORD": "Reviewer-password-123!",
        }
        with Session(engine) as db, db.begin():
            self.assertTrue(apply_environment_bootstrap(db, env))
        with Session(engine) as db:
            org = db.scalar(select(Organization).where(Organization.name == "SINAMONT org"))
            umar = db.scalar(select(User).where(User.email == "umar@sinamont.com"))
            khalid = db.scalar(select(User).where(User.email == "khalid@sinamont.com"))
            self.assertIsNotNone(org)
            self.assertEqual(umar.organization_id, org.id)
            self.assertEqual(umar.role, "Administrator")
            self.assertTrue(verify_password(env["SINAMONT_BOOTSTRAP_ADMIN_PASSWORD"], umar.password_hash))
            self.assertEqual(khalid.role, "SME Reviewer")
            self.assertTrue(verify_password(env["SINAMONT_BOOTSTRAP_SECOND_PASSWORD"], khalid.password_hash))
            env["SINAMONT_BOOTSTRAP_ADMIN_PASSWORD"] = "A-different-password-123!"
            self.assertFalse(apply_environment_bootstrap(db, env))
            self.assertTrue(verify_password("Admin-password-123!", umar.password_hash))

    def test_environment_bootstrap_requires_explicit_reset_for_existing_account(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        env = {
            "SINAMONT_BOOTSTRAP_ID": "test-reset-v1",
            "SINAMONT_BOOTSTRAP_ORG": "SINAMONT org",
            "SINAMONT_BOOTSTRAP_ADMIN_EMAIL": "umar@sinamont.com",
            "SINAMONT_BOOTSTRAP_ADMIN_NAME": "Umar",
            "SINAMONT_BOOTSTRAP_ADMIN_PASSWORD": "New-password-123!",
            "SINAMONT_BOOTSTRAP_RESET_EXISTING": "true",
        }
        with Session(engine) as db, db.begin():
            org = Organization(name="SINAMONT org")
            db.add(org)
            db.flush()
            db.add(User(organization_id=org.id, email="umar@sinamont.com", name="Umar", role="Viewer",
                        password_hash="old-hash", active=False))
        with Session(engine) as db, db.begin():
            self.assertTrue(apply_environment_bootstrap(db, env))
        with Session(engine) as db:
            umar = db.scalar(select(User).where(User.email == "umar@sinamont.com"))
            self.assertEqual(umar.role, "Administrator")
            self.assertTrue(umar.active)
            self.assertTrue(verify_password("New-password-123!", umar.password_hash))

    def test_deterministic_nested_equality(self):
        grader = SimpleNamespace(config={"path": "result.status", "operator": "equals", "expected": "ok"})
        score, explanation = grade_deterministic(grader, {"result": {"status": "ok"}}, [])
        self.assertEqual(score, 1.0)
        self.assertIn("passed", explanation)

    def test_tool_grader_uses_recorded_fixture_tool_calls(self):
        grader = SimpleNamespace(config={"operator": "tool_called", "tool": "policy_lookup"})
        events = [SimpleNamespace(event_type="tool_call", payload={"name": "policy_lookup"})]
        self.assertEqual(grade_deterministic(grader, {}, events)[0], 1.0)

    def test_acceptance_thresholds_are_explicit(self):
        criteria = {"thresholds": [{"metric": "pass_at_1", "operator": ">=", "value": 0.9}]}
        self.assertTrue(evaluate_acceptance(criteria, {"pass_at_1": 0.95})["passed"])
        failed = evaluate_acceptance(criteria, {"pass_at_1": 0.8})
        self.assertFalse(failed["passed"])
        self.assertFalse(evaluate_acceptance(criteria, {})["passed"])

    def test_fixture_tool_reads_only_case_local_data(self):
        self.assertEqual(fixture_read({"policies": {"leave": {"days": 20}}}, "policies", {"path": "leave.days"}), 20)
        with self.assertRaises(ValueError):
            fixture_read({}, "policies", {})

    def test_non_fixture_tools_are_rejected(self):
        agent = SimpleNamespace(tools=[{"name": "write_record", "mode": "write"}])
        case = SimpleNamespace(tool_fixtures={"write_record": {}})
        with self.assertRaises(ValueError):
            allowed_tools(agent, case)


if __name__ == "__main__":
    unittest.main()
