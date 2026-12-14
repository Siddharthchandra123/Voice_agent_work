import json
import re
import sqlite3
import threading
import uuid

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


class WorkflowValidationError(ValueError):
    pass


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def validate_plan(plan, allowed_tools=None, max_steps=8):

    if not isinstance(plan, dict):
        raise WorkflowValidationError("Plan must be an object.")

    if set(plan) - {"goal", "steps"}:
        raise WorkflowValidationError("Unknown plan fields.")

    try:
        plan = json.loads(json.dumps(plan))
    except (TypeError, ValueError):
        raise WorkflowValidationError("Plan must contain JSON data.")

    goal = plan.get("goal")
    steps = plan.get("steps")

    if not isinstance(goal, str) or not goal.strip():
        raise WorkflowValidationError("A workflow goal is required.")

    if len(goal) > 2000:
        raise WorkflowValidationError("Workflow goal too long.")

    if not isinstance(steps, list) or not steps:
        raise WorkflowValidationError("Workflow requires steps.")

    if len(steps) > max_steps:
        raise WorkflowValidationError("Too many workflow steps.")

    allowed_fields = {
        "id", "tool", "arguments", "depends_on", "description"
    }

    ids = set()

    for step in steps:

        if not isinstance(step, dict):
            raise WorkflowValidationError("Invalid workflow step.")

        if set(step) - allowed_fields:
            raise WorkflowValidationError("Unknown step fields.")

        if not {"id", "tool", "arguments"} <= set(step):
            raise WorkflowValidationError("Missing step fields.")

        sid = step["id"]
        tool = step["tool"]
        arguments = step["arguments"]

        if not isinstance(sid, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,64}", sid
        ):
            raise WorkflowValidationError("Invalid step ID.")

        if sid in ids:
            raise WorkflowValidationError("Duplicate step ID.")

        ids.add(sid)

        if not isinstance(tool, str) or not tool:
            raise WorkflowValidationError("Invalid tool name.")

        if allowed_tools is not None and tool not in allowed_tools:
            raise WorkflowValidationError(
                f"Unregistered or unavailable tool: {tool}"
            )

        if not isinstance(arguments, dict):
            raise WorkflowValidationError(
                "Tool arguments must be an object."
            )

        dependencies = step.get("depends_on", [])

        if not isinstance(dependencies, list):
            raise WorkflowValidationError("Invalid dependencies.")

        if len(dependencies) != len(set(dependencies)):
            raise WorkflowValidationError("Duplicate dependencies.")

        if not all(isinstance(x, str) for x in dependencies):
            raise WorkflowValidationError("Invalid dependency ID.")

        step["depends_on"] = dependencies

        description = step.get("description", "")

        if not isinstance(description, str) or len(description) > 500:
            raise WorkflowValidationError("Invalid description.")

    by_id = {step["id"]: step for step in steps}

    for step in steps:

        sid = step["id"]

        for dependency in step["depends_on"]:

            if dependency not in ids:
                raise WorkflowValidationError(
                    f"Unknown dependency: {dependency}"
                )

            if dependency == sid:
                raise WorkflowValidationError(
                    "A step cannot depend on itself."
                )

        def check_references(value):

            if isinstance(value, dict):

                if "$ref" in value:

                    if set(value) != {"$ref"}:
                        raise WorkflowValidationError(
                            "Reference objects cannot contain extra fields."
                        )

                    reference = value["$ref"]

                    if not isinstance(reference, str):
                        raise WorkflowValidationError(
                            "Invalid reference."
                        )

                    parts = reference.split(".")

                    if len(parts) < 2 or parts[1] != "result":
                        raise WorkflowValidationError(
                            "References must use step.result paths."
                        )

                    source = parts[0]

                    if source not in step["depends_on"]:
                        raise WorkflowValidationError(
                            "Referenced step must be a declared dependency."
                        )

                    return

                for child in value.values():
                    check_references(child)

            elif isinstance(value, list):

                for child in value:
                    check_references(child)

        check_references(step["arguments"])

    topological_order(steps)

    return plan


def topological_order(steps):

    remaining = {step["id"]: step for step in steps}
    completed = set()
    ordered = []

    while remaining:

        ready = [
            step for step in steps
            if step["id"] in remaining
            and all(
                dependency in completed
                for dependency in step["depends_on"]
            )
        ]

        if not ready:
            raise WorkflowValidationError(
                "Workflow dependency cycle detected."
            )

        for step in ready:
            sid = step["id"]
            ordered.append(step)
            completed.add(sid)
            del remaining[sid]

    return ordered


def resolve_references(value, results):

    if isinstance(value, dict):

        if "$ref" in value:

            if set(value) != {"$ref"}:
                raise WorkflowValidationError(
                    "Invalid reference object."
                )

            parts = value["$ref"].split(".")
            current = results[parts[0]]

            for part in parts[1:]:

                if isinstance(current, dict) and part in current:
                    current = current[part]

                elif (
                    isinstance(current, list)
                    and part.isdigit()
                    and int(part) < len(current)
                ):
                    current = current[int(part)]

                else:
                    raise WorkflowValidationError(
                        f"Reference could not be resolved: {part}"
                    )

            return current

        return {
            key: resolve_references(child, results)
            for key, child in value.items()
        }

    if isinstance(value, list):
        return [
            resolve_references(child, results)
            for child in value
        ]

    return value


# ==========================================================
# 2. PERSISTENT WORKFLOW STORE
# ==========================================================

class WorkflowStore:

    def __init__(self, db_path="data/agent_workflows.sqlite3"):

        self.path = Path(db_path).expanduser()

        if not self.path.is_absolute():
            self.path = Path.cwd() / self.path

        self.path.parent.mkdir(parents=True, exist_ok=True)

        self.lock = threading.RLock()

        self.initialize()

    @contextmanager
    def connection(self):

        db = sqlite3.connect(str(self.path), timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA foreign_keys=ON")

        try:
            yield db
            db.commit()

        except Exception:
            db.rollback()
            raise

        finally:
            db.close()

    def initialize(self):

        with self.lock, self.connection() as db:

            db.execute("PRAGMA journal_mode=WAL")

            db.executescript("""
                CREATE TABLE IF NOT EXISTS workflow_runs (
                    id TEXT PRIMARY KEY,
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL,
                    plan_json TEXT NOT NULL,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS workflow_steps (
                    workflow_id TEXT NOT NULL,
                    step_id TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    tool_name TEXT NOT NULL,
                    description TEXT NOT NULL,
                    depends_on_json TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    approval_id TEXT,
                    error TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    started_at TEXT,
                    completed_at TEXT,

                    PRIMARY KEY(workflow_id, step_id),

                    FOREIGN KEY(workflow_id)
                    REFERENCES workflow_runs(id)
                    ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_workflow_status
                ON workflow_runs(status, updated_at);
            """)

    def create(self, plan):

        plan = validate_plan(plan)

        workflow_id = str(uuid.uuid4())
        now = utc_now()

        with self.lock, self.connection() as db:

            db.execute("""
                INSERT INTO workflow_runs
                (id, goal, status, plan_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                workflow_id,
                plan["goal"],
                "pending",
                json.dumps(plan),
                now,
                now
            ))

            for index, step in enumerate(plan["steps"]):

                db.execute("""
                    INSERT INTO workflow_steps (
                        workflow_id, step_id, ordinal,
                        tool_name, description,
                        depends_on_json, arguments_json, status
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    workflow_id,
                    step["id"],
                    index,
                    step["tool"],
                    step.get("description", ""),
                    json.dumps(step["depends_on"]),
                    json.dumps(step["arguments"]),
                    "pending"
                ))

        return workflow_id

    def update_workflow(self, workflow_id, status, error=None):

        now = utc_now()

        with self.lock, self.connection() as db:

            cursor = db.execute("""
                UPDATE workflow_runs
                SET status=?, error=?, updated_at=?
                WHERE id=?
            """, (status, error, now, workflow_id))

            if cursor.rowcount != 1:
                raise KeyError("Workflow not found.")

    def update_step(
        self,
        workflow_id,
        step_id,
        status,
        result=None,
        approval_id=None,
        error=None,
        increment_attempt=False
    ):

        allowed = {
            "pending", "running", "succeeded",
            "failed", "blocked", "waiting_approval",
            "interrupted"
        }

        if status not in allowed:
            raise ValueError("Invalid step status.")

        now = utc_now()

        result_json = (
            None if result is None
            else json.dumps(result, default=str)
        )

        completed = status in {
            "succeeded", "failed", "blocked", "interrupted"
        }

        with self.lock, self.connection() as db:

            cursor = db.execute("""
                UPDATE workflow_steps
                SET
                    status=?,
                    result_json=COALESCE(?, result_json),
                    approval_id=COALESCE(?, approval_id),
                    error=?,
                    attempts=attempts+?,
                    started_at=CASE
                        WHEN ?='running'
                        THEN COALESCE(started_at, ?)
                        ELSE started_at
                    END,
                    completed_at=CASE
                        WHEN ?=1 THEN ?
                        ELSE completed_at
                    END
                WHERE workflow_id=? AND step_id=?
            """, (
                status,
                result_json,
                approval_id,
                error,
                int(increment_attempt),
                status,
                now,
                int(completed),
                now,
                workflow_id,
                step_id
            ))

            if cursor.rowcount != 1:
                raise KeyError("Workflow step not found.")

    def get(self, workflow_id):

        with self.lock, self.connection() as db:

            run = db.execute("""
                SELECT * FROM workflow_runs WHERE id=?
            """, (workflow_id,)).fetchone()

            if run is None:
                return None

            rows = db.execute("""
                SELECT * FROM workflow_steps
                WHERE workflow_id=?
                ORDER BY ordinal
            """, (workflow_id,)).fetchall()

        workflow = dict(run)
        workflow["plan"] = json.loads(workflow.pop("plan_json"))

        workflow["steps"] = []

        for row in rows:

            item = dict(row)

            item["depends_on"] = json.loads(
                item.pop("depends_on_json")
            )

            item["arguments"] = json.loads(
                item.pop("arguments_json")
            )

            raw_result = item.pop("result_json")
            item["result"] = (
                json.loads(raw_result)
                if raw_result else None
            )

            workflow["steps"].append(item)

        return workflow

    def recover_interrupted(self):

        now = utc_now()

        with self.lock, self.connection() as db:

            steps = db.execute("""
                UPDATE workflow_steps
                SET status='interrupted',
                    error='Process stopped during execution.',
                    completed_at=?
                WHERE status='running'
            """, (now,)).rowcount

            db.execute("""
                UPDATE workflow_runs
                SET status='interrupted',
                    error='Execution interrupted; manual recovery required.',
                    updated_at=?
                WHERE status='running'
            """, (now,))

        return steps


# ==========================================================
# 3. DEPENDENCY-AWARE EXECUTOR
# ==========================================================

class WorkflowExecutor:

    def __init__(self, registry, store=None, max_steps=8):

        self.registry = registry
        self.store = store or WorkflowStore()
        self.max_steps = max_steps

    def allowed_tools(self):

        return {
            item["function"]["name"]
            for item in self.registry.schemas()
        }

    async def execute(self, plan):

        plan = validate_plan(
            plan,
            allowed_tools=self.allowed_tools(),
            max_steps=self.max_steps
        )

        workflow_id = self.store.create(plan)

        self.store.update_workflow(
            workflow_id, "running"
        )

        results = {}
        statuses = {
            step["id"]: "pending"
            for step in plan["steps"]
        }

        for step in topological_order(plan["steps"]):

            sid = step["id"]

            failed_dependencies = [
                dependency
                for dependency in step["depends_on"]
                if statuses.get(dependency) != "succeeded"
            ]

            if failed_dependencies:

                self.store.update_step(
                    workflow_id,
                    sid,
                    "blocked",
                    error=(
                        "Dependencies not successful: "
                        + ", ".join(failed_dependencies)
                    )
                )

                statuses[sid] = "blocked"
                continue

            try:

                arguments = resolve_references(
                    step["arguments"], results
                )

            except Exception as exc:

                self.store.update_step(
                    workflow_id,
                    sid,
                    "failed",
                    error=str(exc)
                )

                statuses[sid] = "failed"
                continue

            self.store.update_step(
                workflow_id,
                sid,
                "running",
                increment_attempt=True
            )

            try:

                result = await self.registry.execute(
                    step["tool"],
                    arguments
                )

                if not isinstance(result, dict):
                    result = {
                        "ok": False,
                        "error": "Invalid tool response."
                    }

            except Exception as exc:

                result = {
                    "ok": False,
                    "error": str(exc)[:500]
                }

            if result.get("approval_required"):

                approval_id = result.get("approval_id")

                self.store.update_step(
                    workflow_id,
                    sid,
                    "waiting_approval",
                    result=result,
                    approval_id=approval_id
                )

                self.store.update_workflow(
                    workflow_id,
                    "waiting_approval"
                )

                return self.store.get(workflow_id)

            if result.get("ok") is True:

                self.store.update_step(
                    workflow_id,
                    sid,
                    "succeeded",
                    result=result
                )

                statuses[sid] = "succeeded"
                results[sid] = result

            else:

                self.store.update_step(
                    workflow_id,
                    sid,
                    "failed",
                    result=result,
                    error=result.get("error", "Tool execution failed.")
                )

                statuses[sid] = "failed"

        if all(x == "succeeded" for x in statuses.values()):
            final_status = "completed"

        elif any(x == "succeeded" for x in statuses.values()):
            final_status = "partial"

        elif any(x == "blocked" for x in statuses.values()):
            final_status = "blocked"

        else:
            final_status = "failed"

        self.store.update_workflow(
            workflow_id,
            final_status
        )

        return self.store.get(workflow_id)