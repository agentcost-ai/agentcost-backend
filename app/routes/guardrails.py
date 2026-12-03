"""
AgentCost Backend - Guardrail API Routes

Declared agent policy (permitted tools, read-only) and the compliance view
that judges observed tool usage against it. Reads follow the analytics auth
model (project API key or member JWT); mutations require EDIT_PROJECT, the
same bar as budget guardrail settings.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from typing import List, Literal

from ..database import get_db
from ..models.db_models import AgentGuardrail, DailyAggregate, Project
from ..models.user_models import User
from ..models.schemas import (
    GuardrailUpsert,
    GuardrailResponse,
    GuardrailComplianceResponse,
    ToolAccessTagUpsert,
    ToolAccessTagResponse,
    EnforcementPolicy,
    AgentCompliance,
    LimitsSettings,
    LimitDecisionSummary,
    ToolInventoryReport,
)
from ..services.budget_service import BudgetService
from ..services.guardrail_service import GuardrailService
from ..services.pricing_service import PricingService
from ..services.permission_service import PermissionService, Permission
from ..utils.auth import validate_project_access, get_required_user
from ..utils.client_time import use_client_timezone
from .analytics import parse_time_range

router = APIRouter(tags=["Guardrails"], dependencies=[Depends(use_client_timezone)])


async def _require_edit(db: AsyncSession, user: User, project_id: str) -> None:
    permission_service = PermissionService(db)
    try:
        await permission_service.require_permission(
            user.id, project_id, Permission.EDIT_PROJECT
        )
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))


@router.get("/v1/guardrails", response_model=List[GuardrailResponse])
async def list_guardrails(
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(validate_project_access),
):
    """Declared guardrails for every agent in the project."""
    return await GuardrailService(db).list_guardrails(project.id)


# Models whose prices travel with the policy: those the project used lately,
# plus every model a rule names. Lets an SDK that does not price calls itself
# (TypeScript) judge a per-run cost limit before the call.
PRICED_MODELS_DAYS = 30
PRICED_MODELS_MAX = 200


async def _policy_prices(db: AsyncSession, project_id: str, named: set) -> dict:
    since = datetime.now(timezone.utc) - timedelta(days=PRICED_MODELS_DAYS)
    used = (
        await db.execute(
            select(DailyAggregate.model)
            .where(
                DailyAggregate.project_id == project_id,
                DailyAggregate.date >= since,
                DailyAggregate.model.isnot(None),
            )
            .distinct()
            .limit(PRICED_MODELS_MAX)
        )
    ).scalars().all()
    wanted = sorted({m for m in used if m} | {m for m in named if m})[:PRICED_MODELS_MAX]
    service = PricingService(db, memoize_lookups=True)
    await service.prefetch_pricing(wanted)
    prices = {}
    for model in wanted:
        price = await service.get_model_pricing(model)
        if price and price.get("input") is not None and price.get("output") is not None:
            prices[model] = {
                "input": price["input"],
                "output": price["output"],
                "cached_input": price.get("cached_input"),
            }
    return prices


@router.get(
    "/v1/guardrails/policy",
    response_model=EnforcementPolicy,
    responses={304: {"description": "Unchanged since the version in If-None-Match"}},
)
async def enforcement_policy(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(validate_project_access),
):
    """The project's enabled guardrails, tool tags and budget position.

    For something that sits where AgentCost does not -- in front of the call --
    and so can refuse it: an SDK, a coding agent's pre-tool hook, a gateway.
    Meant to be fetched occasionally and held; the decision itself must not
    wait on this request. Read-only, like ``budget-state``.

    Carries an ETag. A client that sends it back in ``If-None-Match`` gets
    ``304 Not Modified`` with no body while nothing it acts on has changed.
    """
    service = GuardrailService(db)
    budget = await BudgetService(db).budget_state(project)
    guardrails = [g for g in await service.list_guardrails(project.id) if g.enabled]
    tool_tags = {tag.tool_name: tag.access for tag in await service.list_tool_tags(project.id)}
    paused = sorted(project.paused_agents or [])
    fail_mode = project.limits_fail_mode or "open"
    named = {budget.get("fallback_model")}
    for g in guardrails:
        named |= set(g.allowed_models or [])
        named.add(g.fallback_model)
    prices = await _policy_prices(db, project.id, named)

    version = _policy_version(guardrails, tool_tags, paused, fail_mode, budget, prices)
    etag = f'"{version}"'
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "private, no-cache"
    sent = request.headers.get("if-none-match", "")
    if etag in {tag.strip() for tag in sent.split(",")} or sent.strip() == version:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, no-cache"})

    return EnforcementPolicy(
        guardrails=guardrails,
        tool_tags=tool_tags,
        budget=budget,
        as_of=budget["as_of"],
        version=version,
        paused_agents=paused,
        fail_mode=fail_mode,
        prices=prices,
    )


def _policy_version(guardrails, tool_tags, paused, fail_mode, budget, prices=None) -> str:
    """A short hash of everything an enforcement point acts on.

    Spend moves on every call, so it enters only as the twentieth of the
    budget it has reached: a client holding the policy gets fresh spend
    figures every 5% of the budget, and at once when it is exhausted.
    """
    budget_usd = budget.get("budget_usd")
    spent = budget.get("spend_mtd_usd") or 0.0
    step = int(spent / budget_usd * 20) if budget_usd else None
    material = {
        "guardrails": [
            [g.agent_name, g.allowed_tools, g.read_only, g.allowed_models,
             g.max_tool_calls_per_run, g.max_cost_per_run_usd, g.mode, g.fallback_model]
            for g in sorted(guardrails, key=lambda g: g.agent_name)
        ],
        "tool_tags": tool_tags,
        "paused": paused,
        "fail_mode": fail_mode,
        "budget": [budget.get("mode"), budget.get("budget"), budget.get("exhausted"),
                   budget.get("fallback_model"), budget.get("period_key"), step],
        "prices": prices or {},
    }
    blob = json.dumps(material, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()[:16]


@router.get("/v1/guardrails/decisions", response_model=LimitDecisionSummary)
async def limit_decisions(
    range: Literal["1h", "24h", "7d", "30d", "90d"] = Query(
        "7d", description="Time range: 1h, 24h, 7d, 30d, 90d"
    ),
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(validate_project_access),
):
    """What the runtime limits did: calls the SDK refused, switched to a
    cheaper model, warned about or only observed, and the spend the refused
    and switched calls avoided (estimated before they ran)."""
    start_time, end_time = parse_time_range(range)
    return await GuardrailService(db).decision_summary(project.id, start_time, end_time)


@router.post("/v1/guardrails/tools")
async def report_tools(
    payload: ToolInventoryReport,
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(validate_project_access),
):
    """Record the tools an agent offers the model, before any of them runs.

    Sent by the SDK from the names in a request's ``tools`` parameter, at most
    once per agent and tool set. Names only, never schemas or descriptions.
    Lets a guardrail permit or refuse a tool that has never been called.
    """
    added = await GuardrailService(db).record_tool_inventory(
        project.id, payload.agent_name, payload.tools
    )
    return {"agent_name": payload.agent_name, "known": len(payload.tools), "added": added}


@router.get("/v1/guardrails/settings", response_model=LimitsSettings)
async def limits_settings(
    project: Project = Depends(validate_project_access),
):
    """Project-wide runtime-limit settings: what an SDK does without a current
    policy (fail open or closed), and the paused agents."""
    return LimitsSettings(
        fail_mode=project.limits_fail_mode or "open",
        paused_agents=sorted(project.paused_agents or []),
    )


@router.put("/v1/projects/{project_id}/guardrails/settings", response_model=LimitsSettings)
async def update_limits_settings(
    project_id: str,
    payload: LimitsSettings,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_required_user),
):
    """Set whether an SDK without a current policy allows calls (open) or
    refuses them (closed). Paused agents are changed with the pause endpoints."""
    await _require_edit(db, current_user, project_id)
    project = await _project(db, project_id)
    project.limits_fail_mode = payload.fail_mode
    await db.flush()
    return LimitsSettings(fail_mode=project.limits_fail_mode, paused_agents=sorted(project.paused_agents or []))


@router.put("/v1/projects/{project_id}/guardrails/paused/{agent_name}", response_model=LimitsSettings)
async def pause_agent(
    project_id: str,
    agent_name: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_required_user),
):
    """Pause an agent: every SDK refuses its calls from the next policy
    refresh (within about a minute), whatever its guardrail says."""
    await _require_edit(db, current_user, project_id)
    project = await _project(db, project_id)
    paused = set(project.paused_agents or [])
    paused.add(agent_name)
    project.paused_agents = sorted(paused)
    await db.flush()
    return LimitsSettings(fail_mode=project.limits_fail_mode or "open", paused_agents=project.paused_agents)


@router.delete("/v1/projects/{project_id}/guardrails/paused/{agent_name}", response_model=LimitsSettings)
async def resume_agent(
    project_id: str,
    agent_name: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_required_user),
):
    """Resume a paused agent."""
    await _require_edit(db, current_user, project_id)
    project = await _project(db, project_id)
    project.paused_agents = sorted(a for a in (project.paused_agents or []) if a != agent_name)
    await db.flush()
    return LimitsSettings(fail_mode=project.limits_fail_mode or "open", paused_agents=project.paused_agents)


@router.post("/v1/projects/{project_id}/guardrails/preview", response_model=AgentCompliance)
async def preview_guardrail(
    project_id: str,
    payload: GuardrailUpsert,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_required_user),
):
    """Judge the last 7 days of one agent's calls against a proposed guardrail,
    without saving it: which calls and runs it would have caught."""
    permission_service = PermissionService(db)
    try:
        await permission_service.require_permission(current_user.id, project_id, Permission.VIEW_PROJECT)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    await _project(db, project_id)
    proposed = AgentGuardrail(
        project_id=project_id,
        agent_name=payload.agent_name,
        allowed_tools=payload.allowed_tools,
        read_only=payload.read_only,
        allowed_models=payload.allowed_models,
        max_tool_calls_per_run=payload.max_tool_calls_per_run,
        max_cost_per_run_usd=payload.max_cost_per_run_usd,
        enabled=True,
        mode=payload.mode or "observe",
        fallback_model=payload.fallback_model,
    )
    end_time = datetime.now(timezone.utc)
    report = await GuardrailService(db).compliance(
        project_id, end_time - timedelta(days=7), end_time, override=proposed
    )
    # The proposal is a transient object: keep it out of the session.
    if proposed in db:
        db.expunge(proposed)
    for agent in report.agents:
        if agent.agent_name == payload.agent_name:
            return agent
    return AgentCompliance(agent_name=payload.agent_name, status="compliant")


async def _project(db: AsyncSession, project_id: str) -> Project:
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found.")
    return project


@router.get("/v1/guardrails/compliance", response_model=GuardrailComplianceResponse)
async def guardrail_compliance(
    range: Literal["1h", "24h", "7d", "30d", "90d"] = Query(
        "7d", description="Time range: 1h, 24h, 7d, 30d, 90d"
    ),
    db: AsyncSession = Depends(get_db),
    project: Project = Depends(validate_project_access),
):
    """Observed tool usage judged against each agent's declared guardrail.

    Coverage caveat: only calls wrapped in ``track_costs.tool(...)`` carry a
    tool name, so compliance is judged on instrumented calls — the response
    reports ``tool_tracked_calls`` against ``total_calls`` for that reason.
    """
    start_time, end_time = parse_time_range(range)
    return await GuardrailService(db).compliance(project.id, start_time, end_time)


@router.put(
    "/v1/projects/{project_id}/guardrails", response_model=GuardrailResponse
)
async def upsert_guardrail(
    project_id: str,
    payload: GuardrailUpsert,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_required_user),
):
    """Create or replace the guardrail for one agent."""
    await _require_edit(db, current_user, project_id)
    return await GuardrailService(db).upsert_guardrail(project_id, payload)


@router.delete(
    "/v1/projects/{project_id}/guardrails/{agent_name}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_guardrail(
    project_id: str,
    agent_name: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_required_user),
):
    """Remove the guardrail for one agent; its status returns to no_guardrail."""
    await _require_edit(db, current_user, project_id)
    deleted = await GuardrailService(db).delete_guardrail(project_id, agent_name)
    if not deleted:
        raise HTTPException(status_code=404, detail="Guardrail not found.")


@router.put(
    "/v1/projects/{project_id}/guardrails/tool-tags",
    response_model=ToolAccessTagResponse,
)
async def upsert_tool_tag(
    project_id: str,
    payload: ToolAccessTagUpsert,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_required_user),
):
    """Tag a tool name as read or write for read-only guardrail evaluation."""
    await _require_edit(db, current_user, project_id)
    return await GuardrailService(db).upsert_tool_tag(
        project_id, payload.tool_name, payload.access
    )


@router.delete(
    "/v1/projects/{project_id}/guardrails/tool-tags/{tool_name}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_tool_tag(
    project_id: str,
    tool_name: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_required_user),
):
    """Remove a tool's read/write tag; read-only checks treat it as unknown again."""
    await _require_edit(db, current_user, project_id)
    deleted = await GuardrailService(db).delete_tool_tag(project_id, tool_name)
    if not deleted:
        raise HTTPException(status_code=404, detail="Tool tag not found.")
