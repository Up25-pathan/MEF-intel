import unittest
from types import SimpleNamespace

from app.api import evaluate_acceptance, grade_deterministic
from app.runner import allowed_tools, fixture_read


class WorkbenchLogicTests(unittest.TestCase):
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
