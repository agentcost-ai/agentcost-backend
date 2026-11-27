"""
AgentCost Backend - Model price watch routes

Public, no credentials: anyone can ask to be emailed about a model's price and
retirement changes. Double opt-in, and every response is the same whether or
not the address is already subscribed. The global rate limiter applies, plus a
per-address limit on confirmation emails.
"""

import time
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_db
from ..models.schemas import PriceWatchConfirmed, PriceWatchRequest, PriceWatchToken
from ..services import price_watch_service as svc

router = APIRouter(prefix="/v1/watch", tags=["Price alerts"])

_attempts: dict[str, list[float]] = defaultdict(list)
_MAX_PER_HOUR = 5


def _limit(key: str) -> None:
    now = time.monotonic()
    recent = [t for t in _attempts[key] if now - t < 3600]
    if len(recent) >= _MAX_PER_HOUR:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests. Try again later.")
    recent.append(now)
    _attempts[key] = recent


def _mask(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:1]}{'•' * max(len(name) - 1, 1)}@{domain}"


@router.post("", status_code=status.HTTP_202_ACCEPTED)
async def request_price_watch(payload: PriceWatchRequest, db: AsyncSession = Depends(get_db)):
    """Ask for alerts on up to 20 models. A confirmation email is sent first."""
    _limit(payload.email.lower())
    try:
        await svc.request_watch(db, payload.email, payload.models)
    except svc.UnknownModels as e:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Not in the price catalogue: {', '.join(e.names)}",
        )
    return {"status": "check_your_email"}


@router.post("/confirm", response_model=PriceWatchConfirmed)
async def confirm_price_watch(payload: PriceWatchToken, db: AsyncSession = Depends(get_db)):
    """Confirm a request with the one-time token from the confirmation email."""
    watch = await svc.confirm_watch(db, payload.token)
    if watch is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This link has expired or was already used.")
    return PriceWatchConfirmed(email=_mask(watch.email), models=watch.models)


@router.post("/unsubscribe", status_code=status.HTTP_204_NO_CONTENT)
async def unsubscribe_price_watch(payload: PriceWatchToken, db: AsyncSession = Depends(get_db)):
    """Idempotent: an unknown or already-used token is not an error."""
    await svc.unsubscribe(db, payload.token)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
