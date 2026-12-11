import unittest
from types import SimpleNamespace
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.api import ReviewIn, evaluate_acceptance, grade_deterministic, submit_human_review
from app.database import Base
from app.bootstrap_env import apply_environment_bootstrap
from app.models import (AcceptanceCriteria, AgentVersion, EvalRun, EvalSuite, Grade, GraderSpec,
                        Organization, Project, SuiteVersion, TaskCase, Trial, UseCase, User)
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

    def test_review_recalculates_acceptance_until_every_required_review_finishes(self):
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        with Session(engine) as db, db.begin():
            org = Organization(name="Review test")
            db.add(org)
            db.flush()
            reviewer = User(organization_id=org.id, email="reviewer@example.com", name="Reviewer",
                            role="SME Reviewer", password_hash="not-used")
            db.add(reviewer)
            db.flush()
            project = Project(organization_id=org.id, name="Review project", owner_id=reviewer.id)
            db.add(project)
            db.flush()
            use_case = UseCase(organization_id=org.id, project_id=project.id, title="Review case", problem="Test",
                               created_by=reviewer.id)
            db.add(use_case)
            db.flush()
            criteria = AcceptanceCriteria(use_case_id=use_case.id, version=1, created_by=reviewer.id, locked=True,
                criteria={"thresholds": [
                    {"metric": "pass_at_1", "operator": ">=", "value": 1},
                    {"metric": "ungraded_trials", "operator": "==", "value": 0},
                    {"metric": "human_review_pending", "operator": "==", "value": 0},
                ]})
            suite = EvalSuite(organization_id=org.id, project_id=project.id, use_case_id=use_case.id,
                              name="Review suite", created_by=reviewer.id)
            agent = AgentVersion(organization_id=org.id, use_case_id=use_case.id, version=1, name="Agent",
                                 provider="openai", model="test-model", instructions="test", created_by=reviewer.id)
            db.add_all([criteria, suite, agent])
            db.flush()
            suite_version = SuiteVersion(suite_id=suite.id, version=1, status="frozen", created_by=reviewer.id)
            db.add(suite_version)
            db.flush()
            case = TaskCase(suite_version_id=suite_version.id, case_key="case-1", title="Case")
            db.add(case)
            db.flush()
            run = EvalRun(organization_id=org.id, suite_version_id=suite_version.id, agent_version_id=agent.id,
                          criteria_version_id=criteria.id, requested_by=reviewer.id, status="completed",
                          summary={"trial_count": 1, "failed": 0, "completed": 1, "human_review_pending": 2})
            db.add(run)
            db.flush()
            trial = Trial(run_id=run.id, case_id=case.id, repetition=1, status="completed",
                          outcome={"passed": None, "graded": False}, metrics={"latency_ms": 100})
            db.add(trial)
            db.flush()
            specs = [GraderSpec(suite_version_id=suite_version.id, name=f"Human {i}", grader_type="human",
                                required=True, config={"pass_threshold": 0.8}) for i in range(2)]
            db.add_all(specs)
            db.flush()
            grades = [Grade(trial_id=trial.id, grader_id=spec.id, grader_name=spec.name, grader_type="human") for spec in specs]
            db.add_all(grades)
            db.flush()
            ids = (grades[0].id, grades[1].id, trial.id, run.id, reviewer.id)

        with Session(engine) as db:
            first = db.get(Grade, ids[0])
            trial = db.get(Trial, ids[2])
            run = db.get(EvalRun, ids[3])
            reviewer = db.get(User, ids[4])
            submit_human_review(first, trial, run, ReviewIn(score=0.95, explanation="Good"), db, reviewer)
            self.assertIsNone(trial.outcome["passed"])
            self.assertEqual(run.summary["human_review_pending"], 1)
            self.assertEqual(run.summary["ungraded_trials"], 1)
            self.assertFalse(run.summary["acceptance"]["passed"])

            second = db.get(Grade, ids[1])
            submit_human_review(second, trial, run, ReviewIn(score=0.9, explanation="Also good"), db, reviewer)
            self.assertTrue(trial.outcome["passed"])
            self.assertEqual(run.summary["human_review_pending"], 0)
            self.assertEqual(run.summary["ungraded_trials"], 0)
            self.assertTrue(run.summary["acceptance"]["passed"])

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
