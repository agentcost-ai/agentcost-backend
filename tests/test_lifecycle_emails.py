"""
Email verification policy and lifecycle emails (admin-controlled).
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.outreach_models import OutreachCampaign, OutreachSend, OutreachSettings
from app.models.user_models import User
from app.services.auth_service import create_access_token, hash_password
from app.services.outreach_service import run_automatic, unsubscribe_token
from tests.conftest import TEST_API_KEY


def _bearer(user: User) -> dict:
    token, _ = create_access_token(user.id, user.email)
    return {"Authorization": f"Bearer {token}"}


async def _make_user(session, email: str, *, verified=False, superuser=False,
                     age_days=0, name="Dana Smith") -> User:
    user = User(
        id=str(uuid.uuid4()),
        email=email,
        password_hash=hash_password("Str0ng-passw0rd!"),
        name=name,
        is_active=True,
        is_deleted=False,
        is_superuser=superuser,
        email_verified=verified,
        auth_provider="email",
        created_at=datetime.now(timezone.utc) - timedelta(days=age_days),
    )
    session.add(user)
    await session.commit()
    return user


@pytest.fixture
async def admin(test_session):
    return await _make_user(test_session, "admin@agentcost.example", verified=True, superuser=True)


async def _settings(session) -> OutreachSettings:
    # Refresh only this row: expire_all would unload the users the test holds.
    stmt = select(OutreachSettings).execution_options(populate_existing=True)
    return (await session.execute(stmt)).scalar_one()


async def _turn_policy_on(client, admin, days=7):
    r = await client.put(
        "/v1/admin/outreach/settings",
        json={"verification_required": True, "verification_grace_days": days},
        headers=_bearer(admin),
    )
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------------------
# Verification policy
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_policy_is_off_by_default(client, test_session, admin):
    old = await _make_user(test_session, "old@corp.example", age_days=60)
    r = await client.get("/v1/projects", headers=_bearer(old))
    assert r.status_code == 200
    me = (await client.get("/v1/auth/me", headers=_bearer(old))).json()
    assert me["verification_deadline"] is None
    assert me["verification_required"] is False


@pytest.mark.asyncio
async def test_switching_policy_on_gives_existing_accounts_the_full_grace_period(
    client, test_session, admin
):
    old = await _make_user(test_session, "old@corp.example", age_days=60)
    await _turn_policy_on(client, admin, days=7)

    # Not locked out on the spot, even though signup was 60 days ago.
    assert (await client.get("/v1/projects", headers=_bearer(old))).status_code == 200
    me = (await client.get("/v1/auth/me", headers=_bearer(old))).json()
    deadline = datetime.fromisoformat(me["verification_deadline"])
    assert timedelta(days=6) < deadline - datetime.now(timezone.utc) <= timedelta(days=7)


@pytest.mark.asyncio
async def test_past_deadline_blocks_dashboard_but_not_auth_or_sdk(
    client, test_session, admin, test_project
):
    old = await _make_user(test_session, "late@corp.example", age_days=30)
    await _turn_policy_on(client, admin)
    s = await _settings(test_session)
    s.verification_enforced_since = datetime.now(timezone.utc) - timedelta(days=8)
    await test_session.commit()

    blocked = await client.get("/v1/projects", headers=_bearer(old))
    assert blocked.status_code == 403
    assert blocked.headers.get("x-agentcost-verification") == "required"

    me = await client.get("/v1/auth/me", headers=_bearer(old))
    assert me.status_code == 200 and me.json()["verification_required"] is True
    resend = await client.post(
        "/v1/auth/resend-verification", json={"email": old.email}, headers=_bearer(old)
    )
    assert resend.status_code == 204

    # SDK traffic authenticates with the project key and is never affected.
    sdk = await client.get(
        "/v1/analytics/overview", headers={"Authorization": f"Bearer {TEST_API_KEY}"}
    )
    assert sdk.status_code == 200

    # Verified users and admins are never restricted.
    ok = await _make_user(test_session, "ok@corp.example", verified=True, age_days=30)
    assert (await client.get("/v1/projects", headers=_bearer(ok))).status_code == 200


@pytest.mark.asyncio
async def test_admin_can_extend_or_confirm_by_hand(client, test_session, admin):
    late = await _make_user(test_session, "late@corp.example", age_days=30)
    await _turn_policy_on(client, admin)
    s = await _settings(test_session)
    s.verification_enforced_since = datetime.now(timezone.utc) - timedelta(days=8)
    await test_session.commit()
    assert (await client.get("/v1/projects", headers=_bearer(late))).status_code == 403

    r = await client.post(
        f"/v1/admin/outreach/users/{late.id}/extend", json={"days": 7}, headers=_bearer(admin)
    )
    assert r.status_code == 200, r.text
    assert r.json()["verification_required"] is False
    assert (await client.get("/v1/projects", headers=_bearer(late))).status_code == 200

    r = await client.post(f"/v1/admin/outreach/users/{late.id}/verify", headers=_bearer(admin))
    assert r.status_code == 200 and r.json()["email_verified"] is True


@pytest.mark.asyncio
async def test_admin_endpoints_require_superuser(client, test_session):
    user = await _make_user(test_session, "user@corp.example", verified=True)
    r = await client.get("/v1/admin/outreach", headers=_bearer(user))
    assert r.status_code == 403


# --------------------------------------------------------------------------
# Campaign editing
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_campaigns_start_off_with_finished_copy(client, admin):
    data = (await client.get("/v1/admin/outreach", headers=_bearer(admin))).json()
    kinds = [c["kind"] for c in data["campaigns"]]
    assert kinds == ["verify_final", "verify_reminder", "activation", "check_in", "reengagement"]
    assert all(c["enabled"] is False and c["is_default_copy"] for c in data["campaigns"])
    assert data["settings"]["verification_required"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload, message",
    [
        ({"body": "Hi {firstname}"}, "Unknown placeholder {firstname}"),
        ({"subject": "Confirm by {deadline}"}, "only available in the final"),
        ({"enabled": True}, "reply-to address"),
    ],
)
async def test_campaign_validation(client, admin, payload, message):
    r = await client.put(
        "/v1/admin/outreach/campaigns/check_in", json=payload, headers=_bearer(admin)
    )
    assert r.status_code == 422
    assert message in r.text


@pytest.mark.asyncio
async def test_edit_and_reset_copy(client, admin):
    h = _bearer(admin)
    r = await client.put(
        "/v1/admin/outreach/campaigns/activation",
        json={"subject": "Getting started, {first_name}", "delay_days": 5},
        headers=h,
    )
    assert r.status_code == 200 and r.json()["is_default_copy"] is False
    assert r.json()["delay_days"] == 5
    r = await client.post("/v1/admin/outreach/campaigns/activation/reset", headers=h)
    assert r.json()["is_default_copy"] is True


@pytest.mark.asyncio
async def test_preview_renders_placeholders_and_unsubscribe(client, admin):
    r = await client.post(
        "/v1/admin/outreach/preview",
        json={"kind": "check_in", "subject": "Hello {first_name}", "body": "Hi {first_name}, see https://agentcost.tech/docs"},
        headers=_bearer(admin),
    )
    assert r.status_code == 200
    out = r.json()
    assert out["subject"] == "Hello Dana"  # the admin stands in as recipient
    assert "Unsubscribe from product emails" in out["html"]
    assert 'href="https://agentcost.tech/docs"' in out["html"]


# --------------------------------------------------------------------------
# Manual sending
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_send_respects_who_each_email_fits(client, test_session, admin, sent_emails):
    fresh = await _make_user(test_session, "fresh@corp.example")
    confirmed = await _make_user(test_session, "done@corp.example", verified=True)
    opted_out = await _make_user(test_session, "quiet@corp.example", verified=True)
    opted_out.product_emails_opted_out_at = datetime.now(timezone.utc)
    await test_session.commit()
    h = _bearer(admin)

    r = await client.post(
        "/v1/admin/outreach/send",
        json={
            "kind": "verify_reminder",
            "subject": "Confirm your email address for AgentCost",
            "body": "Hi {first_name}, please confirm.",
            "user_ids": [fresh.id, confirmed.id],
        },
        headers=h,
    )
    out = r.json()
    assert [s["email"] for s in out["sent"]] == ["fresh@corp.example"]
    assert out["skipped"][0]["reason"] == "Email already confirmed"
    mail = sent_emails[-1]
    assert mail["to"] == ["fresh@corp.example"]
    assert "/auth/verify-email?token=" in mail["html"]
    assert "Hi Dana, please confirm." in mail["html"]
    assert "headers" not in mail  # account email: no unsubscribe

    sent_emails.clear()
    r = await client.post(
        "/v1/admin/outreach/send",
        json={
            "kind": "custom",
            "subject": "A note from AgentCost",
            "body": "Hi {first_name}",
            "user_ids": [confirmed.id, opted_out.id],
        },
        headers=h,
    )
    out = r.json()
    assert [s["email"] for s in out["sent"]] == ["done@corp.example"]
    assert out["skipped"][0]["reason"] == "Unsubscribed from product emails"
    assert "List-Unsubscribe" in sent_emails[-1]["headers"]


# --------------------------------------------------------------------------
# Automatic sending
# --------------------------------------------------------------------------


async def _enable(session, kind: str, enabled_days_ago: float, delay_days: int | None = None):
    row = await session.get(OutreachCampaign, kind)
    row.enabled = True
    row.enabled_at = datetime.now(timezone.utc) - timedelta(days=enabled_days_ago)
    if delay_days is not None:
        row.delay_days = delay_days
    await session.commit()


@pytest.mark.asyncio
async def test_automatic_sends_once_and_never_backfills(client, test_session, admin, sent_emails):
    await client.get("/v1/admin/outreach", headers=_bearer(admin))  # seed campaigns
    recent = await _make_user(test_session, "recent@corp.example", age_days=3)
    ancient = await _make_user(test_session, "ancient@corp.example", age_days=90)

    # Switched on 5 days ago: "recent" hit day 2 after that; "ancient" long before.
    await _enable(test_session, "verify_reminder", enabled_days_ago=5)
    sent_emails.clear()

    assert await run_automatic(test_session) == 1
    assert [m["to"] for m in sent_emails] == [["recent@corp.example"]]

    # A second run sends nothing new.
    assert await run_automatic(test_session) == 0

    sends = (await test_session.execute(select(OutreachSend))).scalars().all()
    assert [(s.user_id, s.trigger, s.status) for s in sends] == [(recent.id, "auto", "sent")]
    assert ancient.id not in {s.user_id for s in sends}


@pytest.mark.asyncio
async def test_frequency_cap_spaces_out_emails(client, test_session, admin, sent_emails):
    await client.get("/v1/admin/outreach", headers=_bearer(admin))
    await _make_user(test_session, "busy@corp.example", age_days=4)
    await _enable(test_session, "verify_reminder", enabled_days_ago=10)
    await _enable(test_session, "activation", enabled_days_ago=10)
    sent_emails.clear()

    assert await run_automatic(test_session) == 1  # not two on the same day
    assert len(sent_emails) == 1


# --------------------------------------------------------------------------
# Unsubscribe
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unsubscribe_link(client, test_session):
    user = await _make_user(test_session, "reader@corp.example", verified=True)
    t = unsubscribe_token(user.id)

    bad = await client.post(f"/v1/email-preferences/unsubscribe?u={user.id}&t=wrong")
    assert bad.status_code == 404

    r = await client.post(f"/v1/email-preferences/unsubscribe?u={user.id}&t={t}")
    assert r.status_code == 200 and r.json()["product_emails"] is False
    assert r.json()["email"].endswith("@corp.example") and "reader" not in r.json()["email"]

    r = await client.post(f"/v1/email-preferences/resubscribe?u={user.id}&t={t}")
    assert r.json()["product_emails"] is True


@pytest.mark.asyncio
async def test_emails_that_invite_replies_need_a_reply_to_address(client, test_session, admin):
    user = await _make_user(test_session, "reply@corp.example", verified=True)
    h = _bearer(admin)
    payload = {
        "kind": "check_in",
        "subject": "How is AgentCost working for you?",
        "body": "Hi {first_name}",
        "user_ids": [user.id],
    }
    r = await client.post("/v1/admin/outreach/send", json=payload, headers=h)
    assert r.status_code == 422 and "reply-to" in r.text

    await client.put(
        "/v1/admin/outreach/settings", json={"reply_to_email": "team@agentcost.example"}, headers=h
    )
    r = await client.post("/v1/admin/outreach/send", json=payload, headers=h)
    assert r.status_code == 200 and len(r.json()["sent"]) == 1


@pytest.mark.asyncio
async def test_lifecycle_sender_is_configurable_on_the_verified_domain(
    client, test_session, admin, sent_emails, monkeypatch
):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "resend_sender_email", "noreply@agentcost.example")
    h = _bearer(admin)

    r = await client.put(
        "/v1/admin/outreach/settings", json={"from_email": "team@elsewhere.example"}, headers=h
    )
    assert r.status_code == 422 and "agentcost.example" in r.text

    r = await client.put(
        "/v1/admin/outreach/settings",
        json={"from_email": "Team@AgentCost.example", "from_name": "AgentCost Team"},
        headers=h,
    )
    assert r.status_code == 200 and r.json()["from_email"] == "team@agentcost.example"

    user = await _make_user(test_session, "fresh@corp.example")
    await client.post(
        "/v1/admin/outreach/send",
        json={"kind": "verify_reminder", "subject": "Confirm", "body": "Hi", "user_ids": [user.id]},
        headers=h,
    )
    assert sent_emails[-1]["from"] == "AgentCost Team <team@agentcost.example>"

    # Clearing returns lifecycle email to the system sender.
    await client.put("/v1/admin/outreach/settings", json={"clear_from": True}, headers=h)
    await client.post(
        "/v1/admin/outreach/send",
        json={"kind": "verify_reminder", "subject": "Confirm", "body": "Hi", "user_ids": [user.id]},
        headers=h,
    )
    from app.services.email_service import SENDER_EMAIL, SENDER_NAME

    assert sent_emails[-1]["from"] == f"{SENDER_NAME} <{SENDER_EMAIL}>"
