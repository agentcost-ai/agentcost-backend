"""
AgentCost Backend - Event Ingestion Service

Business logic for storing and processing events.
"""

from dataclasses import dataclass, field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from ..models.db_models import Event, Project
from ..models.schemas import EventCreate, OutcomeCreate
from .pricing_math import COST_PRECISION as _COST_PRECISION
from .pricing_math import price_event

# Column width for the dimensions promoted out of event metadata.
_DIMENSION_MAX = 255


def _dimension(metadata: Optional[dict], key: str) -> Optional[str]:
    """Pull one groupable dimension out of caller metadata.

    Coerced to str because callers pass integers for user ids as often as
    strings, and a mixed-type column would split one developer's spend across
    two group keys.
    """
    if not isinstance(metadata, dict):
        return None
    value = metadata.get(key)
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    text = str(value).strip()
    return text[:_DIMENSION_MAX] if text else None


_BILLING_MODES = ("api", "subscription")


_DECISION_RULES = {"paused", "model", "budget", "run_cost", "tool", "read_only", "tool_calls"}
_DECISION_ACTIONS = {"blocked", "downgraded", "warned", "observed"}


def _limit_decision(event: EventCreate, timestamp: datetime) -> Optional[dict]:
    """The runtime-limit decision an SDK attached to an event, as LimitDecision
    fields, or None. Malformed decisions are ignored, never an ingest error."""
    raw = (event.metadata or {}).get("limit_decision")
    if not isinstance(raw, dict):
        return None
    action = raw.get("action")
    if action not in _DECISION_ACTIONS:
        return None
    rule = raw.get("rule") if raw.get("rule") in _DECISION_RULES else "other"

    def text(key: str, limit: int = 255) -> Optional[str]:
        value = raw.get(key)
        return str(value)[:limit] if value not in (None, "") else None

    try:
        avoided = max(float(raw.get("cost_avoided_usd") or 0.0), 0.0)
    except (TypeError, ValueError):
        avoided = 0.0
    standalone = bool(raw.get("standalone"))
    return {
        "event_id": event.event_id,
        "agent_name": (event.agent_name or "default")[:255],
        "rule": rule,
        "action": action,
        # A standalone record (a refused call, a tool decision) carries a
        # placeholder model; only a real call's model is worth keeping.
        "model": text("model") or (None if standalone else event.model),
        "standalone": standalone,
        "fallback_model": text("fallback_model"),
        "tool_name": text("tool_name") or event.tool_name,
        "trace_id": event.trace_id,
        "cost_avoided_usd": avoided if action in ("blocked", "downgraded") else 0.0,
        "detail": text("detail", 500),
        "timestamp": timestamp,
    }


def _billing(metadata: Optional[dict]) -> Optional[str]:
    """How the call is paid for, when the client stated it in a known form."""
    value = _dimension(metadata, "billing")
    return value if value in _BILLING_MODES else None


def _one_hour_writes(event: EventCreate, pricing: Optional[dict]) -> int:
    """How many of a call's cache-write tokens were written for one hour.

    They cost 2x the input rate rather than the catalogue's five-minute rate,
    and Claude Code writes its cache that way, so pricing them all at the
    five-minute rate understates a write-heavy call by more than a third.
    """
    written = event.cache_write_tokens or 0
    if not written:
        return 0

    stated = (event.metadata or {}).get("cache_write_1h_tokens")
    if isinstance(stated, int) and not isinstance(stated, bool):
        return max(0, min(stated, written))

    # Not stated: Claude Code's OpenTelemetry export carries one cache-write
    # count. Its own cost figure says which lifetime it was billed at, so take
    # whichever reading lands closer to it. The cost stored is still computed
    # here from the catalogue, never copied from the client.
    claimed = float(event.cost or 0.0)
    if claimed <= 0:
        return 0
    usage = dict(
        input_tokens=event.input_tokens,
        output_tokens=event.output_tokens,
        cached_tokens=event.cached_tokens or 0,
        cache_write_tokens=written,
    )
    five_minute = price_event(pricing, **usage)
    one_hour = price_event(pricing, **usage, cache_write_1h_tokens=written)
    return written if abs(one_hour - claimed) < abs(five_minute - claimed) else 0


def is_metered(row: Event) -> bool:
    """Whether a row's cost is money owed rather than plan usage at API rates."""
    return row.billing != "subscription"


@dataclass
class PreparedBatch:
    """Priced, not-yet-persisted events plus the aggregates they imply.

    Splitting "price it" from "write it" is what lets budget enforcement run
    against the cost the server is actually going to store instead of the
    figure the client claimed.
    """

    project_id: str
    rows: List[Event] = field(default_factory=list)
    # (agent_name, input_hash) -> (occurrences, summed cost)
    pattern_counts: Dict[Tuple[str, str], Tuple[int, float]] = field(default_factory=dict)
    total_cost: float = 0.0
    # The part of total_cost that is metered spend -- what a budget counts.
    metered_cost: float = 0.0
    # Runtime-limit decisions carried in the batch (LimitDecision fields).
    decisions: List[dict] = field(default_factory=list)
    # Events skipped because their event_id was already stored. Reported back
    # so a client can tell "your retry was a no-op" from "your event vanished".
    duplicates: int = 0


def _metered_cost(rows: List[Event]) -> float:
    return round(sum(row.cost for row in rows if is_metered(row)), _COST_PRECISION)


class EventService:
    """Service for event ingestion and queries"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def prepare_events_batch(
        self,
        project_id: str,
        events: List[EventCreate],
    ) -> PreparedBatch:
        """Build (but do not write) the Event rows for a batch.

        Nothing is added to the session here.
        """
        db_events: List[Event] = []
        from .pricing_service import PricingService
        pricing_service = PricingService(self.db)

        # pre-fetch pricing for all unique models in the batch
        # to eliminate N+1 per-event DB queries.
        try:
            unique_models = {e.model for e in events}
            pricing_cache: dict[str, dict | None] = {}
            for model_name in unique_models:
                pricing_cache[model_name] = await pricing_service.get_model_pricing(model_name)

            # (agent_name, input_hash) -> (occurrences, summed cost), folded
            # here so the whole batch costs one read + one write pass later.
            pattern_counts: dict[tuple[str, str], tuple[int, float]] = {}
            total_cost = 0.0
            duplicates = 0

            # One lookup for every idempotency key in the batch, not one per
            # event. Also dedupes within the batch itself, since a client that
            # re-sent a payload may have merged it with a fresh one.
            seen_ids: set[str] = set()
            batch_ids = {e.event_id for e in events if e.event_id}
            if batch_ids:
                existing_ids = await self.db.execute(
                    select(Event.event_id).where(
                        Event.project_id == project_id,
                        Event.event_id.in_(list(batch_ids)),
                    )
                )
                seen_ids = {row[0] for row in existing_ids}

            ingested_at = datetime.now(timezone.utc)
            decisions: List[dict] = []

            for event_data in events:
                if event_data.event_id:
                    if event_data.event_id in seen_ids:
                        duplicates += 1
                        continue
                    seen_ids.add(event_data.event_id)
                # Pin the zone, then clamp: analytics bounds on
                # `timestamp <= now(UTC)`, so a naive or future-dated row would
                # be stored but invisible in every chart and KPI.
                timestamp = datetime.fromisoformat(
                    event_data.timestamp.replace('Z', '+00:00')
                )
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                else:
                    timestamp = timestamp.astimezone(timezone.utc)
                if timestamp > ingested_at:
                    timestamp = ingested_at

                # A call the SDK refused never reached the provider: it is a
                # decision, not usage, and must not count as a call anywhere.
                decision = _limit_decision(event_data, timestamp)
                if decision is not None:
                    standalone = decision.pop("standalone")
                    decisions.append(decision)
                    # A refused call, or a decision about a tool, made no
                    # provider call of its own: nothing to record as usage.
                    if standalone or decision["action"] == "blocked":
                        continue

                # Always derived, never trusted: the client's total_tokens is
                # optional and has been seen to disagree with its own counts.
                total_tokens = event_data.input_tokens + event_data.output_tokens

                # Use cached pricing instead of per-event DB query
                pricing = pricing_cache.get(event_data.model)
                calculated_cost = price_event(
                    pricing,
                    input_tokens=event_data.input_tokens,
                    output_tokens=event_data.output_tokens,
                    cached_tokens=event_data.cached_tokens or 0,
                    cache_write_tokens=event_data.cache_write_tokens or 0,
                    cache_write_1h_tokens=_one_hour_writes(event_data, pricing),
                )

                # Use server cost when available; fall back to SDK-provided cost.
                # cost_source records *how* we priced it, so a fuzzy match
                # (a neighbouring model's rates) is distinguishable from an
                # exact one downstream.
                if calculated_cost > 0:
                    final_cost = calculated_cost
                    cost_source = (
                        "database-fuzzy"
                        if pricing.get("match") == "fuzzy"
                        else "database-exact"
                    )
                else:
                    final_cost = float(event_data.cost or 0.0)
                    cost_source = "client-sdk"

                total_cost += final_cost

                db_event = Event(
                    project_id=project_id,
                    agent_name=event_data.agent_name,
                    model=event_data.model,
                    input_tokens=event_data.input_tokens,
                    output_tokens=event_data.output_tokens,
                    total_tokens=total_tokens,
                    cached_tokens=event_data.cached_tokens,
                    cache_write_tokens=event_data.cache_write_tokens,
                    streaming=event_data.streaming,
                    cost=final_cost,
                    cost_source=cost_source,
                    latency_ms=event_data.latency_ms,
                    timestamp=timestamp,
                    success=event_data.success,
                    error=event_data.error,
                    extra_data=event_data.metadata,
                    user_id=_dimension(event_data.metadata, "user_id"),
                    session_id=_dimension(event_data.metadata, "session_id"),
                    billing=_billing(event_data.metadata),
                    input_hash=event_data.input_hash,
                    event_id=event_data.event_id,
                    trace_id=event_data.trace_id,
                    span_id=event_data.span_id,
                    parent_span_id=event_data.parent_span_id,
                    workflow=event_data.workflow,
                    step_name=event_data.step_name,
                    step_index=event_data.step_index,
                    depth=event_data.depth,
                    tool_name=event_data.tool_name,
                )
                db_events.append(db_event)

                # Fold repeats of the same pattern together instead of
                # emitting one SELECT + flush per event.
                if event_data.input_hash:
                    key = (event_data.agent_name, event_data.input_hash)
                    occurrences, summed = pattern_counts.get(key, (0, 0.0))
                    pattern_counts[key] = (occurrences + 1, summed + final_cost)
        finally:
            await pricing_service.close()

        return PreparedBatch(
            project_id=project_id,
            rows=db_events,
            pattern_counts=pattern_counts,
            total_cost=round(total_cost, _COST_PRECISION),
            metered_cost=_metered_cost(db_events),
            duplicates=duplicates,
            decisions=decisions,
        )

    async def persist_events_batch(self, prepared: PreparedBatch) -> int:
        """Write a prepared batch. Caller's transaction owns the commit.

        A concurrent delivery of the same batch can slip past the lookup dedup
        in prepare_events_batch; the partial unique index on
        (project_id, event_id) turns that race into an IntegrityError here.
        One retry drops the rows the other request stored and persists the
        rest. Anything still conflicting after that is a genuine error.
        """
        from sqlalchemy.exc import IntegrityError

        if not prepared.rows:
            return 0

        try:
            return await self._persist_rows(prepared)
        except IntegrityError:
            await self._drop_stored_duplicates(prepared)
            if not prepared.rows:
                return 0
            return await self._persist_rows(prepared)

    async def _persist_rows(self, prepared: PreparedBatch) -> int:
        """One insert attempt, inside a savepoint so a conflict is retryable."""
        from .baseline_service import PatternAnalysisService

        async with self.db.begin_nested():
            self.db.add_all(prepared.rows)
            await PatternAnalysisService(self.db).record_patterns_bulk(
                project_id=prepared.project_id,
                pattern_counts=prepared.pattern_counts,
            )
            await self.db.flush()
        return len(prepared.rows)

    async def _drop_stored_duplicates(self, prepared: PreparedBatch) -> None:
        """Remove rows whose event_id was stored by a concurrent request.

        Rebuilds the batch aggregates from the surviving rows so budget
        evaluation and pattern counts reflect what is actually persisted.
        """
        batch_ids = [row.event_id for row in prepared.rows if row.event_id]
        if not batch_ids:
            return

        stored = await self.db.execute(
            select(Event.event_id).where(
                Event.project_id == prepared.project_id,
                Event.event_id.in_(batch_ids),
            )
        )
        stored_ids = {row[0] for row in stored}
        if not stored_ids:
            return

        surviving = [
            row for row in prepared.rows
            if not (row.event_id and row.event_id in stored_ids)
        ]
        prepared.duplicates += len(prepared.rows) - len(surviving)
        prepared.rows = surviving

        pattern_counts: Dict[Tuple[str, str], Tuple[int, float]] = {}
        total_cost = 0.0
        for row in surviving:
            total_cost += row.cost
            if row.input_hash:
                key = (row.agent_name, row.input_hash)
                occurrences, summed = pattern_counts.get(key, (0, 0.0))
                pattern_counts[key] = (occurrences + 1, summed + row.cost)
        prepared.pattern_counts = pattern_counts
        prepared.total_cost = round(total_cost, _COST_PRECISION)
        prepared.metered_cost = _metered_cost(surviving)

    async def persist_outcomes(
        self, project_id: str, outcomes: List[OutcomeCreate]
    ) -> int:
        """
        Upsert run outcomes. Caller's transaction owns the commit.

        A run can report an outcome more than once -- an optimistic success
        followed by a late failure -- so the last write for a trace wins.
        """
        from ..models.db_models import TraceOutcome

        if not outcomes:
            return 0

        # Last record per trace, so one batch cannot insert two rows for the
        # same run and trip the unique constraint.
        latest = {o.trace_id: o for o in outcomes}

        existing_rows = await self.db.execute(
            select(TraceOutcome).where(
                TraceOutcome.project_id == project_id,
                TraceOutcome.trace_id.in_(list(latest)),
            )
        )
        existing = {row.trace_id: row for row in existing_rows.scalars().all()}

        now = datetime.now(timezone.utc)
        written = 0
        for trace_id, outcome in latest.items():
            row = existing.get(trace_id)
            if row is None:
                self.db.add(
                    TraceOutcome(
                        project_id=project_id,
                        trace_id=trace_id,
                        workflow=outcome.workflow,
                        success=outcome.success,
                        label=outcome.label,
                        recorded_at=now,
                    )
                )
            else:
                row.success = outcome.success
                row.label = outcome.label
                row.workflow = outcome.workflow or row.workflow
                row.recorded_at = now
            written += 1

        await self.db.flush()
        return written

    async def persist_session_names(self, project_id: str, sessions: list) -> int:
        """Upsert session names. Caller's transaction owns the commit.

        A title can change as a chat goes on, so the last one sent wins.
        """
        from ..models.db_models import SessionName

        if not sessions:
            return 0

        latest = {s.session_id: s.name for s in sessions}
        existing_rows = await self.db.execute(
            select(SessionName).where(
                SessionName.project_id == project_id,
                SessionName.session_id.in_(list(latest)),
            )
        )
        existing = {row.session_id: row for row in existing_rows.scalars().all()}

        now = datetime.now(timezone.utc)
        for session_id, name in latest.items():
            row = existing.get(session_id)
            if row is None:
                self.db.add(
                    SessionName(
                        project_id=project_id, session_id=session_id, name=name, updated_at=now
                    )
                )
            elif row.name != name:
                row.name, row.updated_at = name, now

        await self.db.flush()
        return len(latest)

    async def session_names(self, project_id: str, session_ids) -> Dict[str, str]:
        """Names for the given sessions (or runs), for the ones that have one."""
        from ..models.db_models import SessionName

        wanted = [s for s in set(session_ids) if s]
        if not wanted:
            return {}
        rows = await self.db.execute(
            select(SessionName.session_id, SessionName.name).where(
                SessionName.project_id == project_id,
                SessionName.session_id.in_(wanted),
            )
        )
        return {session_id: name for session_id, name in rows}

    async def get_events(
        self,
        project_id: str,
        limit: int = 100,
        offset: int = 0,
        agent_name: Optional[str] = None,
        model: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
    ) -> List[Event]:
        """
        Get events with optional filtering.
        
        Args:
            project_id: Project ID
            limit: Max results
            offset: Offset for pagination
            agent_name: Filter by agent
            model: Filter by model
            start_time: Filter by start time
            end_time: Filter by end time
            
        Returns:
            List of events
        """
        query = select(Event).where(Event.project_id == project_id)
        
        if agent_name:
            query = query.where(Event.agent_name == agent_name)
        
        if model:
            query = query.where(Event.model == model)
        
        if start_time:
            query = query.where(Event.timestamp >= start_time)
        
        if end_time:
            query = query.where(Event.timestamp <= end_time)
        
        query = query.order_by(Event.timestamp.desc())
        query = query.limit(limit).offset(offset)
        
        result = await self.db.execute(query)
        return result.scalars().all()
    
    async def get_event_count(self, project_id: str) -> int:
        """Get total event count for project"""
        query = select(func.count(Event.id)).where(Event.project_id == project_id)
        result = await self.db.execute(query)
        return result.scalar() or 0


class ProjectService:
    """Service for project management"""
    
    def __init__(self, db: AsyncSession):
        self.db = db
    
    async def get_by_id(self, project_id: str) -> Optional[Project]:
        """Get project by ID"""
        query = select(Project).where(Project.id == project_id)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()
    
    async def get_by_api_key(self, api_key: str) -> Optional[Project]:
        """Get project by API key (hashed lookup only)"""
        from ..utils.auth import hash_api_key
        
        hashed_key = hash_api_key(api_key)
        query = select(Project).where(Project.api_key == hashed_key)
        result = await self.db.execute(query)
        return result.scalar_one_or_none()
    
    async def create(self, name: str, description: Optional[str] = None, owner_id: Optional[str] = None) -> tuple:
        """
        Create a new project with a secure hashed API key.
        
        Args:
            name: Project name
            description: Optional project description
            owner_id: Optional user ID to link as owner
        
        Returns:
            Tuple of (project, plaintext_api_key)
            The plaintext key should be shown to user ONCE and never stored.
        """
        from ..utils.auth import generate_secure_api_key
        
        plaintext_key, hashed_key = generate_secure_api_key()
        
        project = Project(
            name=name,
            description=description,
            owner_id=owner_id,
        )
        project.api_key = hashed_key
        
        self.db.add(project)
        await self.db.flush()
        
        return project, plaintext_key
    
    async def update(
        self, 
        project_id: str, 
        name: Optional[str] = None,
        description: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> Optional[Project]:
        """Update project"""
        project = await self.get_by_id(project_id)
        if not project:
            return None
        
        if name is not None:
            project.name = name
        if description is not None:
            project.description = description
        if is_active is not None:
            project.is_active = is_active
        
        await self.db.flush()
        return project

    async def regenerate_api_key(self, project_id: str) -> Optional[tuple]:
        """
        Regenerate a project's API key.

        Returns:
            Tuple of (project, plaintext_api_key)
        """
        from ..utils.auth import generate_secure_api_key

        project = await self.get_by_id(project_id)
        if not project:
            return None

        plaintext_key, hashed_key = generate_secure_api_key()
        project.api_key = hashed_key
        await self.db.flush()
        return project, plaintext_key
    
    async def delete(self, project_id: str) -> bool:
        """
        Delete a project and ALL of its dependent data.

        Several child tables (events, daily_aggregates, optimization
        recommendations, baselines, input_pattern_cache, model_feedback_*)
        reference ``projects.id`` without an ON DELETE CASCADE clause —
        adding cascade DDL post-hoc is fragile across SQLite/Postgres, so
        we clean them up explicitly here.

        Tables that already have ON DELETE CASCADE on the DB FK
        (project_members, pending_email_invitations, budget_threshold_alerts,
        notifications) get cleaned up automatically by the DB; we issue the
        DELETEs here too for SQLite test parity and to guarantee no orphans
        on Postgres even if a constraint was added in a non-standard way.
        """
        from sqlalchemy import delete as sa_delete

        from ..models.db_models import (
            AgentGuardrail,
            AgentToolInventory,
            BudgetThresholdAlert,
            DailyAggregate,
            LimitDecision,
            Event,
            InputPatternCache,
            Notification,
            OptimizationRecommendation,
            ProjectBaseline,
            ToolAccessTag,
        )
        from ..models.user_models import PendingEmailInvitation, ProjectMember

        project = await self.get_by_id(project_id)
        if not project:
            return False

        # Order matters only when a child has its own children — but none of
        # these tables fan out further, so any order works.
        for model in (
            Event,
            DailyAggregate,
            OptimizationRecommendation,
            ProjectBaseline,
            InputPatternCache,
            AgentGuardrail,
            AgentToolInventory,
            LimitDecision,
            ToolAccessTag,
            BudgetThresholdAlert,
            Notification,
            ProjectMember,
            PendingEmailInvitation,
        ):
            await self.db.execute(
                sa_delete(model).where(model.project_id == project_id)
            )

        await self.db.delete(project)
        await self.db.flush()
        return True
