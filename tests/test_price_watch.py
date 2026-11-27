"""Model price watches: double opt-in, one email per change, clean unsubscribe."""

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.models.db_models import ModelPricing, PriceWatch
from app.routes import price_watch as price_watch_routes
from app.services.price_watch_service import run_price_watch_digest


@pytest.fixture(autouse=True)
def _email_on(monkeypatch):
    """_send skips everything without a key; give it a fake one so the
    conftest capture (which replaces the real send) sees each email."""
    import resend

    monkeypatch.setattr(resend, "api_key", "re_test_key")


@pytest.fixture(autouse=True)
def _clear_route_limit():
    price_watch_routes._attempts.clear()
    yield
    price_watch_routes._attempts.clear()


@pytest.fixture
async def catalogue(test_session):
    rows = [
        ModelPricing(model_name="claude-sonnet-5-5", provider="anthropic", input_price_per_1k=0.002, output_price_per_1k=0.01),
        ModelPricing(model_name="gpt-5.4-nano", provider="openai", input_price_per_1k=0.0002, output_price_per_1k=0.00125),
    ]
    test_session.add_all(rows)
    await test_session.commit()
    return {r.model_name: r for r in rows}


async def _watch(test_session, email="dev@example.com") -> PriceWatch:
    test_session.expire_all()
    return (await test_session.execute(select(PriceWatch).where(PriceWatch.email == email))).scalar_one()


async def _subscribe(client, test_session, models=("claude-sonnet-5-5",), email="dev@example.com"):
    client.headers.pop("Authorization", None)
    r = await client.post("/v1/watch", json={"email": email, "models": list(models)})
    assert r.status_code == 202, r.text
    token = (await _watch(test_session, email)).confirm_token
    r = await client.post("/v1/watch/confirm", json={"token": token})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.asyncio
async def test_unknown_model_is_rejected(client: AsyncClient, catalogue):
    client.headers.pop("Authorization", None)
    r = await client.post("/v1/watch", json={"email": "dev@example.com", "models": ["claude-sonnet-5-5", "no-such-model"]})
    assert r.status_code == 422
    assert "no-such-model" in r.text


@pytest.mark.asyncio
async def test_nothing_is_watched_until_confirmed(client: AsyncClient, test_session, catalogue, sent_emails):
    client.headers.pop("Authorization", None)
    r = await client.post("/v1/watch", json={"email": "Dev@Example.com", "models": ["claude-sonnet-5-5"]})
    assert r.status_code == 202

    watch = await _watch(test_session)
    assert watch.models == []
    assert watch.confirmed_at is None
    assert len(sent_emails) == 1
    assert sent_emails[0]["to"] == ["dev@example.com"]
    assert watch.confirm_token in sent_emails[0]["html"]

    assert await run_price_watch_digest(test_session) == 0


@pytest.mark.asyncio
async def test_confirm_applies_models_and_token_is_single_use(client: AsyncClient, test_session, catalogue):
    body = await _subscribe(client, test_session)
    assert body["models"] == ["claude-sonnet-5-5"]
    assert body["email"].endswith("@example.com") and "dev@" not in body["email"]

    watch = await _watch(test_session)
    assert watch.confirm_token is None
    assert watch.snapshot["claude-sonnet-5-5"]["input"] == 0.002

    r = await client.post("/v1/watch/confirm", json={"token": "x" * 43})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_a_price_change_is_emailed_once(client: AsyncClient, test_session, catalogue, sent_emails):
    await _subscribe(client, test_session)
    sent_emails.clear()

    assert await run_price_watch_digest(test_session) == 0  # nothing moved

    catalogue["claude-sonnet-5-5"].input_price_per_1k = 0.0015
    await test_session.commit()

    assert await run_price_watch_digest(test_session) == 1
    assert "claude-sonnet-5-5" in sent_emails[0]["subject"]
    assert "Price went down" in sent_emails[0]["html"]

    assert await run_price_watch_digest(test_session) == 0  # already told


@pytest.mark.asyncio
async def test_rounding_noise_is_not_a_change(client: AsyncClient, test_session, catalogue, sent_emails):
    await _subscribe(client, test_session)
    catalogue["claude-sonnet-5-5"].input_price_per_1k = 0.002 * 1.005
    await test_session.commit()
    assert await run_price_watch_digest(test_session) == 0


@pytest.mark.asyncio
async def test_retirement_is_announced_then_reminded_once(client: AsyncClient, test_session, catalogue, sent_emails):
    await _subscribe(client, test_session, models=("gpt-5.4-nano",))
    sent_emails.clear()

    catalogue["gpt-5.4-nano"].deprecation_date = "2027-04-01"
    await test_session.commit()

    assert await run_price_watch_digest(test_session, today=date(2026, 11, 23)) == 1
    assert "Retirement announced for 2027-04-01" in sent_emails[-1]["html"]

    assert await run_price_watch_digest(test_session, today=date(2027, 2, 1)) == 0  # 59 days out

    assert await run_price_watch_digest(test_session, today=date(2027, 3, 12)) == 1
    assert "Retires in 20 days" in sent_emails[-1]["html"]

    assert await run_price_watch_digest(test_session, today=date(2027, 3, 13)) == 0


@pytest.mark.asyncio
async def test_changing_models_needs_a_fresh_confirmation(client: AsyncClient, test_session, catalogue, sent_emails):
    await _subscribe(client, test_session)

    r = await client.post("/v1/watch", json={"email": "dev@example.com", "models": ["gpt-5.4-nano"]})
    assert r.status_code == 202
    watch = await _watch(test_session)
    assert watch.models == ["claude-sonnet-5-5"]  # unchanged until confirmed
    assert watch.pending_models == ["gpt-5.4-nano"]


@pytest.mark.asyncio
async def test_confirmation_emails_are_throttled(client: AsyncClient, test_session, catalogue, sent_emails):
    client.headers.pop("Authorization", None)
    for _ in range(3):
        r = await client.post("/v1/watch", json={"email": "dev@example.com", "models": ["claude-sonnet-5-5"]})
        assert r.status_code == 202
    assert len(sent_emails) == 1


@pytest.mark.asyncio
async def test_unsubscribe_removes_the_watch(client: AsyncClient, test_session, catalogue, sent_emails):
    await _subscribe(client, test_session)
    token = (await _watch(test_session)).token

    r = await client.post("/v1/watch/unsubscribe", json={"token": token})
    assert r.status_code == 204
    test_session.expire_all()
    assert (await test_session.execute(select(PriceWatch))).scalars().all() == []

    r = await client.post("/v1/watch/unsubscribe", json={"token": token})
    assert r.status_code == 204  # idempotent
