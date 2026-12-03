"""
AgentCost Backend - Database Models

SQLAlchemy models for all database tables.
"""

from sqlalchemy import (
    Column, String, Integer, Float, Boolean, DateTime, Text, ForeignKey,
    Index, JSON, UniqueConstraint, text
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from ..database import Base
from ..common import generate_uuid


class Project(Base):
    """Projects table - one per user/organization"""
    
    __tablename__ = "projects"
    
    id = Column(String(36), primary_key=True, default=generate_uuid)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    # Stores the SHA-256 hash of the key, never the key itself. No column
    # default: callers must supply the hash, so a missing one fails loudly
    # instead of persisting a project that can never authenticate.
    api_key = Column(String(255), unique=True, nullable=False)
    
    owner_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    is_active = Column(Boolean, default=True)
    # NOTE: ``monthly_budget_usd`` stores the budget amount in the project's
    # chosen ``budget_currency`` (column name kept for backward compatibility).
    # Cost events are always reported in USD; BudgetService converts via
    # CurrencyService at evaluation time.
    monthly_budget_usd = Column(Float, nullable=True)
    budget_alert_thresholds = Column(JSON, nullable=True)
    budget_enforcement_mode = Column(String(20), nullable=False, default="off")
    budget_currency = Column(String(3), nullable=False, default="USD")

    # Push egress. Set to have budget threshold crossings POSTed as they
    # happen, for a consumer that acts on cost signals and cannot poll --
    # an enforcement point holding cached budget state, an ops channel, a SIEM.
    # The secret signs each delivery (HMAC-SHA256 over timestamp.body).
    webhook_url = Column(String(2048), nullable=True)
    webhook_secret = Column(String(128), nullable=True)

    # Runtime limits (docs/RUNTIME_LIMITS.md). Agents whose calls the SDK
    # refuses outright, whatever their guardrail says: the kill switch.
    paused_agents = Column(JSON, nullable=True)
    # What an SDK does when it cannot get a current policy: "open" allows the
    # call, "closed" refuses it.
    limits_fail_mode = Column(String(10), nullable=False, default="open")
    # With a hard cap: switch calls to this model once the budget is spent,
    # instead of refusing them. NULL = refuse.
    budget_fallback_model = Column(String(255), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    
    events = relationship("Event", back_populates="project", lazy="dynamic")
    owner = relationship("User", back_populates="owned_projects", foreign_keys=[owner_id])
    members = relationship("ProjectMember", back_populates="project", cascade="all, delete-orphan")
    
    def __repr__(self):
        return f"<Project {self.name}>"


class Event(Base):
    """Events table - stores every LLM call"""
    
    __tablename__ = "events"
    
    id = Column(String(36), primary_key=True, default=generate_uuid)
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    
    agent_name = Column(String(255), nullable=False, default="default")
    # 255: Bedrock inference-profile ARNs exceed the old 100-char cap.
    model = Column(String(255), nullable=False)
    
    input_tokens = Column(Integer, nullable=False)
    output_tokens = Column(Integer, nullable=False)
    total_tokens = Column(Integer, nullable=False)

    # Subset of input_tokens served from the provider's prompt cache. Priced at
    # the cache-read rate, which is a fraction of full input rate on every
    # provider that offers it -- pricing the full input_tokens at full rate
    # overstates cost on any cache-heavy workload, which is what coding agents
    # are. NULL means the provider reported none (or the client is older).
    cached_tokens = Column(Integer, nullable=True)
    # Anthropic bills cache *writes* at a premium over standard input, so this
    # cannot be folded into cached_tokens -- opposite sign.
    cache_write_tokens = Column(Integer, nullable=True)
    streaming = Column(Boolean, nullable=True)

    cost = Column(Float, nullable=False)
    # Track where the cost figure came from ('database', 'defaults', 'client-sdk')
    cost_source = Column(String(50), nullable=True)
    latency_ms = Column(Integer, nullable=False)
    
    success = Column(Boolean, default=True)
    error = Column(Text, nullable=True)
    
    timestamp = Column(DateTime(timezone=True), nullable=False)
    
    # using 'extra_data' instead of 'metadata' (reserved by SQLAlchemy)
    extra_data = Column(JSON, nullable=True)

    # Promoted out of extra_data at ingest so analytics can GROUP BY them.
    # JSON extraction differs between SQLite and PostgreSQL and indexes badly
    # on both; two columns for the two dimensions people actually slice by
    # (which developer, which conversation) is worth more than a general
    # JSON-query facility nobody can index. Populated from the conventional
    # metadata keys the SDK documents -- user_id and session_id.
    user_id = Column(String(255), nullable=True)
    session_id = Column(String(255), nullable=True)

    # How the call is paid for: 'api' (metered per token) or 'subscription'
    # (covered by a flat plan, as coding agents usually are). NULL means the
    # client did not say, and is treated as metered. A subscription row's cost
    # is what the usage is worth at API rates, not money owed, so budgets
    # leave it out.
    billing = Column(String(20), nullable=True)
    
    # Hash of normalized input for caching pattern detection
    input_hash = Column(String(64), nullable=True)

    # Client-supplied idempotency key. A batch that succeeds server-side but
    # times out client-side is re-sent by the SDK's retry queue; without this
    # every such retry duplicates rows.
    event_id = Column(String(64), nullable=True)

    # Trace structure. All nullable -- untraced calls have no place in a tree,
    # so queries must treat NULL as "untraced" rather than as a member.
    # 64, not 32: an id minted by another system (a canonical UUID is 36 chars)
    # has to fit, or joining a run to a foreign control plane silently drops
    # every event.
    trace_id = Column(String(64), nullable=True)
    span_id = Column(String(64), nullable=True)
    parent_span_id = Column(String(64), nullable=True)
    workflow = Column(String(255), nullable=True)
    step_name = Column(String(255), nullable=True)
    # Orders steps that ran concurrently, which timestamps cannot.
    step_index = Column(Integer, nullable=True)
    depth = Column(Integer, nullable=True)
    tool_name = Column(String(255), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    project = relationship("Project", back_populates="events")

    __table_args__ = (
        Index("idx_events_project_time", "project_id", "timestamp"),
        Index("idx_events_agent", "project_id", "agent_name", "timestamp"),
        Index("idx_events_model", "project_id", "model", "timestamp"),
        Index("idx_events_input_hash", "project_id", "input_hash"),
        Index("idx_events_tool", "project_id", "tool_name", "timestamp"),
        Index("idx_events_trace", "project_id", "trace_id"),
        Index("idx_events_workflow", "project_id", "workflow", "timestamp"),
        Index("idx_events_user", "project_id", "user_id", "timestamp"),
        Index("idx_events_session", "project_id", "session_id", "timestamp"),
        # Enforces event_id idempotency under concurrency; the ingest path's
        # lookup dedup handles the common case, this catches the race. Also
        # serves the lookup itself.
        Index(
            "uq_events_project_event_id",
            "project_id",
            "event_id",
            unique=True,
            postgresql_where=text("event_id IS NOT NULL"),
            sqlite_where=text("event_id IS NOT NULL"),
        ),
    )
    
    def __repr__(self):
        return f"<Event {self.id} - {self.agent_name}/{self.model}>"


class DailyAggregate(Base):
    """
    Pre-calculated daily aggregates for fast dashboard queries.
    
    TODO: Future Performance Optimization
    This table is designed for pre-computing daily analytics to improve dashboard
    performance when the events table grows large (100K+ events).
    
    plan:
    1. Create a background job to aggregate daily data
    2. Modify analytics_service.py to use this table for historical data
    3. Query events table only for today's incomplete data
    
    Currently, analytics_service.py queries the events table directly.
    Implement this optimization when dashboard response time exceeds 500ms.
    """
    
    __tablename__ = "daily_aggregates"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    date = Column(DateTime(timezone=True), nullable=False)
    
    agent_name = Column(String(255), nullable=True)
    model = Column(String(255), nullable=True)
    
    total_calls = Column(Integer, nullable=False, default=0)
    total_tokens = Column(Integer, nullable=False, default=0)
    total_input_tokens = Column(Integer, nullable=False, default=0)
    total_output_tokens = Column(Integer, nullable=False, default=0)
    total_cost = Column(Float, nullable=False, default=0.0)
    avg_latency_ms = Column(Float, nullable=False, default=0.0)
    
    success_count = Column(Integer, nullable=False, default=0)
    error_count = Column(Integer, nullable=False, default=0)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    
    __table_args__ = (
        Index("idx_daily_project_date", "project_id", "date"),
        Index("idx_daily_agent", "project_id", "agent_name", "date"),
    )
    
    def __repr__(self):
        return f"<DailyAggregate {self.date} - {self.agent_name}>"


class ModelPricing(Base):
    """
    Dynamic model pricing table.
    
    Stores pricing for 3500+ models synced from LiteLLM.
    SDK fetches latest prices from this table via /v1/pricing endpoint.
    """
    
    __tablename__ = "model_pricing"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    model_name = Column(String(255), unique=True, nullable=False)
    
    input_price_per_1k = Column(Float, nullable=False, default=0.0)
    output_price_per_1k = Column(Float, nullable=False, default=0.0)

    # Prompt-cache rates, both per 1k tokens. NULL means the provider does not
    # publish one for this model, in which case cached tokens are billed at the
    # standard input rate -- never guessed at a discount.
    cached_input_price_per_1k = Column(Float, nullable=True)
    cache_write_price_per_1k = Column(Float, nullable=True)

    provider = Column(String(50), nullable=False, default="unknown")
    is_active = Column(Boolean, default=True)
    notes = Column(Text, nullable=True)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    
    # Additional fields for capability tracking
    # max_tokens is the OUTPUT cap (LiteLLM's max_tokens/max_output_tokens);
    # max_input_tokens is the context/input cap. They differ by 10-100x on most
    # models, so filtering one against the other hides valid alternatives.
    max_tokens = Column(Integer, nullable=True)
    max_input_tokens = Column(Integer, nullable=True)
    supports_vision = Column(Boolean, default=False)
    supports_function_calling = Column(Boolean, default=False)
    supports_streaming = Column(Boolean, default=True)

    # What the model does (chat, embedding, image_generation, ...), from
    # LiteLLM's `mode`. NULL = unknown (pre-mode rows, other sources).
    mode = Column(String(30), nullable=True)
    # Upstream-announced retirement date, YYYY-MM-DD. NULL = none announced.
    deprecation_date = Column(String(10), nullable=True)

    # Source tracking for automated updates
    pricing_source = Column(String(50), default="manual")  # manual, litellm, openrouter
    source_updated_at = Column(DateTime(timezone=True), nullable=True)
    
    __table_args__ = (
        Index("idx_pricing_provider", "provider"),
    )
    
    def __repr__(self):
        return f"<ModelPricing {self.model_name} - ${self.input_price_per_1k}/${self.output_price_per_1k}>"


class ModelAlternative(Base):
    """
    Model alternatives with learned scores for cost optimization.
    Auto-populated from pricing data + user feedback.
    
    The system learns which alternatives work based on:
    1. Implementation/dismissal rates
    2. Actual vs estimated savings accuracy
    3. User feedback patterns
    """
    
    __tablename__ = "model_alternatives"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    
    source_model = Column(String(255), nullable=False)
    alternative_model = Column(String(255), nullable=False)
    
    # When to suggest this alternative
    max_output_tokens_threshold = Column(Integer, nullable=True)
    max_input_tokens_threshold = Column(Integer, nullable=True)
    min_success_rate_required = Column(Float, default=0.95)
    
    # Capability requirements - only suggest if alternative has these
    requires_vision = Column(Boolean, default=False)
    requires_function_calling = Column(Boolean, default=False)
    
    # Learned scoring (0.0-1.0, starts neutral at 0.5)
    confidence_score = Column(Float, default=0.5)
    times_suggested = Column(Integer, default=0)
    times_implemented = Column(Integer, default=0)
    times_dismissed = Column(Integer, default=0)
    
    # Actual outcome tracking
    total_estimated_savings = Column(Float, default=0.0)
    total_actual_savings = Column(Float, default=0.0)
    avg_accuracy = Column(Float, default=0.0)  # actual/estimated ratio
    
    # Quality tier (1=best, 5=lowest) - auto-calculated from price ratio
    quality_tier = Column(Integer, default=3)
    price_ratio = Column(Float, default=1.0)  # alt_price / source_price
    
    # Provider matching
    source_provider = Column(String(50), nullable=True)
    alternative_provider = Column(String(50), nullable=True)
    same_provider = Column(Boolean, default=False)
    
    # Source tracking
    source = Column(String(20), default="auto")  # auto, manual, benchmark
    
    is_active = Column(Boolean, default=True)
    notes = Column(Text, nullable=True)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    
    __table_args__ = (
        Index("idx_alternatives_source", "source_model"),
        Index("idx_alternatives_lookup", "source_model", "is_active"),
        Index("idx_alternatives_confidence", "source_model", "confidence_score"),
    )
    
    def __repr__(self):
        return f"<ModelAlternative {self.source_model} -> {self.alternative_model} (conf: {self.confidence_score:.2f})>"


class OptimizationRecommendation(Base):
    """
    Tracks optimization recommendations shown to users.
    Used to measure effectiveness and learn from outcomes.
    """
    
    __tablename__ = "optimization_recommendations"
    
    id = Column(String(36), primary_key=True, default=generate_uuid)
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    
    recommendation_type = Column(String(50), nullable=False)
    title = Column(String(500), nullable=False)
    description = Column(Text, nullable=True)
    
    agent_name = Column(String(255), nullable=True)
    model = Column(String(100), nullable=True)
    alternative_model = Column(String(100), nullable=True)
    
    # Calculated savings at time of recommendation
    estimated_monthly_savings = Column(Float, default=0.0)
    estimated_savings_percent = Column(Float, default=0.0)
    
    # Metrics snapshot at recommendation time
    metrics_snapshot = Column(JSON, nullable=True)
    
    # User interaction tracking
    status = Column(String(20), default="pending")  # pending, implemented, dismissed, expired
    user_feedback = Column(Text, nullable=True)
    implemented_at = Column(DateTime(timezone=True), nullable=True)
    dismissed_at = Column(DateTime(timezone=True), nullable=True)
    
    # Outcome tracking (populated after implementation)
    actual_savings = Column(Float, nullable=True)
    outcome_measured_at = Column(DateTime(timezone=True), nullable=True)
    
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=True)
    
    __table_args__ = (
        Index("idx_recommendations_project", "project_id", "created_at"),
        Index("idx_recommendations_status", "project_id", "status"),
    )
    
    def __repr__(self):
        return f"<OptimizationRecommendation {self.recommendation_type} - {self.title[:30]}>"


class BudgetThresholdAlert(Base):
    """
    Stores deduplicated budget threshold crossings per project and month.
    """

    __tablename__ = "budget_threshold_alerts"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    project_id = Column(String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)

    # Monthly period key in UTC, e.g. "2026-03"
    period_key = Column(String(7), nullable=False)
    threshold_percent = Column(Float, nullable=False)

    spent_amount = Column(Float, nullable=False)
    budget_amount = Column(Float, nullable=False)
    utilization_percent = Column(Float, nullable=False)

    triggered_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_budget_alerts_project_time", "project_id", "triggered_at"),
        Index(
            "uq_budget_alerts_project_period_threshold",
            "project_id",
            "period_key",
            "threshold_percent",
            unique=True,
        ),
    )

    def __repr__(self):
        return (
            f"<BudgetThresholdAlert {self.project_id} {self.period_key} "
            f"{self.threshold_percent}%>"
        )


class Notification(Base):
    """
    Per-user in-app notification.

    Used for budget alerts, member invitations, and other user-facing events.
    Deletion is cascade-tied to the recipient user.
    """

    __tablename__ = "notifications"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)

    # Coarse category, e.g. "budget_threshold", "budget_hard_cap", "member_invite".
    type = Column(String(50), nullable=False)
    severity = Column(String(20), nullable=False, default="info")  # info, warning, critical

    title = Column(String(255), nullable=False)
    body = Column(Text, nullable=True)
    link = Column(String(512), nullable=True)

    # Optional project association so the UI can filter / link to the project.
    project_id = Column(String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=True)

    # Free-form payload for clients that want richer context (utilization %, etc.).
    payload = Column(JSON, nullable=True)

    is_read = Column(Boolean, default=False, nullable=False)
    read_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_notifications_user_created", "user_id", "created_at"),
        Index("idx_notifications_user_unread", "user_id", "is_read"),
    )

    def __repr__(self):
        return f"<Notification {self.type} for {self.user_id} read={self.is_read}>"


class ProjectBaseline(Base):
    """
    Statistical baselines for anomaly detection.
    Stores rolling averages and standard deviations per agent/model.
    """
    
    __tablename__ = "project_baselines"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    
    agent_name = Column(String(255), nullable=True)
    model = Column(String(100), nullable=True)
    
    # Cost baselines
    avg_cost_per_call = Column(Float, default=0.0)
    stddev_cost_per_call = Column(Float, default=0.0)
    
    # Token baselines
    avg_input_tokens = Column(Float, default=0.0)
    stddev_input_tokens = Column(Float, default=0.0)
    avg_output_tokens = Column(Float, default=0.0)
    stddev_output_tokens = Column(Float, default=0.0)
    
    # Latency baselines
    avg_latency_ms = Column(Float, default=0.0)
    stddev_latency_ms = Column(Float, default=0.0)
    p95_latency_ms = Column(Float, default=0.0)
    
    # Call frequency
    avg_daily_calls = Column(Float, default=0.0)
    stddev_daily_calls = Column(Float, default=0.0)
    
    # Error rate
    avg_error_rate = Column(Float, default=0.0)
    
    # Sample info
    sample_count = Column(Integer, default=0)
    sample_days = Column(Integer, default=0)
    
    last_calculated_at = Column(DateTime(timezone=True), server_default=func.now())
    
    __table_args__ = (
        Index("idx_baselines_project", "project_id"),
        Index("idx_baselines_lookup", "project_id", "agent_name", "model"),
    )
    
    def __repr__(self):
        return f"<ProjectBaseline {self.project_id} - {self.agent_name}/{self.model}>"


class SessionName(Base):
    """What a session is called, when the client chose to say.

    A coding agent titles each chat. The title belongs to the session, not to
    any call in it, and is usually written after the first calls were already
    sent -- so it is stored once here rather than on every event. For a coding
    agent the session id is also the run's trace id, so one row names both.
    """

    __tablename__ = "session_names"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    # Matches Event.session_id's width.
    session_id = Column(String(255), nullable=False)
    name = Column(String(255), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("project_id", "session_id", name="uq_session_name_project_session"),
    )


class LimitDecision(Base):
    """One decision an SDK took before a call or a tool, against the project's
    runtime limits. A call it refused never reached the provider, so it is
    recorded here and not as an Event; a call it let through, switched or
    warned about is an Event as usual, plus a row here."""

    __tablename__ = "limit_decisions"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    project_id = Column(String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    # The SDK's id for the event the decision travelled in, for dedup on retry.
    event_id = Column(String(64), nullable=True)
    agent_name = Column(String(255), nullable=False)
    # paused | model | budget | run_cost | tool | read_only | tool_calls
    rule = Column(String(20), nullable=False)
    # blocked | downgraded | warned | observed
    action = Column(String(20), nullable=False)
    model = Column(String(255), nullable=True)
    fallback_model = Column(String(255), nullable=True)
    tool_name = Column(String(255), nullable=True)
    trace_id = Column(String(64), nullable=True)
    # What the refused or switched call would have cost, estimated by the SDK
    # before it ran. Zero for observed and warned calls, which did run.
    cost_avoided_usd = Column(Float, nullable=False, default=0.0)
    detail = Column(String(500), nullable=True)
    timestamp = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_limit_decisions_project_time", "project_id", "timestamp"),
        Index("idx_limit_decisions_event", "project_id", "event_id"),
    )


class AgentToolInventory(Base):
    """Tools an agent can call, reported by the SDK from the ``tools`` it sends
    the provider, before any of them has run. Names only: never a schema or
    a description."""

    __tablename__ = "agent_tool_inventory"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    project_id = Column(String(36), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    agent_name = Column(String(255), nullable=False)
    tool_name = Column(String(255), nullable=False)
    first_seen = Column(DateTime(timezone=True), nullable=False)
    last_seen = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("project_id", "agent_name", "tool_name", name="uq_tool_inventory"),
        Index("idx_tool_inventory_project", "project_id"),
    )


class TraceOutcome(Base):
    """How one run ended. Separate from events: an outcome belongs to the run,
    not to any single call in it."""

    __tablename__ = "trace_outcomes"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    # Must match Event.trace_id's width -- see the note there.
    trace_id = Column(String(64), nullable=False)

    workflow = Column(String(255), nullable=True)
    success = Column(Boolean, nullable=False, default=True)
    label = Column(String(255), nullable=True)

    recorded_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        # One outcome per run; a re-send updates rather than duplicates.
        UniqueConstraint("project_id", "trace_id", name="uq_outcome_project_trace"),
        Index("idx_outcomes_project_workflow", "project_id", "workflow", "recorded_at"),
    )

    def __repr__(self):
        return f"<TraceOutcome {self.trace_id} success={self.success}>"


class AgentGuardrail(Base):
    """Declared policy for one agent: permitted tools, read-only, permitted
    models and per-run limits. Compliance is judged against observed events
    -- deliberately separate from Event.success, which measures call outcome."""

    __tablename__ = "agent_guardrails"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    agent_name = Column(String(255), nullable=False)

    # NULL = any tool permitted; [] = no tool calls permitted.
    allowed_tools = Column(JSON, nullable=True)
    read_only = Column(Boolean, nullable=False, default=False)
    # NULL = any model permitted.
    allowed_models = Column(JSON, nullable=True)
    # Per-run limits, judged over calls that share a trace_id. NULL = no limit.
    max_tool_calls_per_run = Column(Integer, nullable=True)
    max_cost_per_run_usd = Column(Float, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)
    # What an SDK does, before the call, when the call breaks this guardrail:
    # observe (record only), warn, block, or downgrade (call fallback_model
    # instead). Existing rules start as observe, so upgrading the SDK never
    # starts refusing calls nobody asked it to refuse.
    mode = Column(String(20), nullable=False, default="observe")
    fallback_model = Column(String(255), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint("project_id", "agent_name", name="uq_guardrail_project_agent"),
        Index("idx_guardrails_project", "project_id"),
    )

    def __repr__(self):
        return f"<AgentGuardrail {self.project_id} - {self.agent_name}>"


class ToolAccessTag(Base):
    """Project-level read/write tag for a tool name. Read-only agent
    guardrails use it to decide whether an observed tool call is a breach;
    an untagged tool is 'unknown', never silently a breach or a pass."""

    __tablename__ = "tool_access_tags"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    tool_name = Column(String(255), nullable=False)
    access = Column(String(10), nullable=False, default="read")  # 'read' | 'write'

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint("project_id", "tool_name", name="uq_tooltag_project_tool"),
        Index("idx_tooltags_project", "project_id"),
    )

    def __repr__(self):
        return f"<ToolAccessTag {self.project_id} - {self.tool_name}={self.access}>"


class DocsFeedback(Base):
    """One "Was this page helpful?" vote from the public documentation.
    Anonymous by design: a page path and a yes/no, nothing about the voter."""

    __tablename__ = "docs_feedback"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    page = Column(String(255), nullable=False)
    helpful = Column(Boolean, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (Index("idx_docs_feedback_page", "page", "created_at"),)

    def __repr__(self):
        return f"<DocsFeedback {self.page} helpful={self.helpful}>"


class PriceWatch(Base):
    """A public subscription to price and retirement changes for a few models.

    Double opt-in: a request only sets ``pending_models`` and a one-time
    ``confirm_token``; nothing is watched, and no digest is sent, until the
    address owner confirms. ``token`` is the stable manage/unsubscribe token
    every digest links to. ``snapshot`` holds the last rates and retirement
    date the subscriber was told about, per model, so each change is sent once.
    """

    __tablename__ = "price_watches"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    email = Column(String(320), nullable=False, unique=True)
    models = Column(JSON, nullable=False, default=list)
    pending_models = Column(JSON, nullable=True)
    token = Column(String(64), nullable=False, unique=True)
    confirm_token = Column(String(64), nullable=True, unique=True)
    confirm_sent_at = Column(DateTime(timezone=True), nullable=True)
    confirmed_at = Column(DateTime(timezone=True), nullable=True)
    snapshot = Column(JSON, nullable=True)
    last_notified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    def __repr__(self):
        return f"<PriceWatch {len(self.models or [])} models confirmed={self.confirmed_at is not None}>"


class InputPatternCache(Base):
    """
    Stores hashed input patterns for caching opportunity detection.
    Uses a hash of normalized input to find duplicate/similar queries.
    """
    
    __tablename__ = "input_pattern_cache"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(String(36), ForeignKey("projects.id"), nullable=False)
    
    agent_name = Column(String(255), nullable=False)
    input_hash = Column(String(64), nullable=False)  # SHA256 of normalized input
    
    occurrence_count = Column(Integer, default=1)
    first_seen_at = Column(DateTime(timezone=True), server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), server_default=func.now())
    
    # Cost impact
    total_cost_for_pattern = Column(Float, default=0.0)
    avg_cost_per_occurrence = Column(Float, default=0.0)
    
    __table_args__ = (
        Index("idx_patterns_project_agent", "project_id", "agent_name"),
        Index("idx_patterns_hash", "project_id", "input_hash"),
        Index("idx_patterns_count", "project_id", "occurrence_count"),
    )
    
    def __repr__(self):
        return f"<InputPatternCache {self.agent_name} - {self.occurrence_count} occurrences>"


class Feedback(Base):
    """
    User feedback and requests.

    Supports feature requests, bug reports, model requests, and general feedback.
    """

    __tablename__ = "feedback"

    id = Column(String(36), primary_key=True, default=generate_uuid)

    user_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    user_email = Column(String(255), nullable=True)
    user_name = Column(String(255), nullable=True)

    type = Column(String(50), nullable=False)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=False)

    model_name = Column(String(255), nullable=True)
    model_provider = Column(String(100), nullable=True)

    # Mapped to column "metadata" in the DB; attribute renamed to dodge
    # SQLAlchemy's reserved Base.metadata namespace.
    type_metadata = Column("metadata", JSON, nullable=True)
    attachments = Column(JSON, nullable=True)
    environment = Column(String(50), nullable=True)  # e.g. production, staging, local
    client_metadata = Column(JSON, nullable=True)     # SDK version, OS, browser, etc.
    is_confidential = Column(Boolean, default=False, nullable=False)
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(Text, nullable=True)

    status = Column(String(50), default="open", nullable=False)
    priority = Column(String(50), default="medium", nullable=False)

    upvotes = Column(Integer, default=0, nullable=False)

    admin_response = Column(Text, nullable=True)
    admin_responded_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    comments = relationship("FeedbackComment", back_populates="feedback", cascade="all, delete-orphan")
    upvote_entries = relationship("FeedbackUpvote", back_populates="feedback", cascade="all, delete-orphan")

    __table_args__ = (
        Index("idx_feedback_type", "type"),
        Index("idx_feedback_status", "status"),
        Index("idx_feedback_priority", "priority"),
        Index("idx_feedback_created", "created_at"),
        Index("idx_feedback_upvotes", "upvotes"),
        Index("idx_feedback_user", "user_id"),
    )

    def __repr__(self):
        return f"<Feedback {self.type} - {self.title[:30]}>"


class FeedbackUpvote(Base):
    """Tracks upvotes for feedback items (prevents duplicates)."""

    __tablename__ = "feedback_upvotes"

    feedback_id = Column(String(36), ForeignKey("feedback.id", ondelete="CASCADE"), primary_key=True)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    feedback = relationship("Feedback", back_populates="upvote_entries")

    __table_args__ = (
        Index("idx_feedback_upvotes_user", "user_id"),
    )


class FeedbackComment(Base):
    """Comments on feedback items."""

    __tablename__ = "feedback_comments"

    id = Column(String(36), primary_key=True, default=generate_uuid)

    feedback_id = Column(String(36), ForeignKey("feedback.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    user_name = Column(String(255), nullable=True)

    comment = Column(Text, nullable=False)
    is_admin = Column(Boolean, default=False)
    is_internal = Column(Boolean, default=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    feedback = relationship("Feedback", back_populates="comments")

    __table_args__ = (
        Index("idx_feedback_comments_feedback", "feedback_id", "created_at"),
    )


class FeedbackEvent(Base):
    """
    Audit trail for feedback lifecycle changes.

    Every status change, priority change, or admin action emits
    an immutable event record for full traceability.
    """

    __tablename__ = "feedback_events"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    feedback_id = Column(String(36), ForeignKey("feedback.id", ondelete="CASCADE"), nullable=False)

    event_type = Column(String(50), nullable=False)  # status_change, priority_change, admin_note
    old_value = Column(JSON, nullable=True)
    new_value = Column(JSON, nullable=True)
    actor_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_feedback_events_feedback", "feedback_id", "created_at"),
    )

    def __repr__(self):
        return f"<FeedbackEvent {self.event_type} on {self.feedback_id}>"


class AdminActivityLog(Base):
    """
    Immutable audit trail for all admin-initiated actions.

    Every admin operation (user toggle, project freeze, feedback update,
    key rotation, email dispatch, etc.) is recorded here for compliance
    and operational visibility.
    """

    __tablename__ = "admin_activity_log"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    admin_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    action_type = Column(String(100), nullable=False)  # e.g. user_disabled, project_frozen, feedback_updated
    target_type = Column(String(50), nullable=True)     # user, project, feedback, system
    target_id = Column(String(36), nullable=True)

    details = Column(JSON, nullable=True)  # Serialized change details
    ip_address = Column(String(45), nullable=True)
    user_agent = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_admin_log_admin", "admin_id", "created_at"),
        Index("idx_admin_log_action", "action_type", "created_at"),
        Index("idx_admin_log_target", "target_type", "target_id"),
    )

    def __repr__(self):
        return f"<AdminActivityLog {self.action_type} by {self.admin_id}>"


class PricingSyncLog(Base):
    """
    Detailed audit trail for pricing sync operations.

    Captures every sync (LiteLLM / OpenRouter) with full change breakdown:
    new models added, prices changed, capabilities updated, and errors.
    """

    __tablename__ = "pricing_sync_log"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    admin_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    source = Column(String(50), nullable=False)  # litellm, openrouter
    status = Column(String(20), nullable=False)   # ok, error, partial

    models_created = Column(Integer, default=0)
    models_updated = Column(Integer, default=0)
    models_skipped = Column(Integer, default=0)

    # Detailed change records stored as JSON arrays
    new_models = Column(JSON, nullable=True)          # [{model, provider, input_price, output_price, ...}]
    price_changes = Column(JSON, nullable=True)       # [{model, old_input, new_input, change_pct, ...}]
    capability_changes = Column(JSON, nullable=True)  # [{model, change, old, new}]

    error_message = Column(Text, nullable=True)
    duration_ms = Column(Integer, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("idx_sync_log_source", "source", "created_at"),
    )

    def __repr__(self):
        return f"<PricingSyncLog {self.source} - {self.status} at {self.created_at}>"


class UserMilestone(Base):
    """
    Records of milestone achievements for users.

    Each row is an immutable record of a milestone a user has earned,
    such as being among the first N registrants or reaching usage
    thresholds.
    """

    __tablename__ = "user_milestones"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)

    milestone_type = Column(String(100), nullable=False)  # signup_position, first_event, power_user, etc.
    milestone_name = Column(String(255), nullable=False)
    milestone_description = Column(Text, nullable=True)

    achieved_at = Column(DateTime(timezone=True), server_default=func.now())
    notified = Column(Boolean, default=False)

    metadata_json = Column("metadata", JSON, nullable=True)

    __table_args__ = (
        Index("idx_user_milestones_user", "user_id", "achieved_at"),
        Index("idx_user_milestones_type", "user_id", "milestone_type"),
    )

    def __repr__(self):
        return f"<UserMilestone {self.milestone_type} for {self.user_id}>"


class DemoSession(Base):
    """
    Anonymous demo-mode usage tracking.

    One row per demo session (browser-generated UUID). The demo itself runs
    entirely client-side; the dashboard fire-and-forgets pings here so the
    admin panel can report demo adoption and demo -> signup conversion.
    No PII is stored beyond a referrer string and user agent.
    """

    __tablename__ = "demo_sessions"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    # Client-generated session id (UUID from localStorage).
    session_id = Column(String(64), unique=True, nullable=False)

    # Where the visitor entered the demo from (hero, navbar, login, direct...).
    source = Column(String(50), nullable=True)
    referrer = Column(String(512), nullable=True)
    user_agent = Column(String(512), nullable=True)

    page_views = Column(Integer, default=0, nullable=False)
    # Pages visited, e.g. ["/dashboard", "/optimizations"].
    pages = Column(JSON, nullable=True)

    signup_clicked = Column(Boolean, default=False, nullable=False)
    converted = Column(Boolean, default=False, nullable=False)
    converted_at = Column(DateTime(timezone=True), nullable=True)

    started_at = Column(DateTime(timezone=True), server_default=func.now())
    last_seen_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_demo_sessions_started", "started_at"),
        Index("idx_demo_sessions_converted", "converted"),
    )

    def __repr__(self):
        return f"<DemoSession {self.session_id} views={self.page_views} converted={self.converted}>"
