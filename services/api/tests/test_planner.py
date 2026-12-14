import asyncio
import json
import unittest

from app.planner import WorkflowPlanner, PlannerError


class FakeRegistry:

    def schemas(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "calculator_calculate",
                    "description": "Calculate a mathematical expression.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "expression": {"type": "string"}
                        },
                        "required": ["expression"]
                    }
                }
            },
            {
                "type": "function",
                "function": {
                    "name": "echo_value",
                    "description": "Return a value.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "value": {"type": "integer"}
                        },
                        "required": ["value"]
                    }
                }
            }
        ]


class FakeLLM:

    def __init__(self, response):
        self.response = response
        self.last_messages = None
        self.received_tools = "not-called"

    async def chat(self, messages, tools=None):
        self.last_messages = messages
        self.received_tools = tools
        return self.response


def valid_plan():

    return {
        "goal": "Calculate and return a result.",
        "steps": [
            {
                "id": "calculate",
                "tool": "calculator_calculate",
                "arguments": {
                    "expression": "23 * 19"
                },
                "depends_on": [],
                "description": "Calculate the product."
            },
            {
                "id": "return",
                "tool": "echo_value",
                "arguments": {
                    "value": 437
                },
                "depends_on": ["calculate"],
                "description": "Return the result."
            }
        ]
    }


class PlannerTests(unittest.TestCase):

    def make_planner(self, content):

        fake_llm = FakeLLM({"content": content})

        planner = WorkflowPlanner(
            llm_client=fake_llm,
            tool_registry=FakeRegistry()
        )

        return planner, fake_llm

    def test_valid_json_plan(self):

        planner, _ = self.make_planner(
            json.dumps(valid_plan())
        )

        result = asyncio.run(
            planner.create_plan("Calculate 23 multiplied by 19.")
        )

        self.assertEqual(len(result["steps"]), 2)

    def test_markdown_json_parsing(self):

        content = "```json\n" + json.dumps(valid_plan()) + "\n```"

        planner, _ = self.make_planner(content)

        result = asyncio.run(
            planner.create_plan("Calculate 23 multiplied by 19.")
        )

        self.assertEqual(result["goal"], valid_plan()["goal"])

    def test_json_surrounded_by_text(self):

        content = (
            "Here is the plan:\n"
            + json.dumps(valid_plan())
            + "\nEnd."
        )

        planner, _ = self.make_planner(content)

        result = asyncio.run(
            planner.create_plan("Calculate 23 multiplied by 19.")
        )

        self.assertEqual(len(result["steps"]), 2)

    def test_unknown_tool_rejected(self):

        plan = valid_plan()
        plan["steps"][0]["tool"] = "fabricated_tool"

        planner, _ = self.make_planner(json.dumps(plan))

        with self.assertRaises(PlannerError):
            asyncio.run(
                planner.create_plan("Calculate something.")
            )

    def test_invalid_json_rejected(self):

        planner, _ = self.make_planner(
            "{ invalid json }"
        )

        with self.assertRaises(PlannerError):
            asyncio.run(
                planner.create_plan("Calculate something.")
            )

    def test_dependency_cycle_rejected(self):

        plan = valid_plan()

        plan["steps"][0]["depends_on"] = ["return"]

        planner, _ = self.make_planner(json.dumps(plan))

        with self.assertRaises(PlannerError):
            asyncio.run(
                planner.create_plan("Calculate something.")
            )

    def test_undeclared_reference_rejected(self):

        plan = valid_plan()

        plan["steps"][1]["arguments"]["value"] = {
            "$ref": "calculate.result.value"
        }

        plan["steps"][1]["depends_on"] = []

        planner, _ = self.make_planner(json.dumps(plan))

        with self.assertRaises(PlannerError):
            asyncio.run(
                planner.create_plan("Calculate something.")
            )

    def test_maximum_steps_enforced(self):

        plan = valid_plan()

        plan["steps"] = [
            plan["steps"][0],
            *[
                {
                    "id": f"extra_{i}",
                    "tool": "echo_value",
                    "arguments": {"value": i},
                    "depends_on": [],
                    "description": "Extra step."
                }
                for i in range(8)
            ]
        ]

        planner, _ = self.make_planner(json.dumps(plan))

        with self.assertRaises(PlannerError):
            asyncio.run(
                planner.create_plan("Calculate something.")
            )

    def test_empty_goal_rejected(self):

        planner, _ = self.make_planner(
            json.dumps(valid_plan())
        )

        with self.assertRaises(PlannerError):
            asyncio.run(planner.create_plan(" "))

    def test_tool_calls_rejected(self):

        fake_llm = FakeLLM({
            "content": "",
            "tool_calls": [{"function": {"name": "calculator_calculate"}}]
        })

        planner = WorkflowPlanner(
            llm_client=fake_llm,
            tool_registry=FakeRegistry()
        )

        with self.assertRaises(PlannerError):
            asyncio.run(
                planner.create_plan("Calculate 23 multiplied by 19.")
            )

    def test_planner_does_not_execute_tools(self):

        planner, fake_llm = self.make_planner(
            json.dumps(valid_plan())
        )

        asyncio.run(
            planner.create_plan(
                "Calculate 23 multiplied by 19.",
                context="Use calculator."
            )
        )

        self.assertIsNone(fake_llm.received_tools)
        self.assertEqual(len(fake_llm.last_messages), 2)

        self.assertIn(
            "calculator_calculate",
            fake_llm.last_messages[0]["content"]
        )

    def test_context_is_bounded(self):

        planner, fake_llm = self.make_planner(
            json.dumps(valid_plan())
        )

        asyncio.run(
            planner.create_plan(
                "Calculate.",
                context="X" * 15000
            )
        )

        user_data = json.loads(
            fake_llm.last_messages[1]["content"]
        )

        self.assertEqual(len(user_data["context"]), 12000)


if __name__ == "__main__":
    unittest.main()