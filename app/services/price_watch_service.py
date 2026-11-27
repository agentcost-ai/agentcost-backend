"""
Model price watches.

A visitor names a few models and an email address; once they confirm, they get
one email whenever a watched model's rates move, a retirement date is
announced or moved, a retirement is 30 days away, or the model leaves the
catalogue. Each subscriber's ``snapshot`` records what they were last told, so
every change is sent exactly once no matter how often the job runs.
"""

from __future__ import annotations

import logging
import secrets
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.db_models import ModelPricing, PriceWatch
from . import email_service

logger = logging.getLogger(__name__)

# A rate move smaller than this is upstream rounding, not news.
PRICE_CHANGE_THRESHOLD = 0.01
# Remind this many days before a model retires.
RETIREMENT_REMINDER_DAYS = 30
# One confirmation email per address per this window, however often it asks.
CONFIRM_RESEND_AFTER = timedelta(minutes=10)


class UnknownModels(ValueError):
    def __init__(self, names: list[str]):
        super().__init__(", ".join(names))
        self.names = names


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _state(row: ModelPricing) -> dict:
    return {
        "input": row.input_price_per_1k,
        "output": row.output_price_per_1k,
        "deprecation_date": row.deprecation_date,
    }


async def _active_rows(db: AsyncSession, names: list[str]) -> dict[str, ModelPricing]:
    if not names:
        return {}
    rows = (
        await db.execute(
            select(ModelPricing).where(
                ModelPricing.model_name.in_(names), ModelPricing.is_active.is_(True)
            )
        )
    ).scalars().all()
    return {r.model_name: r for r in rows}


async def request_watch(db: AsyncSession, email: str, models: list[str]) -> bool:
    """Record a request and send the confirmation email.

    Returns whether an email was sent (False when one went out moments ago).
    The response to the caller never depends on whether the address was
    already subscribed, so the endpoint cannot be used to probe addresses.
    """
    rows = await _active_rows(db, models)
    unknown = [m for m in models if m not in rows]
    if unknown:
        raise UnknownModels(unknown)

    email = email.strip().lower()
    watch = (await db.execute(select(PriceWatch).where(PriceWatch.email == email))).scalar_one_or_none()
    if watch is None:
        watch = PriceWatch(email=email, models=[], token=secrets.token_urlsafe(32))
        db.add(watch)

    sent_at = _aware(watch.confirm_sent_at)
    recently = sent_at is not None and _now() - sent_at < CONFIRM_RESEND_AFTER
    watch.pending_models = list(models)
    if recently and watch.confirm_token:
        await db.commit()
        return False

    watch.confirm_token = secrets.token_urlsafe(32)
    watch.confirm_sent_at = _now()
    await db.commit()
    await email_service.send_price_watch_confirm_email(
        email, models=list(models), confirm_token=watch.confirm_token
    )
    return True


async def confirm_watch(db: AsyncSession, confirm_token: str) -> PriceWatch | None:
    """Apply the pending model list. Baselines new models at today's rates."""
    watch = (
        await db.execute(select(PriceWatch).where(PriceWatch.confirm_token == confirm_token))
    ).scalar_one_or_none()
    if watch is None:
        return None

    models = list(watch.pending_models or watch.models or [])
    rows = await _active_rows(db, models)
    snapshot = dict(watch.snapshot or {})
    for name in models:
        if name not in snapshot and name in rows:
            snapshot[name] = _state(rows[name])
    # Forget models no longer watched, so re-adding one later re-baselines it.
    snapshot = {k: v for k, v in snapshot.items() if k in models}

    watch.models = models
    watch.pending_models = None
    watch.confirm_token = None
    watch.snapshot = snapshot
    if watch.confirmed_at is None:
        watch.confirmed_at = _now()
    await db.commit()
    return watch


async def unsubscribe(db: AsyncSession, token: str) -> bool:
    watch = (await db.execute(select(PriceWatch).where(PriceWatch.token == token))).scalar_one_or_none()
    if watch is None:
        return False
    await db.delete(watch)
    await db.commit()
    return True


def _moved(old: float | None, new: float | None) -> bool:
    if old is None or new is None:
        return old != new
    if old == 0:
        return new != 0
    return abs(new - old) / old > PRICE_CHANGE_THRESHOLD


def _diff(name: str, before: dict | None, row: ModelPricing | None, today: date) -> tuple[list[dict], dict | None]:
    """Changes for one model, and the snapshot entry to keep afterwards."""
    if row is None:
        if before is not None and not before.get("gone"):
            return [{"model": name, "kind": "removed", "detail": "No longer listed by its provider."}], {**before, "gone": True}
        return [], before

    now = _state(row)
    if before is None or before.get("gone"):
        # First sight (or back after leaving): baseline silently.
        return [], now

    changes: list[dict] = []
    if _moved(before.get("input"), now["input"]) or _moved(before.get("output"), now["output"]):
        up = (now["input"] or 0) + (now["output"] or 0) > (before.get("input") or 0) + (before.get("output") or 0)
        changes.append({
            "model": name,
            "kind": "price",
            "detail": "Price went up." if up else "Price went down.",
            "old_input": before.get("input"),
            "new_input": now["input"],
            "old_output": before.get("output"),
            "new_output": now["output"],
        })

    dep = now["deprecation_date"]
    reminded = before.get("reminded") if dep == before.get("deprecation_date") else False
    if dep and dep != before.get("deprecation_date"):
        verb = "moved to" if before.get("deprecation_date") else "announced for"
        changes.append({"model": name, "kind": "retirement", "detail": f"Retirement {verb} {dep}."})
    elif not dep and before.get("deprecation_date"):
        changes.append({"model": name, "kind": "retirement", "detail": "Retirement date withdrawn."})

    if dep and not reminded:
        try:
            days = (date.fromisoformat(dep) - today).days
        except ValueError:
            days = None
        if days is not None and 0 <= days <= RETIREMENT_REMINDER_DAYS:
            changes.append({
                "model": name,
                "kind": "retiring",
                "detail": "Retires today." if days == 0 else f"Retires in {days} day{'s' if days != 1 else ''}, on {dep}.",
            })
            reminded = True

    return changes, {**now, "reminded": bool(reminded)}


async def run_price_watch_digest(db: AsyncSession, today: date | None = None) -> int:
    """Email every confirmed subscriber whose models changed. Returns emails sent."""
    today = today or _now().date()
    watches = (
        await db.execute(select(PriceWatch).where(PriceWatch.confirmed_at.is_not(None)))
    ).scalars().all()
    if not watches:
        return 0

    names = sorted({m for w in watches for m in (w.models or [])})
    rows = await _active_rows(db, names)

    sent = 0
    for watch in watches:
        snapshot = dict(watch.snapshot or {})
        changes: list[dict] = []
        for name in watch.models or []:
            found, keep = _diff(name, snapshot.get(name), rows.get(name), today)
            changes.extend(found)
            if keep is not None:
                snapshot[name] = keep
        if changes:
            ok = await email_service.send_price_watch_digest_email(
                watch.email, changes=changes, token=watch.token
            )
            if not ok:
                # Keep the old snapshot so the same changes go out next time.
                logger.warning("Price watch digest not sent; will retry next run")
                continue
            watch.last_notified_at = _now()
            sent += 1
        # A new dict, so SQLAlchemy sees the JSON column change.
        watch.snapshot = snapshot
    await db.commit()
    if sent:
        logger.info("Price watch: sent %d digest(s)", sent)
    return sent
