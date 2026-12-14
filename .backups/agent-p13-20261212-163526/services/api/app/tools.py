import ast
import inspect
import logging
import math
import operator
import json

from dataclasses import dataclass
from typing import Any, Callable


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict
    handler: Callable
    risk_level: str = "low"
    requires_approval: bool = False


class ToolRegistry:

    def __init__(self):
        self._tools = {}

    def register(
        self,
        name: str,
        description: str,
        parameters: dict,
        handler: Callable,
        risk_level: str = "low",
        requires_approval: bool = False
    ):
        if name in self._tools:
            raise ValueError(f"Tool already registered: {name}")

        self._tools[name] = ToolSpec(
            name=name,
            description=description,
            parameters=parameters,
            handler=handler,
            risk_level=risk_level,
            requires_approval=requires_approval
        )

    def schemas(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters
                }
            }
            for tool in self._tools.values()
        ]

    async def execute(
        self,
        name: str,
        arguments: Any,
        approved: bool = False
    ):

        tool = self._tools.get(name)

        if tool is None:
            return {
                "ok": False,
                "error": f"Unknown tool: {name}"
            }

        if tool.requires_approval and not approved:
            return {
                "ok": False,
                "approval_required": True,
                "tool": name
            }

        try:
            if isinstance(arguments, str):
                arguments = json.loads(arguments)

            if not isinstance(arguments, dict):
                raise ValueError("Tool arguments must be an object.")

            properties = tool.parameters.get("properties", {})
            required = tool.parameters.get("required", [])

            missing = set(required) - set(arguments)
            unknown = set(arguments) - set(properties)

            if missing:
                raise ValueError(f"Missing arguments: {sorted(missing)}")

            if unknown:
                raise ValueError(f"Unexpected arguments: {sorted(unknown)}")

            expected_types = {
                "string": str,
                "integer": int,
                "number": (int, float),
                "boolean": bool
            }

            for key, value in arguments.items():
                expected = expected_types.get(
                    properties[key].get("type")
                )

                if expected and not isinstance(value, expected):
                    raise ValueError(
                        f"Invalid type for argument: {key}"
                    )

                if isinstance(value, bool) and properties[key].get("type") == "number":
                    raise ValueError(f"Invalid number: {key}")

            result = tool.handler(**arguments)

            if inspect.isawaitable(result):
                result = await result

            return {
                "ok": True,
                "tool": name,
                "risk_level": tool.risk_level,
                "result": result
            }

        except Exception as exc:
            logger.warning("Tool execution failed: %s", name)

            return {
                "ok": False,
                "tool": name,
                "error": str(exc)
            }


# ==========================================
# SAFE CALCULATOR
# ==========================================

BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow
}

UNARYOPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg
}


def safe_calculate(expression: str):

    if not expression.strip():
        raise ValueError("Expression cannot be empty.")

    if len(expression) > 200:
        raise ValueError("Expression is too long.")

    tree = ast.parse(expression, mode="eval")

    def evaluate(node):

        if isinstance(node, ast.Expression):
            return evaluate(node.body)

        if isinstance(node, ast.Constant):
            if type(node.value) not in (int, float):
                raise ValueError("Only numeric values are allowed.")

            return node.value

        if isinstance(node, ast.UnaryOp):
            operation = UNARYOPS.get(type(node.op))

            if operation is None:
                raise ValueError("Unsupported unary operator.")

            result = operation(evaluate(node.operand))

        elif isinstance(node, ast.BinOp):

            operation = BINOPS.get(type(node.op))

            if operation is None:
                raise ValueError("Unsupported operator.")

            left = evaluate(node.left)
            right = evaluate(node.right)

            if isinstance(node.op, ast.Pow) and abs(right) > 10:
                raise ValueError("Exponent exceeds safety limit.")

            result = operation(left, right)

        else:
            raise ValueError("Unsupported expression.")

        if type(result) not in (int, float):
            raise ValueError("Invalid numeric result.")

        try:
            numeric = float(result)
        except (OverflowError, ValueError):
            raise ValueError("Result exceeds numeric limits.")

        if not math.isfinite(numeric) or abs(numeric) > 1e15:
            raise ValueError("Result exceeds safety limits.")

        return result

    return evaluate(tree)


def calculator_calculate(expression: str):
    result = safe_calculate(expression)

    return {
        "expression": expression,
        "result": result
    }


# ==========================================
# INITIAL TOOL REGISTRY
# ==========================================

registry = ToolRegistry()

registry.register(
    name="calculator_calculate",
    description="Safely calculate a mathematical expression.",
    parameters={
        "type": "object",
        "properties": {
            "expression": {
                "type": "string",
                "description": "Mathematical expression, for example 23 * 19."
            }
        },
        "required": ["expression"]
    },
    handler=calculator_calculate,
    risk_level="low",
    requires_approval=False
)

# ==========================================
# P1.2 BUILT-IN TOOLS
# ==========================================

from datetime import datetime


def datetime_get_current_datetime():

    now = datetime.now().astimezone()

    return {
        "datetime": now.isoformat(),
        "date": now.date().isoformat(),
        "time": now.strftime("%H:%M:%S"),
        "timezone": str(now.tzinfo),
        "utc_offset": now.strftime("%z")
    }


async def knowledge_search(query: str, limit: int = 3):

    if not query.strip():
        raise ValueError("Search query cannot be empty.")

    if not 1 <= limit <= 5:
        raise ValueError("Limit must be between 1 and 5.")

    # Reuse existing Qdrant implementation.
    from app.rag import retrieve

    results = await retrieve(query, limit=limit)

    return {
        "query": query,
        "found": bool(results.strip()),
        "results": results
    }


registry.register(
    name="datetime_get_current_datetime",
    description="Get the current local date, time and timezone.",
    parameters={
        "type": "object",
        "properties": {},
        "required": []
    },
    handler=datetime_get_current_datetime,
    risk_level="low",
    requires_approval=False
)


registry.register(
    name="knowledge_search",
    description="Search the existing Qdrant knowledge base for relevant documents.",
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Semantic search query."
            },
            "limit": {
                "type": "integer",
                "description": "Number of results, from 1 to 5."
            }
        },
        "required": ["query"]
    },
    handler=knowledge_search,
    risk_level="low",
    requires_approval=False
)

