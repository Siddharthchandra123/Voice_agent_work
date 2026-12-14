import ast
import asyncio
import inspect
import json
import logging
import math
import operator
import secrets

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from app.config import settings
from app.permissions import (
    PermissionEngine,
    PermissionDecision,
    AuditLogger
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict
    handler: Callable
    risk_level: str = "low"
    requires_approval: bool = False


@dataclass
class PendingApproval:
    approval_id: str
    tool_name: str
    arguments: dict
    risk_level: str
    created_at: datetime
    expires_at: datetime


class ApprovalStore:

    def __init__(self):
        self.pending = {}
        self.lock = asyncio.Lock()

    async def create(self, tool, arguments):

        now = datetime.now(timezone.utc)

        item = PendingApproval(
            approval_id=secrets.token_urlsafe(24),
            tool_name=tool.name,
            arguments=dict(arguments),
            risk_level=tool.risk_level,
            created_at=now,
            expires_at=now + timedelta(
                seconds=settings.agent_approval_ttl_seconds
            )
        )

        async with self.lock:
            self.pending[item.approval_id] = item

        return item

    async def get(self, approval_id):

        async with self.lock:
            item = self.pending.get(approval_id)

            if item is None:
                return None

            if item.expires_at <= datetime.now(timezone.utc):
                self.pending.pop(approval_id, None)
                return None

            return item

    async def consume(self, approval_id):

        async with self.lock:
            item = self.pending.pop(approval_id, None)

            if item is None:
                return None

            if item.expires_at <= datetime.now(timezone.utc):
                return None

            return item


class ToolRegistry:

    def __init__(self):
        self._tools = {}
        self.permissions = PermissionEngine()
        self.approvals = ApprovalStore()
        self.audit = AuditLogger()

    def register(
        self,
        name,
        description,
        parameters,
        handler,
        risk_level="low",
        requires_approval=False
    ):

        if name in self._tools:
            raise ValueError(f"Duplicate tool: {name}")

        if risk_level not in self.permissions.VALID_RISKS:
            raise ValueError(f"Invalid risk level: {risk_level}")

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
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters
                }
            }
            for t in self._tools.values()
            if self.permissions.visible_to_model(t)
        ]

    def _record(self, event, tool, actor, approval_id=None):

        try:
            self.audit.record(
                event,
                tool=tool.name,
                risk_level=tool.risk_level,
                actor=actor,
                approval_id=approval_id
            )
            return True

        except Exception:
            logger.exception("Audit logging failed")
            return False

    def _validate(self, tool, arguments):

        if isinstance(arguments, str):
            arguments = json.loads(arguments)

        if not isinstance(arguments, dict):
            raise ValueError("Arguments must be an object.")

        properties = tool.parameters.get("properties", {})
        required = tool.parameters.get("required", [])

        missing = set(required) - set(arguments)
        unknown = set(arguments) - set(properties)

        if missing:
            raise ValueError(f"Missing arguments: {sorted(missing)}")

        if unknown:
            raise ValueError(f"Unknown arguments: {sorted(unknown)}")

        for key, value in arguments.items():

            rule = properties[key]
            expected = rule.get("type")

            validators = {
                "string": lambda x: type(x) is str,
                "integer": lambda x: type(x) is int,
                "number": lambda x: type(x) in (int, float),
                "boolean": lambda x: type(x) is bool
            }

            if expected in validators and not validators[expected](value):
                raise ValueError(f"Invalid type: {key}")

            if "enum" in rule and value not in rule["enum"]:
                raise ValueError(f"Invalid value: {key}")

            if expected == "string":
                if len(value) < rule.get("minLength", 0):
                    raise ValueError(f"{key} too short")
                if len(value) > rule.get("maxLength", 10000):
                    raise ValueError(f"{key} too long")

            if expected in ("integer", "number"):
                if "minimum" in rule and value < rule["minimum"]:
                    raise ValueError(f"{key} below minimum")
                if "maximum" in rule and value > rule["maximum"]:
                    raise ValueError(f"{key} above maximum")

        return arguments

    async def _run(self, tool, arguments, actor, approval_id=None):

        if not self._record(
            "tool_execution_started", tool, actor, approval_id
        ):
            return {
                "ok": False,
                "error": "Audit unavailable. Execution blocked."
            }

        try:
            result = tool.handler(**arguments)

            if inspect.isawaitable(result):
                result = await result

            self._record(
                "tool_execution_succeeded",
                tool,
                actor,
                approval_id
            )

            return {
                "ok": True,
                "tool": tool.name,
                "risk_level": tool.risk_level,
                "result": result
            }

        except Exception as exc:

            self._record(
                "tool_execution_failed",
                tool,
                actor,
                approval_id
            )

            logger.exception("Tool execution failed")

            return {
                "ok": False,
                "tool": tool.name,
                "error": str(exc)
            }

    async def execute(self, name, arguments):

        tool = self._tools.get(name)

        if tool is None:
            return {"ok": False, "error": "Unknown tool"}

        try:
            arguments = self._validate(tool, arguments)
        except Exception as exc:
            return {
                "ok": False,
                "tool": name,
                "error": str(exc)
            }

        decision = self.permissions.evaluate(tool)

        if decision == PermissionDecision.DENY:

            self._record("permission_denied", tool, "agent")

            return {
                "ok": False,
                "denied": True,
                "error": "Permission policy denied this action."
            }

        if decision == PermissionDecision.APPROVAL_REQUIRED:

            item = await self.approvals.create(tool, arguments)

            if not self._record(
                "approval_requested", tool, "agent", item.approval_id
            ):
                await self.approvals.consume(item.approval_id)

                return {
                    "ok": False,
                    "error": "Audit unavailable. Approval blocked."
                }

            return {
                "ok": False,
                "approval_required": True,
                "approval_id": item.approval_id,
                "tool": name,
                "risk_level": tool.risk_level,
                "expires_at": item.expires_at.isoformat()
            }

        return await self._run(tool, arguments, "agent")

    async def get_pending_approval(self, approval_id):

        item = await self.approvals.get(approval_id)

        if item is None:
            return None

        tool = self._tools.get(item.tool_name)

        if tool is None:
            return None

        preview = {}

        for key, value in item.arguments.items():

            rule = tool.parameters.get("properties", {}).get(key, {})

            sensitive = (
                rule.get("sensitive")
                or rule.get("writeOnly")
                or any(x in key.lower() for x in (
                    "password", "token", "secret", "credential"
                ))
            )

            if sensitive:
                preview[key] = "[REDACTED]"
            elif isinstance(value, str):
                preview[key] = value[:160]
            else:
                preview[key] = value

        return {
            "approval_id": item.approval_id,
            "status": "pending",
            "tool": tool.name,
            "description": tool.description,
            "risk_level": item.risk_level,
            "arguments_preview": preview,
            "created_at": item.created_at.isoformat(),
            "expires_at": item.expires_at.isoformat()
        }

    async def approve(self, approval_id):

        item = await self.approvals.consume(approval_id)

        if item is None:
            return {
                "ok": False,
                "error": "Approval not found or expired."
            }

        tool = self._tools.get(item.tool_name)

        if tool is None:
            return {"ok": False, "error": "Tool no longer exists."}

        try:
            arguments = self._validate(tool, item.arguments)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

        if self.permissions.evaluate(tool) == PermissionDecision.DENY:
            self._record(
                "permission_denied", tool, "human_approval", approval_id
            )
            return {
                "ok": False,
                "error": "Current policy prohibits this action."
            }

        if not self._record(
            "approval_approved", tool, "human", approval_id
        ):
            return {
                "ok": False,
                "error": "Audit unavailable. Execution blocked."
            }

        return await self._run(
            tool, arguments, "human_approved", approval_id
        )

    async def deny(self, approval_id):

        item = await self.approvals.consume(approval_id)

        if item is None:
            return {
                "ok": False,
                "error": "Approval not found or expired."
            }

        tool = self._tools.get(item.tool_name)

        if tool:
            self._record(
                "approval_denied", tool, "human", approval_id
            )

        return {
            "ok": True,
            "status": "denied",
            "tool": item.tool_name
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


def safe_calculate(expression):

    if not expression.strip() or len(expression) > 200:
        raise ValueError("Invalid expression length.")

    tree = ast.parse(expression, mode="eval")

    def evaluate(node):

        if isinstance(node, ast.Expression):
            return evaluate(node.body)

        if isinstance(node, ast.Constant):
            if type(node.value) not in (int, float):
                raise ValueError("Only numbers are allowed.")
            return node.value

        if isinstance(node, ast.UnaryOp):
            operation = UNARYOPS.get(type(node.op))
            if operation is None:
                raise ValueError("Unsupported operator.")
            result = operation(evaluate(node.operand))

        elif isinstance(node, ast.BinOp):

            operation = BINOPS.get(type(node.op))

            if operation is None:
                raise ValueError("Unsupported operator.")

            left = evaluate(node.left)
            right = evaluate(node.right)

            if isinstance(node.op, ast.Pow) and abs(right) > 10:
                raise ValueError("Exponent too large.")

            result = operation(left, right)

        else:
            raise ValueError("Unsupported expression.")

        if type(result) not in (int, float):
            raise ValueError("Invalid result.")

        if not math.isfinite(float(result)) or abs(result) > 1e15:
            raise ValueError("Result exceeds safety limits.")

        return result

    return evaluate(tree)


def calculator_calculate(expression):

    return {
        "expression": expression,
        "result": safe_calculate(expression)
    }


# ==========================================
# INITIAL REGISTRY
# ==========================================

registry = ToolRegistry()

registry.register(
    "calculator_calculate",
    "Safely calculate a mathematical expression.",
    {
        "type": "object",
        "properties": {
            "expression": {"type": "string"}
        },
        "required": ["expression"]
    },
    calculator_calculate,
    risk_level="low"
)


# ==========================================
# P1.2 TOOLS
# ==========================================

def datetime_get_current_datetime():

    now = datetime.now().astimezone()

    return {
        "datetime": now.isoformat(),
        "date": now.date().isoformat(),
        "time": now.strftime("%H:%M:%S"),
        "timezone": str(now.tzinfo),
        "utc_offset": now.strftime("%z")
    }


async def knowledge_search(query, limit=3):

    if not query.strip():
        raise ValueError("Empty search query.")

    if not 1 <= limit <= 5:
        raise ValueError("Limit must be between 1 and 5.")

    from app.rag import retrieve

    results = await retrieve(query, limit=limit)

    return {
        "query": query,
        "found": bool(results.strip()),
        "results": results
    }


registry.register(
    "datetime_get_current_datetime",
    "Get the current local date and time.",
    {
        "type": "object",
        "properties": {},
        "required": []
    },
    datetime_get_current_datetime,
    risk_level="low"
)


registry.register(
    "knowledge_search",
    "Search the existing Qdrant knowledge base.",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 5
            }
        },
        "required": ["query"]
    },
    knowledge_search,
    risk_level="low"
)

# ==========================================
# P1.4 WEB SEARCH TOOL
# ==========================================

from ddgs import DDGS




async def web_search(query, limit=5):

    if not isinstance(query, str) or not query.strip():
        raise ValueError("Search query cannot be empty.")

    if len(query) > 500:
        raise ValueError("Search query exceeds 500 characters.")

    if type(limit) is not int or not 1 <= limit <= 5:
        raise ValueError("Search limit must be an integer between 1 and 5.")

    # Promote unreliable single-result requests.
    limit = max(3, limit)

    def perform_search():
        return DDGS(timeout=15).text(
            query.strip(),
            max_results=limit,
            backend="auto",
            region="wt-wt"
        )

    try:
        raw_results = await asyncio.to_thread(perform_search)

        results = []

        for item in raw_results or []:

            url = str(
                item.get("href") or item.get("url") or ""
            )

            if not url.startswith(("https://", "http://")):
                continue

            results.append({
                "title": str(item.get("title", ""))[:300],
                "url": url[:2000],
                "snippet": str(item.get("body", ""))[:800]
            })

        return {
            "query": query.strip(),
            "provider": "DDGS(auto)",
            "status": "ok" if results else "no_results",
            "result_count": len(results),
            "results": results
        }

    except Exception as exc:

        message = str(exc)[:400]

        return {
            "query": query.strip(),
            "provider": "DDGS(auto)",
            "status": (
                "no_results"
                if "no results found" in message.lower()
                else "unavailable"
            ),
            "result_count": 0,
            "results": [],
            "error": message
        }


registry.register(
    "web_search",
    "Search the public web and return relevant titles, URLs and snippets. Use this for current information and external research. Prefer 3 to 5 results. Never request a single result.",
    {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "minLength": 2,
                "maxLength": 500
            },
            "limit": {
                "type": "integer",
                "minimum": 3,
                "maximum": 5,
                "default": 5
            }
        },
        "required": ["query"]
    },
    web_search,
    risk_level="low"
)

# P1.4 WEB SEARCH TOOL
