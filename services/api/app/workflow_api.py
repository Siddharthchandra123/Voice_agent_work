import os
import secrets

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException
)

from pydantic import BaseModel, Field, ConfigDict

from app.planner import PlannerError
from app.workflow_service import service


router = APIRouter(tags=["Autonomous Workflows"])


class WorkflowRequest(BaseModel):

    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1, max_length=10000)
    context: str | None = Field(default=None, max_length=12000)


def require_workflow_api_key(
    x_workflow_api_key: str | None = Header(
        default=None,
        alias="X-Workflow-API-Key"
    )
):

    expected = os.getenv("WORKFLOW_API_KEY", "").strip()

    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Workflow API is disabled. Configure WORKFLOW_API_KEY."
        )

    if (
        not x_workflow_api_key
        or not secrets.compare_digest(
            x_workflow_api_key,
            expected
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="Invalid workflow API credentials."
        )

    return True


@router.post("/workflows/plan")
async def create_workflow_plan(
    request: WorkflowRequest,
    authorized: bool = Depends(require_workflow_api_key)
):

    try:
        plan = await service.plan(
            request.goal,
            request.context
        )

        return {
            "status": "planned",
            "plan": plan
        }

    except PlannerError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/workflows/execute")
async def execute_workflow(
    request: WorkflowRequest,
    authorized: bool = Depends(require_workflow_api_key)
):

    try:
        return await service.execute(
            request.goal,
            request.context
        )

    except PlannerError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/workflows/{workflow_id}")
async def get_workflow(
    workflow_id: str,
    authorized: bool = Depends(require_workflow_api_key)
):

    workflow = service.get(workflow_id)

    if workflow is None:
        raise HTTPException(
            status_code=404,
            detail="Workflow not found."
        )

    return workflow


@router.post("/workflows/{workflow_id}/resume")
async def resume_workflow(
    workflow_id: str,
    authorized: bool = Depends(require_workflow_api_key)
):

    try:
        return await service.resume(workflow_id)

    except KeyError:
        raise HTTPException(
            status_code=404,
            detail="Workflow not found."
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc)
        )