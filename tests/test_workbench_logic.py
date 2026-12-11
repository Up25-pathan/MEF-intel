import unittest
from types import SimpleNamespace
from unittest.mock import patch
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.api import (ReviewIn, build_readiness_gaps, compare_runs, evaluate_acceptance,
                     grade_deterministic, submit_human_review)
from app.database import Base
from app.bootstrap_env import apply_environment_bootstrap
from app.models import (AcceptanceCriteria, AgentVersion, EvalRun, EvalSuite, Grade, GraderSpec,
                        Organization, Project, SuiteVersion, TaskCase, Trial, UseCase, User)
from app.runner import allowed_tools, fixture_read, provider_call
from app.security import verify_password


class WorkbenchLogicTests(unittest.TestCase):
    def test_build_readiness_requires_technical_commercial_and_delivery_evidence(self):
        evidence = {
            "business_owner": "Operations lead", "current_workflow": "Current process", "target_outcome": "Reduce cycle time",
            "systems_and_data": "ERP test access", "permissions_and_security": "Read-only, security owner assigned",
            "evaluation_plan": "Reviewed 30 case set", "technical_fit": {key: "yes" for key in
                ("orchestration", "judgment", "steerability", "verifiable_output", "clear_task")},
            "commercial_case": {key: "documented" for key in
                ("business_value", "volume_frequency", "error_tolerance", "compensating_controls", "durability")},
            "delivery_readiness": {key: "confirmed" for key in
                ("process_knowledge", "data_access", "people", "security_review")},
        }
        self.assertEqual(build_readiness_gaps(evidence), [])
        del evidence["commercial_case"]["volume_frequency"]
        evidence["technical_fit"]["judgment"] = "maybe"
        gaps = build_readiness_gaps(evidence)
        self.assertIn("commercial_case.volume_frequency", gaps)
        self.assertIn("technical_fit.judgment", gaps)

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

    def test_run_comparison_requires_same_org_and_same_suite(self):
        from fastapi import HTTPException

        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        with Session(engine) as db, db.begin():
            org = Organization(name="Compare test")
            db.add(org)
            db.flush()
            user = User(organization_id=org.id, email="user@example.com", name="User", role="FDE Engineer", password_hash="x")
            db.add(user)
            db.flush()
            project = Project(organization_id=org.id, name="Project", owner_id=user.id)
            db.add(project)
            db.flush()
            use_case = UseCase(organization_id=org.id, project_id=project.id, title="Use case", problem="Test", created_by=user.id)
            db.add(use_case)
            db.flush()
            suite = EvalSuite(organization_id=org.id, project_id=project.id, use_case_id=use_case.id, name="Suite", created_by=user.id)
            other_suite = EvalSuite(organization_id=org.id, project_id=project.id, use_case_id=use_case.id, name="Other suite", created_by=user.id)
            db.add_all([suite, other_suite])
            db.flush()
            suite_version = SuiteVersion(suite_id=suite.id, version=1, status="frozen", created_by=user.id)
            other_version = SuiteVersion(suite_id=other_suite.id, version=1, status="frozen", created_by=user.id)
            db.add_all([suite_version, other_version])
            db.flush()
            agents = [AgentVersion(organization_id=org.id, use_case_id=use_case.id, version=i, name=f"Agent {i}",
                       provider="openai", model=f"model-{i}", instructions="test", created_by=user.id) for i in (1, 2)]
            db.add_all(agents)
            db.flush()
            case = TaskCase(suite_version_id=suite_version.id, case_key="case-1", title="Case")
            db.add(case)
            db.flush()
            runs = [EvalRun(organization_id=org.id, suite_version_id=suite_version.id, agent_version_id=agent.id,
                    requested_by=user.id, status="completed", summary={"pass_at_1": i - 1}) for i, agent in enumerate(agents, start=1)]
            db.add_all(runs)
            db.flush()
            db.add_all([
                Trial(run_id=runs[0].id, case_id=case.id, repetition=1, status="completed", outcome={"passed": False}, metrics={"latency_ms": 300}),
                Trial(run_id=runs[1].id, case_id=case.id, repetition=1, status="completed", outcome={"passed": True}, metrics={"latency_ms": 200}),
            ])
            other_run = EvalRun(organization_id=org.id, suite_version_id=other_version.id, agent_version_id=agents[0].id,
                                requested_by=user.id, status="completed", summary={})
            db.add(other_run)
            db.flush()
            ids = [r.id for r in runs]
            different_suite_id = other_run.id
            user_id = user.id
            other_user = User(organization_id="another-org", email="other@example.com", name="Other", role="Viewer", password_hash="x")
            db.add(other_user)
            db.flush()
            other_user_id = other_user.id

        with Session(engine) as db:
            result = compare_runs(ids, db, db.get(User, user_id))
            self.assertEqual([run["id"] for run in result["runs"]], ids)
            self.assertEqual(result["cases"][0]["runs"][0]["pass_rate"], 0)
            self.assertEqual(result["cases"][0]["runs"][1]["pass_rate"], 1)
            with self.assertRaises(HTTPException) as mismatch:
                compare_runs([ids[0], different_suite_id], db, db.get(User, user_id))
            self.assertEqual(mismatch.exception.status_code, 409)
            with self.assertRaises(HTTPException) as hidden:
                compare_runs(ids, db, db.get(User, other_user_id))
            self.assertEqual(hidden.exception.status_code, 404)

    def test_openai_tool_run_counts_each_response_usage_once(self):
        first = SimpleNamespace(
            id="response-1",
            usage=SimpleNamespace(input_tokens=10, output_tokens=2),
            output=[SimpleNamespace(type="function_call", name="policy_lookup", arguments='{"path":"leave.days"}', call_id="call-1")],
        )
        final = SimpleNamespace(
            id="response-2",
            usage=SimpleNamespace(input_tokens=5, output_tokens=3),
            output=[],
            output_text='{"answer":20}',
        )
        responses = iter([first, final])
        mock_client = SimpleNamespace(responses=SimpleNamespace(create=lambda **_: next(responses)))
        agent = SimpleNamespace(
            provider="openai", model="test-model", instructions="Use the available policy tool.",
            settings={}, tools=[{"name": "policy_lookup", "mode": "fixture_read"}],
        )
        case = SimpleNamespace(task_input={"question": "How many days?"}, tool_fixtures={"policy_lookup": {"leave": {"days": 20}}})
        events = []
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}), patch.dict("sys.modules", {"openai": SimpleNamespace(OpenAI=lambda: mock_client)}):
            output, metrics = provider_call(agent, case, lambda kind, payload: events.append((kind, payload)))
        self.assertEqual(output, {"answer": 20})
        self.assertEqual(metrics["input_tokens"], 15)
        self.assertEqual(metrics["output_tokens"], 5)
        self.assertEqual([kind for kind, _ in events], ["tool_call", "tool_result"])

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
