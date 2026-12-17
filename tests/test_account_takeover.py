"""
Account-takeover guards around soft email verification.

Unverified accounts may sign in and use their own projects, but an
unverified address carries no authority over anything addressed to it:

* project invitations sent to an address need the proven owner to act on them
* an OAuth provider proving ownership of an unverified account's address
  evicts whoever set its password
* the auth endpoints cap attempts per identity, not only per request rate
"""

import uuid

import pytest
from sqlalchemy import select

from app.models.user_models import PendingEmailInvitation, ProjectMember, User
from app.services.auth_service import AuthService


PASSWORD = "Str0ng-passw0rd!"


async def _register(client, email: str):
    response = await client.post(
        "/v1/auth/register",
        json={
            "email": email,
            "password": PASSWORD,
            "name": "Someone",
            "accept_terms": True,
            "accept_privacy": True,
            "terms_version": "1.0",
            "privacy_version": "1.0",
        },
    )
    return response


async def _register_ok(client, email: str) -> dict:
    response = await _register(client, email)
    assert response.status_code in (200, 201), response.text
    return response.json()


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _user(session, email: str) -> User:
    session.expire_all()
    return (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one()


async def _login(client, email: str, password: str = PASSWORD):
    return await client.post(
        "/v1/auth/login", json={"email": email, "password": password}
    )


# --------------------------------------------------------------------------
# Invitations
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stranger_cannot_claim_invitation_by_registering_invitees_email(
    client, test_session, test_project, test_user
):
    invitee = "cfo@bigcorp.example"
    project_id = test_project.id  # read now: expire_all below unloads the row
    test_session.add(
        PendingEmailInvitation(
            id=str(uuid.uuid4()),
            email=invitee,
            project_id=project_id,
            role="member",
            invited_by_id=test_user.id,
        )
    )
    await test_session.commit()

    # Anyone can register the invitee's address; nobody has proved they own it.
    data = await _register_ok(client, invitee)
    headers = _bearer(data["access_token"])

    accept = await client.post(
        f"/v1/projects/{project_id}/invitations/accept", headers=headers
    )
    assert accept.status_code == 403
    assert "Verify your email" in accept.text

    # Nor may they quietly throw the invitation away.
    decline = await client.post(
        f"/v1/projects/{project_id}/invitations/decline", headers=headers
    )
    assert decline.status_code == 403

    test_session.expire_all()
    membership = (
        await test_session.execute(
            select(ProjectMember).where(
                ProjectMember.project_id == project_id,
                ProjectMember.user_id == data["user"]["id"],
            )
        )
    ).scalar_one()
    assert membership.accepted_at is None  # still pending, grants nothing

    # Once the address is proven, the same account accepts normally.
    user = await _user(test_session, invitee)
    user.email_verified = True
    await test_session.commit()

    accept = await client.post(
        f"/v1/projects/{project_id}/invitations/accept", headers=headers
    )
    assert accept.status_code == 200, accept.text


# --------------------------------------------------------------------------
# OAuth linking
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["google", "github"])
async def test_oauth_evicts_whoever_preregistered_an_unverified_address(
    client, test_session, provider
):
    victim = f"ceo-{provider}@bigcorp.example"

    # The attacker registers the victim's address with a password they know.
    attacker = await _register_ok(client, victim)
    assert (await _login(client, victim)).status_code == 200

    # Later the real owner arrives through a provider that verified the address.
    service = AuthService(test_session)
    if provider == "google":
        user, is_new = await service.google_authenticate(
            {"sub": "google-sub-1", "email": victim}
        )
    else:
        user, is_new = await service.github_authenticate(
            {"id": "4242", "email": victim}
        )
    await test_session.commit()
    assert is_new is False

    user = await _user(test_session, victim)
    assert user.email_verified is True
    assert user.password_hash is None
    assert user.auth_provider == provider

    # The attacker's password no longer opens the account...
    assert (await _login(client, victim)).status_code in (400, 401)
    # ...and the session they already held is dead.
    me = await client.get("/v1/auth/me", headers=_bearer(attacker["access_token"]))
    assert me.status_code == 401


@pytest.mark.asyncio
async def test_oauth_linking_keeps_a_verified_owners_password(client, test_session):
    owner = "owner-linking@bigcorp.example"
    await _register_ok(client, owner)
    user = await _user(test_session, owner)
    user.email_verified = True
    await test_session.commit()

    await AuthService(test_session).google_authenticate(
        {"sub": "google-sub-2", "email": owner}
    )
    await test_session.commit()

    user = await _user(test_session, owner)
    assert user.password_hash is not None
    assert user.auth_provider == "google+email"
    assert (await _login(client, owner)).status_code == 200


# --------------------------------------------------------------------------
# Per-identity limits
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resend_verification_cannot_flood_an_inbox(client, sent_emails):
    target = "flood-target@bigcorp.example"
    await _register_ok(client, target)
    sent_emails.clear()

    for _ in range(3):
        r = await client.post(
            "/v1/auth/resend-verification", json={"email": target}
        )
        assert r.status_code == 204
    r = await client.post("/v1/auth/resend-verification", json={"email": target})
    assert r.status_code == 429
    assert len(sent_emails) == 3


@pytest.mark.asyncio
async def test_failed_logins_lock_the_address_even_for_the_right_password(client):
    email = "guessed@bigcorp.example"
    await _register_ok(client, email)

    for _ in range(10):
        assert (await _login(client, email, "Wr0ng-passw0rd!")).status_code == 401
    assert (await _login(client, email)).status_code == 429


@pytest.mark.asyncio
async def test_successful_login_clears_earlier_failures(client):
    email = "typo@bigcorp.example"
    await _register_ok(client, email)

    for _ in range(9):
        await _login(client, email, "Wr0ng-passw0rd!")
    assert (await _login(client, email)).status_code == 200
    # The count restarted, so a single mistype now does not lock anyone out.
    assert (await _login(client, email, "Wr0ng-passw0rd!")).status_code == 401
    assert (await _login(client, email)).status_code == 200


@pytest.mark.asyncio
async def test_bulk_registration_from_one_ip_is_capped(client):
    for i in range(10):
        r = await _register(client, f"bulk{i}@bigcorp.example")
        assert r.status_code in (200, 201), r.text
    r = await _register(client, "bulk10@bigcorp.example")
    assert r.status_code == 429
