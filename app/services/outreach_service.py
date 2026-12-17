"""
Lifecycle email service

Owns the email-verification policy and every lifecycle email AgentCost sends
to account holders:

    verify_reminder  account email   unconfirmed N days after signup
    verify_final     account email   N days before the confirmation deadline
    activation       product email   no data received N days after signup
    check_in         product email   N days after signup: how is it going?
    reengagement     product email   no activity for N days

Account email always reaches the user. Product email carries an unsubscribe
link and a one-click List-Unsubscribe header, and is never sent to someone
who opted out.

Automatic sending is opt-in per campaign and only reaches accounts whose
trigger moment falls after the campaign was switched on, so enabling one
never mails the existing user base in one go. Admins reach existing accounts
deliberately, through manual sends.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..models.db_models import Event, Project
from ..models.outreach_models import OutreachCampaign, OutreachSend, OutreachSettings
from ..models.user_models import User
from .email_service import send_lifecycle_email
from .email_templates.lifecycle import get_lifecycle_email_html

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Campaign catalogue
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CampaignDef:
    kind: str
    name: str
    description: str
    trigger: str  # human description of {n}, for the admin UI
    product: bool  # product email: unsubscribable, skips opted-out users
    cta: Optional[str]  # verify | quickstart | dashboard | None
    delay_days: int
    max_delay_days: int
    subject: str
    body: str
    cta_label: Optional[str]
    needs_reply_to: bool = False


# Order is priority: when one run could send a user several emails, the
# frequency cap lets only the first through.
CAMPAIGNS: dict[str, CampaignDef] = {
    d.kind: d
    for d in (
        CampaignDef(
            kind="verify_final",
            name="Final confirmation notice",
            description="Last reminder before the dashboard asks an unconfirmed account to confirm. Only sent while the verification policy is on.",
            trigger="{n} days before the confirmation deadline",
            product=False,
            cta="verify",
            delay_days=1,
            max_delay_days=30,
            subject="Please confirm your email address by {deadline}",
            body=(
                "Hi {first_name},\n\n"
                "The email address on your AgentCost account, {email}, has not been confirmed yet. "
                "From {deadline}, we'll ask you to confirm it before you continue to the dashboard.\n\n"
                "Nothing else changes. Your projects, API keys and history stay exactly as they are, "
                "and data from your SDK continues to be recorded."
            ),
            cta_label="Confirm email address",
        ),
        CampaignDef(
            kind="verify_reminder",
            name="Confirmation reminder",
            description="A reminder for accounts that have not confirmed their email address.",
            trigger="{n} days after signup",
            product=False,
            cta="verify",
            delay_days=2,
            max_delay_days=60,
            subject="Confirm your email address for AgentCost",
            body=(
                "Hi {first_name},\n\n"
                "Your AgentCost account for {email} is ready, but the email address hasn't been confirmed yet.\n\n"
                "Confirming takes one click. It lets you accept invitations from your team "
                "and makes sure account notices, such as budget alerts, reach you."
            ),
            cta_label="Confirm email address",
        ),
        CampaignDef(
            kind="activation",
            name="Getting started",
            description="For accounts that have not sent any data yet. Points them to the SDK quickstart.",
            trigger="{n} days after signup, if no data has been received",
            product=True,
            cta="quickstart",
            delay_days=3,
            max_delay_days=90,
            subject="Send your first trace to AgentCost",
            body=(
                "Hi {first_name},\n\n"
                "Your AgentCost project is set up and ready, but it hasn't received any data yet. "
                "Installing the SDK takes a few minutes, and your first traced call appears in the dashboard straight away.\n\n"
                "From there you'll see what each agent, model and run costs, and where spend can come down.\n\n"
                "If anything is getting in the way, reply to this email and our team will help you get set up."
            ),
            cta_label="Open the quickstart",
            needs_reply_to=True,
        ),
        CampaignDef(
            kind="check_in",
            name="Check-in",
            description="Asks how AgentCost is working and whether anything is in the way. Replies go to your reply-to address.",
            trigger="{n} days after signup",
            product=True,
            cta=None,
            delay_days=10,
            max_delay_days=180,
            subject="How is AgentCost working for you?",
            body=(
                "Hi {first_name},\n\n"
                "We'd like to hear how AgentCost is working for you so far.\n\n"
                "Is anything unclear, missing, or not working the way you expected? "
                "Reply to this email with whatever is on your mind. Our team reads every reply, "
                "and what you tell us shapes what we build next."
            ),
            cta_label=None,
            needs_reply_to=True,
        ),
        CampaignDef(
            kind="reengagement",
            name="Welcome back",
            description="For accounts that have not signed in for a while.",
            trigger="{n} days without activity",
            product=True,
            cta="dashboard",
            delay_days=21,
            max_delay_days=365,
            subject="Your AgentCost workspace is ready when you are",
            body=(
                "Hi {first_name},\n\n"
                "It's been a little while since you last signed in to AgentCost. "
                "Your projects and history are exactly where you left them, and model pricing "
                "is kept current automatically, so your cost figures stay accurate.\n\n"
                "If something stopped you from using AgentCost, reply and let us know. "
                "We'd like to put it right."
            ),
            cta_label="Open dashboard",
            needs_reply_to=True,
        ),
    )
}

VERIFY_KINDS = {"verify_reminder", "verify_final"}
CUSTOM_KIND = "custom"

PLACEHOLDERS = {
    "first_name": "Recipient's first name, or \"there\"",
    "email": "Recipient's email address",
    "deadline": "Confirmation deadline, e.g. December 24, 2026 (final notice only)",
    "days_left": "Whole days until the deadline (final notice only)",
}
_DEADLINE_ONLY = {"deadline", "days_left"}
_PLACEHOLDER = re.compile(r"\{([a-zA-Z_]+)\}")

RESTRICTED_DETAIL = (
    "Please confirm your email address to continue. We've sent a confirmation "
    "link to your inbox. Your projects and incoming data are unaffected."
)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """SQLite and legacy Postgres columns return naive datetimes; they are UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def format_date(dt: datetime) -> str:
    return f"{dt:%B} {dt.day}, {dt.year}"


def first_name(user: User) -> str:
    name = (user.name or "").strip()
    return name.split()[0] if name else "there"


def is_product(kind: str) -> bool:
    return kind == CUSTOM_KIND or CAMPAIGNS[kind].product


# ---------------------------------------------------------------------------
# Settings and campaigns
# ---------------------------------------------------------------------------


async def get_outreach_settings(db: AsyncSession) -> OutreachSettings:
    row = await db.get(OutreachSettings, 1)
    if row is None:
        row = OutreachSettings(
            id=1,
            verification_required=False,
            verification_grace_days=7,
            daily_send_limit=200,
            min_hours_between_emails=48,
        )
        try:
            async with db.begin_nested():
                db.add(row)
        except IntegrityError:  # another request created it first
            row = await db.get(OutreachSettings, 1)
    return row


async def get_campaigns(db: AsyncSession) -> dict[str, OutreachCampaign]:
    rows = {r.kind: r for r in (await db.execute(select(OutreachCampaign))).scalars()}
    missing = [d for k, d in CAMPAIGNS.items() if k not in rows]
    if missing:
        try:
            async with db.begin_nested():
                for d in missing:
                    db.add(OutreachCampaign(
                        kind=d.kind,
                        enabled=False,
                        delay_days=d.delay_days,
                        subject=d.subject,
                        body=d.body,
                        cta_label=d.cta_label,
                    ))
        except IntegrityError:  # another request seeded them first
            pass
        rows = {r.kind: r for r in (await db.execute(select(OutreachCampaign))).scalars()}
    return rows


def validate_copy(kind: str, subject: str, body: str, cta_label: Optional[str]) -> None:
    """Raise ValueError with an admin-readable message if the copy can't be sent."""
    if not subject.strip():
        raise ValueError("Subject can't be empty.")
    if len(subject) > 200:
        raise ValueError("Keep the subject under 200 characters.")
    if not body.strip():
        raise ValueError("Message can't be empty.")
    if len(body) > 5000:
        raise ValueError("Keep the message under 5,000 characters.")
    if cta_label is not None and len(cta_label) > 60:
        raise ValueError("Keep the button label under 60 characters.")
    used = set(_PLACEHOLDER.findall(subject + "\n" + body))
    unknown = sorted(used - PLACEHOLDERS.keys())
    if unknown:
        raise ValueError(
            "Unknown placeholder "
            + ", ".join("{" + u + "}" for u in unknown)
            + ". Available: "
            + ", ".join("{" + p + "}" for p in PLACEHOLDERS)
            + "."
        )
    if kind != "verify_final" and used & _DEADLINE_ONLY:
        raise ValueError(
            "{deadline} and {days_left} are only available in the final confirmation notice."
        )


# ---------------------------------------------------------------------------
# Verification policy
# ---------------------------------------------------------------------------


def compute_deadline(settings: OutreachSettings, user: User) -> Optional[datetime]:
    """When an unconfirmed account must confirm, or None if it never has to."""
    if user.email_verified or user.is_superuser:
        return None
    override = _aware(getattr(user, "verification_deadline_override", None))
    if override is not None:
        return override if settings.verification_required else None
    if not settings.verification_required:
        return None
    start = _aware(user.created_at) or _now()
    since = _aware(settings.verification_enforced_since)
    if since is not None and since > start:
        start = since
    return start + timedelta(days=settings.verification_grace_days)


async def verification_state(
    db: AsyncSession, user: User
) -> tuple[Optional[datetime], bool]:
    """(deadline, restricted_now) for the user under the current policy."""
    if user.email_verified or user.is_superuser:
        return None, False
    settings = await get_outreach_settings(db)
    deadline = compute_deadline(settings, user)
    return deadline, deadline is not None and _now() >= deadline


# ---------------------------------------------------------------------------
# Unsubscribe links
# ---------------------------------------------------------------------------


def _unsubscribe_secret() -> bytes:
    return ("email-preferences:" + get_settings().secret_key).encode()


def unsubscribe_token(user_id: str) -> str:
    return hmac.new(_unsubscribe_secret(), user_id.encode(), hashlib.sha256).hexdigest()[:40]


def check_unsubscribe_token(user_id: str, token: str) -> bool:
    return hmac.compare_digest(unsubscribe_token(user_id), token or "")


def preferences_url(user_id: str) -> str:
    base = get_settings().frontend_url.rstrip("/")
    return f"{base}/email-preferences?u={user_id}&t={unsubscribe_token(user_id)}"


def _unsubscribe_headers(user_id: str) -> dict[str, str]:
    api = get_settings().public_api_url.rstrip("/")
    if api:
        url = f"{api}/v1/email-preferences/unsubscribe?u={user_id}&t={unsubscribe_token(user_id)}"
        return {
            "List-Unsubscribe": f"<{url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
    return {"List-Unsubscribe": f"<{preferences_url(user_id)}>"}


# ---------------------------------------------------------------------------
# Sender
# ---------------------------------------------------------------------------


def sending_domain() -> str:
    """The domain verified with Resend, taken from the system sender."""
    return get_settings().resend_sender_email.rpartition("@")[2].lower()


def validate_sender(from_email: str) -> None:
    """A lifecycle sender must be on the verified domain, or Resend rejects it."""
    domain = sending_domain()
    if from_email.rpartition("@")[2].lower() != domain:
        raise ValueError(f"Use an address on {domain}, the domain verified for sending.")


def sender_for(settings: OutreachSettings) -> Optional[str]:
    """The From value for lifecycle emails, or None for the system sender."""
    if not settings.from_email:
        return None
    name = (settings.from_name or get_settings().resend_sender_name).replace('"', "")
    return f"{name} <{settings.from_email}>"


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _fill(text: str, values: dict[str, str]) -> str:
    return _PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), text)


def _values(user: User, deadline: Optional[datetime]) -> dict[str, str]:
    values = {"first_name": first_name(user), "email": user.email}
    if deadline is not None:
        values["deadline"] = format_date(deadline)
        values["days_left"] = str(max(0, math.ceil((deadline - _now()).total_seconds() / 86400)))
    return values


def _cta_url(kind: str, verify_link: Optional[str]) -> Optional[str]:
    base = get_settings().frontend_url.rstrip("/")
    target = None if kind == CUSTOM_KIND else CAMPAIGNS[kind].cta
    if target == "verify":
        return verify_link
    if target == "quickstart":
        return f"{base}/docs/sdk"
    if target == "dashboard":
        return f"{base}/dashboard"
    return None


@dataclass
class Rendered:
    subject: str
    html: str
    headers: dict[str, str]


def render_email(
    kind: str,
    user: User,
    *,
    subject: str,
    body: str,
    cta_label: Optional[str],
    deadline: Optional[datetime],
    verify_link: Optional[str],
) -> Rendered:
    values = _values(user, deadline)
    product = is_product(kind)
    url = _cta_url(kind, verify_link)
    html = get_lifecycle_email_html(
        body=_fill(body, values),
        cta_label=cta_label if url else None,
        cta_url=url,
        reason=(
            "You're receiving this because you have an AgentCost account."
            if product
            else f"You're receiving this because an AgentCost account was created with {user.email}."
        ),
        unsubscribe_url=preferences_url(user.id) if product else None,
    )
    return Rendered(
        subject=_fill(subject, values)[:200],
        html=html,
        headers=_unsubscribe_headers(user.id) if product else {},
    )


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def skip_reason(
    kind: str, user: User, settings: OutreachSettings
) -> Optional[str]:
    """Why this user must not receive this email, or None if they may."""
    if not user.is_active or user.is_deleted:
        return "Account is disabled or deleted"
    if kind in VERIFY_KINDS and user.email_verified:
        return "Email already confirmed"
    if kind == "verify_final" and compute_deadline(settings, user) is None:
        return "No confirmation deadline (verification policy is off)"
    if is_product(kind) and user.product_emails_opted_out_at is not None:
        return "Unsubscribed from product emails"
    return None


async def send_one(
    db: AsyncSession,
    user: User,
    kind: str,
    *,
    settings: OutreachSettings,
    subject: str,
    body: str,
    cta_label: Optional[str],
    trigger: str,
    dedupe_key: str,
    admin_id: Optional[str] = None,
) -> str:
    """Send one lifecycle email and record it. Returns sent, failed or duplicate.

    The record is committed before the email goes out: the unique
    (user, dedupe_key) constraint is what stops two workers sending the same
    automatic email twice.
    """
    deadline = compute_deadline(settings, user)
    values = _values(user, deadline)
    record = OutreachSend(
        user_id=user.id,
        kind=kind,
        trigger=trigger,
        dedupe_key=dedupe_key,
        subject=_fill(subject, values)[:200],
        status="sending",
        admin_id=admin_id,
    )
    # Savepoint, not a full rollback: a rollback would expire every object
    # in the session, and the cron loop keeps using them after a duplicate.
    try:
        async with db.begin_nested():
            db.add(record)
    except IntegrityError:
        return "duplicate"
    await db.commit()

    verify_link = None
    if kind in VERIFY_KINDS:
        # A fresh token: the copy says only the most recent link works.
        from .auth_service import AuthService

        token = await AuthService(db).regenerate_verification_token(user.id)
        if token is None:  # confirmed in the meantime
            record.status = "failed"
            await db.commit()
            return "failed"
        base = get_settings().frontend_url.rstrip("/")
        verify_link = f"{base}/auth/verify-email?token={token}"

    rendered = render_email(
        kind, user,
        subject=subject, body=body, cta_label=cta_label,
        deadline=deadline, verify_link=verify_link,
    )
    ok = await send_lifecycle_email(
        user.email,
        rendered.subject,
        rendered.html,
        reply_to=settings.reply_to_email or None,
        headers=rendered.headers or None,
        sender=sender_for(settings),
    )
    record.status = "sent" if ok else "failed"
    if ok and kind in VERIFY_KINDS:
        user.email_verification_sent_at = _now()
    await db.commit()
    return record.status


async def send_manual(
    db: AsyncSession,
    *,
    users: Iterable[User],
    kind: str,
    subject: str,
    body: str,
    cta_label: Optional[str],
    admin_id: str,
) -> dict:
    """Admin-initiated send to chosen users. Skips anyone the email doesn't fit."""
    settings = await get_outreach_settings(db)
    sent, failed, skipped = [], [], []
    for user in users:
        reason = skip_reason(kind, user, settings)
        if reason:
            skipped.append({"user_id": user.id, "email": user.email, "reason": reason})
            continue
        status = await send_one(
            db, user, kind,
            settings=settings, subject=subject, body=body, cta_label=cta_label,
            trigger="manual", dedupe_key=f"manual:{uuid.uuid4()}", admin_id=admin_id,
        )
        (sent if status == "sent" else failed).append({"user_id": user.id, "email": user.email})
    return {"sent": sent, "failed": failed, "skipped": skipped}


# ---------------------------------------------------------------------------
# Automatic sending (cron)
# ---------------------------------------------------------------------------

_CANDIDATES_PER_RUN = 500


def _eligible_users():
    return select(User).where(
        User.is_active == True,  # noqa: E712
        User.is_deleted == False,  # noqa: E712
        User.is_superuser == False,  # noqa: E712
    )


def _not_sent(key: str):
    return ~exists().where(
        and_(OutreachSend.user_id == User.id, OutreachSend.dedupe_key == key)
    )


def _has_data():
    return exists().where(
        and_(
            Project.owner_id == User.id,
            exists().where(Event.project_id == Project.id),
        )
    )


async def _candidates(
    db: AsyncSession,
    kind: str,
    campaign: OutreachCampaign,
    settings: OutreachSettings,
    now: datetime,
) -> list[tuple[User, str]]:
    delay = timedelta(days=campaign.delay_days)
    enabled_at = _aware(campaign.enabled_at) or now
    q = _eligible_users()

    if kind in ("verify_reminder", "activation", "check_in"):
        # Trigger = signup + delay, and must fall after the campaign went live.
        q = q.where(User.created_at <= now - delay, User.created_at >= enabled_at - delay)
        q = q.where(_not_sent(kind))
        if kind == "verify_reminder":
            q = q.where(User.email_verified == False)  # noqa: E712
        else:
            q = q.where(User.product_emails_opted_out_at.is_(None))
        if kind == "activation":
            q = q.where(~_has_data())
        users = (await db.execute(q.limit(_CANDIDATES_PER_RUN))).scalars().all()
        return [(u, kind) for u in users]

    if kind == "verify_final":
        if not settings.verification_required:
            return []
        users = (
            await db.execute(q.where(User.email_verified == False).limit(_CANDIDATES_PER_RUN))  # noqa: E712
        ).scalars().all()
        out = []
        for u in users:
            deadline = compute_deadline(settings, u)
            if deadline is None:
                continue
            trigger = deadline - delay
            if trigger <= now < deadline and trigger >= enabled_at:
                # Keyed on the deadline: an extension earns a fresh notice.
                out.append((u, f"verify_final:{deadline:%Y%m%d}"))
        return await _drop_already_sent(db, out)

    if kind == "reengagement":
        last_seen = func.coalesce(User.last_active_at, User.last_login_at)
        q = q.where(
            User.product_emails_opted_out_at.is_(None),
            last_seen.is_not(None),
            last_seen <= now - delay,
            last_seen >= enabled_at - delay,
        )
        users = (await db.execute(q.limit(_CANDIDATES_PER_RUN))).scalars().all()
        out = []
        for u in users:
            seen = _aware(u.last_active_at or u.last_login_at)
            # One per absence: coming back and leaving again earns another.
            out.append((u, f"reengagement:{seen:%Y%m%d}"))
        return await _drop_already_sent(db, out)

    return []


async def _drop_already_sent(
    db: AsyncSession, pairs: list[tuple[User, str]]
) -> list[tuple[User, str]]:
    if not pairs:
        return []
    keys = {(u.id, k) for u, k in pairs}
    rows = await db.execute(
        select(OutreachSend.user_id, OutreachSend.dedupe_key).where(
            OutreachSend.user_id.in_([u for u, _ in keys]),
            OutreachSend.dedupe_key.in_([k for _, k in keys]),
        )
    )
    done = {(r.user_id, r.dedupe_key) for r in rows}
    return [(u, k) for u, k in pairs if (u.id, k) not in done]


async def run_automatic(db: AsyncSession) -> int:
    """Send every automatic lifecycle email that is due. Returns how many went out."""
    campaigns = await get_campaigns(db)
    active = [k for k in CAMPAIGNS if campaigns[k].enabled]
    if not active:
        await db.commit()
        return 0
    settings = await get_outreach_settings(db)
    await db.commit()
    now = _now()

    sent_today = (
        await db.execute(
            select(func.count(OutreachSend.id)).where(
                OutreachSend.trigger == "auto",
                OutreachSend.status != "failed",
                OutreachSend.created_at >= now - timedelta(hours=24),
            )
        )
    ).scalar() or 0
    budget = settings.daily_send_limit - sent_today
    if budget <= 0:
        logger.info("Lifecycle emails: daily limit of %d reached", settings.daily_send_limit)
        return 0

    # Frequency cap across all kinds, manual sends included.
    recent = set(
        (
            await db.execute(
                select(OutreachSend.user_id).where(
                    OutreachSend.status != "failed",
                    OutreachSend.created_at >= now - timedelta(hours=settings.min_hours_between_emails),
                )
            )
        ).scalars()
    )

    total = 0
    for kind in active:
        if budget <= 0:
            break
        campaign = campaigns[kind]
        if CAMPAIGNS[kind].needs_reply_to and not settings.reply_to_email:
            continue
        for user, key in await _candidates(db, kind, campaign, settings, now):
            if budget <= 0:
                break
            if user.id in recent or skip_reason(kind, user, settings):
                continue
            status = await send_one(
                db, user, kind,
                settings=settings, subject=campaign.subject, body=campaign.body,
                cta_label=campaign.cta_label, trigger="auto", dedupe_key=key,
            )
            if status == "duplicate":
                continue
            recent.add(user.id)
            budget -= 1
            if status == "sent":
                total += 1

    if total:
        logger.info("Lifecycle emails: sent %d automatic email(s)", total)
    return total


# ---------------------------------------------------------------------------
# Admin overview
# ---------------------------------------------------------------------------


async def overview_stats(db: AsyncSession, settings: OutreachSettings) -> dict:
    now = _now()
    unverified = (
        await db.execute(_eligible_users().where(User.email_verified == False))  # noqa: E712
    ).scalars().all()
    restricted = soon = 0
    for u in unverified:
        deadline = compute_deadline(settings, u)
        if deadline is None:
            continue
        if now >= deadline:
            restricted += 1
        elif deadline - now <= timedelta(days=7):
            soon += 1

    opted_out = (
        await db.execute(
            select(func.count(User.id)).where(User.product_emails_opted_out_at.is_not(None))
        )
    ).scalar() or 0

    by_kind = {
        r.kind: r.n
        for r in await db.execute(
            select(OutreachSend.kind, func.count(OutreachSend.id).label("n"))
            .where(OutreachSend.status == "sent", OutreachSend.created_at >= now - timedelta(days=30))
            .group_by(OutreachSend.kind)
        )
    }
    return {
        "unverified_accounts": len(unverified),
        "restricted_now": restricted,
        "restricting_within_7_days": soon,
        "opted_out": opted_out,
        "sent_last_30_days": by_kind,
    }
