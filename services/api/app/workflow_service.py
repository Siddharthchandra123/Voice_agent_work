import asyncio
import os
import threading

from app.planner import planner
from app.tools import registry

from app.workflow import (
    WorkflowStore,
    WorkflowExecutor,
    topological_order,
    resolve_references,
)


class WorkflowService:

    def __init__(
        self,
        planner_client=None,
        registry_client=None,
        store=None
    ):

        self.planner = planner if planner_client is None else planner_client
        self.registry = registry if registry_client is None else registry_client

        self.store = store or WorkflowStore(
            os.getenv(
                "WORKFLOW_DB_PATH",
                "data/agent_workflows.sqlite3"
            )
        )

        self.executor = WorkflowExecutor(
            self.registry,
            self.store
        )

        self._locks = {}
        self._guard = threading.Lock()

        # Running steps from a previous process are never replayed.
        self.store.recover_interrupted()

    def _get_lock(self, workflow_id):

        with self._guard:
            if workflow_id not in self._locks:
                self._locks[workflow_id] = asyncio.Lock()

            return self._locks[workflow_id]

    async def plan(self, goal, context=None):

        return await self.planner.create_plan(
            goal,
            context=context
        )

    async def execute(self, goal, context=None):

        plan = await self.plan(goal, context)

        return await self.executor.execute(plan)

    def get(self, workflow_id):

        return self.store.get(workflow_id)

    async def resume(self, workflow_id):

        async with self._get_lock(workflow_id):
            return await self._resume_locked(workflow_id)

    async def _resume_locked(self, workflow_id):

        workflow = self.store.get(workflow_id)

        if workflow is None:
            raise KeyError("Workflow not found.")

        status = workflow["status"]

        # Never replay completed or terminal failed workflows.
        if status in {"completed", "failed"}:
            return workflow

        # Approval must be reconciled through the existing
        # protected approval lifecycle. Never bypass it.
        if status == "waiting_approval":
            return workflow

        if status not in {"interrupted", "partial", "blocked"}:
            raise ValueError(
                f"Workflow cannot be resumed from status: {status}"
            )

        self.store.update_workflow(workflow_id, "running")

        workflow = self.store.get(workflow_id)

        states = {
            step["step_id"]: step["status"]
            for step in workflow["steps"]
        }

        results = {
            step["step_id"]: step["result"]
            for step in workflow["steps"]
            if step["status"] == "succeeded"
        }

        for step in topological_order(workflow["plan"]["steps"]):

            sid = step["id"]

            # Only pending work is eligible for execution.
            # Failed, interrupted, running and approval-pending
            # steps are deliberately not replayed.
            if states[sid] != "pending":
                continue

            dependencies = step.get("depends_on", [])

            if any(
                states.get(dep) != "succeeded"
                for dep in dependencies
            ):

                self.store.update_step(
                    workflow_id,
                    sid,
                    "blocked",
                    error="A dependency did not complete successfully."
                )

                states[sid] = "blocked"
                continue

            try:
                arguments = resolve_references(
                    step["arguments"],
                    results
                )

            except Exception as exc:

                self.store.update_step(
                    workflow_id,
                    sid,
                    "failed",
                    error=str(exc)[:500]
                )

                states[sid] = "failed"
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

                self.store.update_step(
                    workflow_id,
                    sid,
                    "waiting_approval",
                    result=result,
                    approval_id=result.get("approval_id")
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

                states[sid] = "succeeded"
                results[sid] = result

            else:

                self.store.update_step(
                    workflow_id,
                    sid,
                    "failed",
                    result=result,
                    error=result.get("error", "Execution failed.")
                )

                states[sid] = "failed"

        latest = self.store.get(workflow_id)

        statuses = [
            step["status"]
            for step in latest["steps"]
        ]

        if all(status == "succeeded" for status in statuses):
            final_status = "completed"

        elif "waiting_approval" in statuses:
            final_status = "waiting_approval"

        elif "pending" in statuses or "succeeded" in statuses:
            final_status = "partial"

        elif "blocked" in statuses:
            final_status = "blocked"

        else:
            final_status = "partial"

        self.store.update_workflow(
            workflow_id,
            final_status
        )

        return self.store.get(workflow_id)


service = WorkflowService()