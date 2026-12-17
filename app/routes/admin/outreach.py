"""
Admin: email verification policy and lifecycle emails.

    GET  /outreach                         policy, sending rules, campaigns, stats
    PUT  /outreach/settings                verification policy and sending rules
    PUT  /outreach/campaigns/{kind}        copy, timing, automatic on/off
    POST /outreach/campaigns/{kind}/reset  restore the default copy
    POST /outreach/preview                 render an email without sending it
    POST /outreach/test                    send an email to the signed-in admin
    POST /outreach/send                    send to chosen users now
    GET  /outreach/sends                   history of lifecycle emails
    GET  /outreach/users/{id}              one user's verification state and history
    POST /outreach/users/{id}/extend       give an unconfirmed user more time
    POST /outreach/users/{id}/verify       confirm a user's email by hand
"""

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ...config import get_settings
from ...database import get_db
from ...models.outreach_models import OutreachSend
from ...models.user_models import User
from ...services import outreach_service as svc
from ...services.admin_service import log_admin_action
from ...services.email_service import send_lifecycle_email
from ._deps import require_superuser

router = APIRouter()

MAX_RECIPIENTS = 200


def _iso(dt: Optional[datetime]) -> Optional[str]:
    dt = svc._aware(dt)
    return dt.isoformat() if dt else None


def _client(request: Request) -> dict:
    return {
        "ip_address": request.client.host if request.client else None,
        "user_agent": request.headers.get("user-agent"),
    }


def _campaign_out(row, d: svc.CampaignDef) -> dict:
    return {
        "kind": d.kind,
        "name": d.name,
        "description": d.description,
        "trigger": d.trigger,
        "category": "product" if d.product else "account",
        "has_button": d.cta is not None,
        "needs_reply_to": d.needs_reply_to,
        "max_delay_days": d.max_delay_days,
        "enabled": row.enabled,
        "enabled_at": _iso(row.enabled_at),
        "delay_days": row.delay_days,
        "subject": row.subject,
        "body": row.body,
        "cta_label": row.cta_label,
        "is_default_copy": (
            row.subject == d.subject and row.body == d.body and row.cta_label == d.cta_label
        ),
        "updated_at": _iso(row.updated_at),
    }


def _settings_out(s) -> dict:
    return {
        "verification_required": s.verification_required,
        "verification_grace_days": s.verification_grace_days,
        "verification_enforced_since": _iso(s.verification_enforced_since),
        "from_name": s.from_name,
        "from_email": s.from_email,
        "default_from": f"{get_settings().resend_sender_name} <{get_settings().resend_sender_email}>",
        "sending_domain": svc.sending_domain(),
        "reply_to_email": s.reply_to_email,
        "daily_send_limit": s.daily_send_limit,
        "min_hours_between_emails": s.min_hours_between_emails,
    }


@router.get("/outreach")
async def get_outreach(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """Verification policy, sending rules, every lifecycle email and summary counts."""
    settings = await svc.get_outreach_settings(db)
    campaigns = await svc.get_campaigns(db)
    stats = await svc.overview_stats(db, settings)
    await db.commit()
    return {
        "settings": _settings_out(settings),
        "campaigns": [_campaign_out(campaigns[k], d) for k, d in svc.CAMPAIGNS.items()],
        "placeholders": [{"key": k, "description": v} for k, v in svc.PLACEHOLDERS.items()],
        "stats": stats,
    }


class SettingsUpdate(BaseModel):
    verification_required: Optional[bool] = None
    verification_grace_days: Optional[int] = Field(None, ge=1, le=90)
    from_name: Optional[str] = Field(None, max_length=100)
    from_email: Optional[EmailStr] = None
    clear_from: bool = False
    reply_to_email: Optional[EmailStr] = None
    clear_reply_to: bool = False
    daily_send_limit: Optional[int] = Field(None, ge=1, le=5000)
    min_hours_between_emails: Optional[int] = Field(None, ge=1, le=720)


@router.put("/outreach/settings")
async def update_settings(
    body: SettingsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """Change the verification policy or sending rules. Switching the policy on starts every existing account's grace period now."""
    s = await svc.get_outreach_settings(db)
    before = _settings_out(s)

    if body.verification_required is not None and body.verification_required != s.verification_required:
        s.verification_required = body.verification_required
        # Starting the clock now is what gives existing accounts a full grace
        # period instead of restricting them the moment this is switched on.
        s.verification_enforced_since = datetime.now(timezone.utc) if body.verification_required else None
    if body.verification_grace_days is not None:
        s.verification_grace_days = body.verification_grace_days
    if body.clear_from:
        s.from_email = None
        s.from_name = None
    elif body.from_email is not None:
        try:
            svc.validate_sender(str(body.from_email))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        s.from_email = str(body.from_email).lower()
    if body.from_name is not None and not body.clear_from:
        s.from_name = body.from_name.strip() or None
    if body.clear_reply_to:
        s.reply_to_email = None
    elif body.reply_to_email is not None:
        s.reply_to_email = str(body.reply_to_email)
    if body.daily_send_limit is not None:
        s.daily_send_limit = body.daily_send_limit
    if body.min_hours_between_emails is not None:
        s.min_hours_between_emails = body.min_hours_between_emails
    s.updated_by_id = admin.id

    after = _settings_out(s)
    await log_admin_action(
        db, admin_id=admin.id, action_type="outreach_settings_updated",
        target_type="system", target_id="outreach",
        details={k: {"from": before[k], "to": after[k]} for k in after if before[k] != after[k]},
        **_client(request),
    )
    await db.commit()
    return _settings_out(s)


class CampaignUpdate(BaseModel):
    enabled: Optional[bool] = None
    delay_days: Optional[int] = Field(None, ge=1)
    subject: Optional[str] = None
    body: Optional[str] = None
    cta_label: Optional[str] = None


def _definition(kind: str) -> svc.CampaignDef:
    d = svc.CAMPAIGNS.get(kind)
    if d is None:
        raise HTTPException(status_code=404, detail="Unknown email type")
    return d


@router.put("/outreach/campaigns/{kind}")
async def update_campaign(
    kind: str,
    body: CampaignUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """Edit a lifecycle email's copy and timing, or switch its automatic sending on or off."""
    d = _definition(kind)
    row = (await svc.get_campaigns(db))[kind]
    settings = await svc.get_outreach_settings(db)

    subject = body.subject if body.subject is not None else row.subject
    text = body.body if body.body is not None else row.body
    cta = row.cta_label
    if body.cta_label is not None and d.cta is not None:
        cta = body.cta_label.strip() or d.cta_label
    try:
        svc.validate_copy(kind, subject, text, cta)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    if body.delay_days is not None:
        if body.delay_days > d.max_delay_days:
            raise HTTPException(status_code=422, detail=f"Choose at most {d.max_delay_days} days.")
        if kind == "verify_final" and body.delay_days >= settings.verification_grace_days:
            raise HTTPException(
                status_code=422,
                detail=f"The final notice must go out within the {settings.verification_grace_days}-day grace period.",
            )
        row.delay_days = body.delay_days

    if body.enabled is True and not row.enabled:
        if d.needs_reply_to and not settings.reply_to_email:
            raise HTTPException(
                status_code=422,
                detail="This email asks people to reply. Set a reply-to address under Sending rules first.",
            )
        row.enabled_at = datetime.now(timezone.utc)
    if body.enabled is not None:
        row.enabled = body.enabled

    changed = {
        k: v for k, v in body.model_dump(exclude_none=True).items() if k not in ("body",)
    }
    if body.body is not None:
        changed["body_changed"] = True
    row.subject, row.body, row.cta_label = subject.strip(), text.strip(), cta
    row.updated_by_id = admin.id

    await log_admin_action(
        db, admin_id=admin.id, action_type="outreach_campaign_updated",
        target_type="system", target_id=kind, details=changed, **_client(request),
    )
    await db.commit()
    await db.refresh(row)  # updated_at is set by the database on update
    return _campaign_out(row, d)


@router.post("/outreach/campaigns/{kind}/reset")
async def reset_campaign(
    kind: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """Restore a lifecycle email's default wording."""
    d = _definition(kind)
    row = (await svc.get_campaigns(db))[kind]
    row.subject, row.body, row.cta_label = d.subject, d.body, d.cta_label
    row.updated_by_id = admin.id
    await log_admin_action(
        db, admin_id=admin.id, action_type="outreach_campaign_reset",
        target_type="system", target_id=kind, details=None, **_client(request),
    )
    await db.commit()
    await db.refresh(row)  # updated_at is set by the database on update
    return _campaign_out(row, d)


class ComposeBody(BaseModel):
    kind: str  # a campaign kind, or "custom"
    subject: str
    body: str
    cta_label: Optional[str] = None


def _check_compose(c: ComposeBody) -> Optional[str]:
    if c.kind != svc.CUSTOM_KIND:
        d = _definition(c.kind)
        cta = ((c.cta_label or "").strip() or d.cta_label) if d.cta else None
    else:
        cta = None
    try:
        svc.validate_copy(c.kind, c.subject, c.body, cta)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return cta


async def _require_reply_to(db: AsyncSession, kind: str) -> None:
    d = svc.CAMPAIGNS.get(kind)
    if d is not None and d.needs_reply_to:
        if not (await svc.get_outreach_settings(db)).reply_to_email:
            raise HTTPException(
                status_code=422,
                detail="This email asks people to reply. Set a reply-to address under Sending rules first.",
            )


class PreviewBody(ComposeBody):
    user_id: Optional[str] = None


@router.post("/outreach/preview")
async def preview(
    c: PreviewBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """Render exactly what a recipient would get. Uses the admin as a stand-in
    recipient when no user is given, with a sample deadline for the final notice."""
    cta = _check_compose(c)
    settings = await svc.get_outreach_settings(db)
    user = admin
    if c.user_id:
        user = await db.get(User, c.user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
    deadline = svc.compute_deadline(settings, user) if user is not admin else None
    if deadline is None and c.kind == "verify_final":
        deadline = datetime.now(timezone.utc) + timedelta(days=max(1, settings.verification_grace_days))
    base = get_settings().frontend_url.rstrip("/")
    rendered = svc.render_email(
        c.kind, user,
        subject=c.subject, body=c.body, cta_label=cta, deadline=deadline,
        verify_link=f"{base}/auth/verify-email?token=preview",
    )
    await db.commit()
    return {"subject": rendered.subject, "html": rendered.html, "recipient": user.email}


@router.post("/outreach/test")
async def send_test(
    c: ComposeBody,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """Send the email to the signed-in admin. Not recorded as a send."""
    cta = _check_compose(c)
    settings = await svc.get_outreach_settings(db)
    deadline = None
    if c.kind == "verify_final":
        deadline = datetime.now(timezone.utc) + timedelta(days=max(1, settings.verification_grace_days))
    base = get_settings().frontend_url.rstrip("/")
    rendered = svc.render_email(
        c.kind, admin,
        subject=c.subject, body=c.body, cta_label=cta, deadline=deadline,
        verify_link=f"{base}/auth/verify-email?token=test",
    )
    ok = await send_lifecycle_email(
        admin.email, f"[Test] {rendered.subject}", rendered.html,
        reply_to=settings.reply_to_email or None,
        sender=svc.sender_for(settings),
    )
    await db.commit()
    if not ok:
        raise HTTPException(status_code=502, detail="The test email could not be sent. Check the Resend configuration.")
    return {"recipient": admin.email}


class SendBody(ComposeBody):
    user_ids: list[str] = Field(..., min_length=1)


@router.post("/outreach/send")
async def send_now(
    c: SendBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """Send a lifecycle email or a custom message to chosen users now. Users it does not apply to are skipped and reported."""
    cta = _check_compose(c)
    await _require_reply_to(db, c.kind)
    ids = list(dict.fromkeys(c.user_ids))
    if len(ids) > MAX_RECIPIENTS:
        raise HTTPException(status_code=422, detail=f"Send to at most {MAX_RECIPIENTS} people at a time.")
    users = (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()
    result = await svc.send_manual(
        db, users=users, kind=c.kind, subject=c.subject.strip(), body=c.body.strip(),
        cta_label=cta, admin_id=admin.id,
    )
    await log_admin_action(
        db, admin_id=admin.id, action_type="outreach_sent",
        target_type="user", target_id=ids[0] if len(ids) == 1 else None,
        details={
            "kind": c.kind, "subject": c.subject[:200],
            "sent": len(result["sent"]), "failed": len(result["failed"]),
            "skipped": len(result["skipped"]),
        },
        **_client(request),
    )
    await db.commit()
    return result


@router.get("/outreach/sends")
async def list_sends(
    kind: Optional[str] = Query(None),
    user_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """History of lifecycle emails, newest first."""
    q = select(OutreachSend, User.email).join(User, User.id == OutreachSend.user_id)
    if kind:
        q = q.where(OutreachSend.kind == kind)
    if user_id:
        q = q.where(OutreachSend.user_id == user_id)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar() or 0
    rows = await db.execute(q.order_by(desc(OutreachSend.created_at)).limit(limit).offset(offset))
    return {
        "items": [
            {
                "id": s.id,
                "user_id": s.user_id,
                "email": email,
                "kind": s.kind,
                "trigger": s.trigger,
                "subject": s.subject,
                "status": s.status,
                "created_at": _iso(s.created_at),
            }
            for s, email in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


async def _user_or_404(db: AsyncSession, user_id: str) -> User:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user


async def _user_state(db: AsyncSession, user: User) -> dict:
    settings = await svc.get_outreach_settings(db)
    deadline, restricted = await svc.verification_state(db, user)
    return {
        "user_id": user.id,
        "email_verified": user.email_verified,
        "verification_deadline": _iso(deadline),
        "verification_required": restricted,
        "deadline_overridden": user.verification_deadline_override is not None,
        "policy_enabled": settings.verification_required,
        "verification_sent_at": _iso(user.email_verification_sent_at),
        "product_emails_opted_out_at": _iso(user.product_emails_opted_out_at),
    }


@router.get("/outreach/users/{user_id}")
async def user_state(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """One user's confirmation deadline, restriction state and email preference."""
    user = await _user_or_404(db, user_id)
    state = await _user_state(db, user)
    await db.commit()
    return state


class ExtendBody(BaseModel):
    days: int = Field(..., ge=1, le=90)


@router.post("/outreach/users/{user_id}/extend")
async def extend_deadline(
    user_id: str,
    body: ExtendBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """Give an unconfirmed user more days to confirm, counted from today or their current deadline, whichever is later."""
    user = await _user_or_404(db, user_id)
    if user.email_verified:
        raise HTTPException(status_code=409, detail="This email address is already confirmed.")
    settings = await svc.get_outreach_settings(db)
    if not settings.verification_required:
        raise HTTPException(status_code=409, detail="The verification policy is off, so there is no deadline to extend.")
    now = datetime.now(timezone.utc)
    current = svc.compute_deadline(settings, user) or now
    user.verification_deadline_override = max(current, now) + timedelta(days=body.days)
    await log_admin_action(
        db, admin_id=admin.id, action_type="verification_deadline_extended",
        target_type="user", target_id=user.id,
        details={"days": body.days, "new_deadline": _iso(user.verification_deadline_override)},
        **_client(request),
    )
    await db.commit()
    return await _user_state(db, user)


@router.post("/outreach/users/{user_id}/verify")
async def verify_by_hand(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_superuser),
):
    """Confirm an address the admin has checked out of band (support ticket,
    known customer). Recorded in the audit log under the admin's name."""
    user = await _user_or_404(db, user_id)
    if user.email_verified:
        raise HTTPException(status_code=409, detail="This email address is already confirmed.")
    user.email_verified = True
    user.email_verification_token = None
    user.verification_deadline_override = None
    await log_admin_action(
        db, admin_id=admin.id, action_type="email_verified_by_admin",
        target_type="user", target_id=user.id, details={"email": user.email},
        **_client(request),
    )
    await db.commit()
    return await _user_state(db, user)
