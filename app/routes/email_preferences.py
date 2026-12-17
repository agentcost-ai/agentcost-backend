"""
Email preferences (public, signed links)

Every product email links here with ``u`` (user id) and ``t`` (an HMAC of it),
so a recipient can manage their preferences without signing in.

    GET  /v1/email-preferences?u=&t=              current state, for the page
    POST /v1/email-preferences/unsubscribe?u=&t=  one-click (RFC 8058) and page
    POST /v1/email-preferences/resubscribe?u=&t=  undo from the page

Unsubscribing only stops product email (onboarding, check-ins, re-engagement).
Account email (confirmation, password reset, budget alerts) is unaffected.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..models.user_models import User
from ..services.outreach_service import check_unsubscribe_token

router = APIRouter(prefix="/v1/email-preferences", tags=["Email preferences"])


def _mask(email: str) -> str:
    local, _, domain = email.partition("@")
    shown = local[:2] if len(local) > 2 else local[:1]
    return f"{shown}{'•' * max(1, len(local) - len(shown))}@{domain}"


async def _user(db: AsyncSession, u: str, t: str) -> User:
    # Same answer for a wrong token and an unknown id: the link is either
    # valid or it isn't, and ids are not confirmed to strangers.
    user = await db.get(User, u) if check_unsubscribe_token(u, t) else None
    if user is None or user.is_deleted:
        raise HTTPException(status_code=404, detail="This link is not valid.")
    return user


def _state(user: User) -> dict:
    return {
        "email": _mask(user.email),
        "product_emails": user.product_emails_opted_out_at is None,
    }


@router.get("")
async def get_preferences(
    u: str = Query(...), t: str = Query(...), db: AsyncSession = Depends(get_db)
):
    """Show whether the signed link's owner receives product emails (address masked)."""
    return _state(await _user(db, u, t))


@router.post("/unsubscribe")
async def unsubscribe(
    u: str = Query(...), t: str = Query(...), db: AsyncSession = Depends(get_db)
):
    """Stop product emails. Accepts the one-click POST from mail clients (RFC 8058)."""
    user = await _user(db, u, t)
    if user.product_emails_opted_out_at is None:
        user.product_emails_opted_out_at = datetime.now(timezone.utc)
        await db.commit()
    return _state(user)


@router.post("/resubscribe")
async def resubscribe(
    u: str = Query(...), t: str = Query(...), db: AsyncSession = Depends(get_db)
):
    """Resume product emails, undoing an unsubscribe."""
    user = await _user(db, u, t)
    if user.product_emails_opted_out_at is not None:
        user.product_emails_opted_out_at = None
        await db.commit()
    return _state(user)
