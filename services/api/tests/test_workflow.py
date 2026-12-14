import asyncio
import tempfile
import unittest

from pathlib import Path

from app.workflow import (
    WorkflowStore,
    WorkflowExecutor,
    WorkflowValidationError,
    validate_plan,
    topological_order,
)


class FakeRegistry:

    def schemas(self):

        return [
            {"function": {"name": "calculator_calculate"}},
            {"function": {"name": "echo_value"}},
            {"function": {"name": "needs_approval"}},
        ]

    async def execute(self, name, arguments):

        if name == "calculator_calculate":
            return {
                "ok": True,
                "tool": name,
                "result": {"value": 437}
            }

        if name == "echo_value":
            return {
                "ok": True,
                "tool": name,
                "result": {"echo": arguments["value"]}
            }

        if name == "needs_approval":
            return {
                "ok": False,
                "approval_required": True,
                "approval_id": "approval-test-1",
                "tool": name
            }

        return {"ok": False, "error": "Unknown tool"}


class WorkflowTests(unittest.TestCase):

    def setUp(self):

        self.temp = tempfile.TemporaryDirectory()

        self.store = WorkflowStore(
            str(Path(self.temp.name) / "test.sqlite3")
        )

        self.registry = FakeRegistry()

    def tearDown(self):
        self.temp.cleanup()

    def basic_plan(self):

        return {
            "goal": "Calculate and return a result.",
            "steps": [
                {
                    "id": "calculate",
                    "tool": "calculator_calculate",
                    "arguments": {"expression": "23 * 19"},
                    "depends_on": []
                },
                {
                    "id": "echo",
                    "tool": "echo_value",
                    "arguments": {
                        "value": {
                            "$ref": "calculate.result.value"
                        }
                    },
                    "depends_on": ["calculate"]
                }
            ]
        }

    def test_plan_validation(self):

        plan = validate_plan(
            self.basic_plan(),
            allowed_tools={
                "calculator_calculate", "echo_value"
            }
        )

        self.assertEqual(len(plan["steps"]), 2)

    def test_dependency_order(self):

        plan = self.basic_plan()

        ordered = topological_order(plan["steps"])

        self.assertEqual(
            [x["id"] for x in ordered],
            ["calculate", "echo"]
        )

    def test_unknown_tool_rejected(self):

        with self.assertRaises(WorkflowValidationError):

            validate_plan(
                self.basic_plan(),
                allowed_tools={"echo_value"}
            )

    def test_cycle_rejected(self):

        plan = {
            "goal": "Test cycle",
            "steps": [
                {
                    "id": "a",
                    "tool": "echo_value",
                    "arguments": {"value": 1},
                    "depends_on": ["b"]
                },
                {
                    "id": "b",
                    "tool": "echo_value",
                    "arguments": {"value": 2},
                    "depends_on": ["a"]
                }
            ]
        }

        with self.assertRaises(WorkflowValidationError):
            validate_plan(plan)

    def test_undeclared_reference_rejected(self):

        plan = self.basic_plan()
        plan["steps"][1]["depends_on"] = []

        with self.assertRaises(WorkflowValidationError):
            validate_plan(plan)

    def test_executor_resolves_dependencies(self):

        executor = WorkflowExecutor(
            self.registry,
            self.store
        )

        result = asyncio.run(
            executor.execute(self.basic_plan())
        )

        self.assertEqual(result["status"], "completed")

        self.assertEqual(
            result["steps"][0]["status"],
            "succeeded"
        )

        self.assertEqual(
            result["steps"][1]["result"]["result"]["echo"],
            437
        )

    def test_approval_pauses_workflow(self):

        plan = {
            "goal": "Approval test",
            "steps": [
                {
                    "id": "approval",
                    "tool": "needs_approval",
                    "arguments": {},
                    "depends_on": []
                }
            ]
        }

        executor = WorkflowExecutor(
            self.registry,
            self.store
        )

        result = asyncio.run(executor.execute(plan))

        self.assertEqual(
            result["status"],
            "waiting_approval"
        )

        self.assertEqual(
            result["steps"][0]["status"],
            "waiting_approval"
        )

        self.assertEqual(
            result["steps"][0]["approval_id"],
            "approval-test-1"
        )

    def test_interrupted_workflow_recovery(self):

        plan = {
            "goal": "Recovery test",
            "steps": [
                {
                    "id": "step1",
                    "tool": "calculator_calculate",
                    "arguments": {"expression": "1+1"},
                    "depends_on": []
                }
            ]
        }

        workflow_id = self.store.create(plan)

        self.store.update_workflow(
            workflow_id, "running"
        )

        self.store.update_step(
            workflow_id,
            "step1",
            "running",
            increment_attempt=True
        )

        count = self.store.recover_interrupted()

        recovered = self.store.get(workflow_id)

        self.assertEqual(count, 1)
        self.assertEqual(recovered["status"], "interrupted")
        self.assertEqual(
            recovered["steps"][0]["status"],
            "interrupted"
        )
        self.assertEqual(
            recovered["steps"][0]["attempts"],
            1
        )


if __name__ == "__main__":
    unittest.main()