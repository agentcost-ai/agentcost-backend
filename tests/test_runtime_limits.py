"""Runtime limits (docs/RUNTIME_LIMITS.md): the policy an SDK enforces before a
call, the decisions it reports back, and the controls behind them."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models.db_models import Event, LimitDecision
from app.models.user_models import ProjectMember, UserRole


def _event(**overrides):
    base = {
        "agent_name": "worker",
        "model": "gpt-4o",
        "input_tokens": 100,
        "output_tokens": 50,
        "cost": 0.01,
        "latency_ms": 200,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "success": True,
    }
    base.update(overrides)
    return base


async def _ingest(client, project_id, events):
    response = await client.post("/v1/events/batch", json={"project_id": project_id, "events": events})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
async def owner(test_session, test_project, test_user, auth_headers):
    test_session.add(
        ProjectMember(
            project_id=test_project.id,
            user_id=test_user.id,
            role=UserRole.ADMIN.value,
            accepted_at=datetime.now(timezone.utc),
        )
    )
    await test_session.commit()
    return auth_headers


@pytest.mark.asyncio
async def test_a_new_guardrail_observes_and_a_save_without_mode_keeps_it(client, test_project, owner):
    url = f"/v1/projects/{test_project.id}/guardrails"
    created = await client.put(url, json={"agent_name": "worker", "allowed_models": ["gpt-4o"]}, headers=owner)
    assert created.json()["mode"] == "observe"

    await client.put(
        url,
        json={"agent_name": "worker", "allowed_models": ["gpt-4o"], "mode": "downgrade", "fallback_model": "gpt-4o-mini"},
        headers=owner,
    )
    # An older dashboard that knows nothing of modes saves the rule again.
    kept = await client.put(url, json={"agent_name": "worker", "allowed_models": ["gpt-4o", "o3"]}, headers=owner)
    assert kept.json()["mode"] == "downgrade"
    assert kept.json()["fallback_model"] == "gpt-4o-mini"


@pytest.mark.asyncio
async def test_downgrade_without_a_fallback_model_is_refused(client, test_project, owner):
    response = await client.put(
        f"/v1/projects/{test_project.id}/guardrails",
        json={"agent_name": "worker", "mode": "downgrade"},
        headers=owner,
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_policy_carries_modes_pause_fail_mode_and_usd_budget(client, test_project, owner):
    await client.put(
        f"/v1/projects/{test_project.id}/guardrails",
        json={"agent_name": "worker", "allowed_models": ["gpt-4o"], "mode": "block"},
        headers=owner,
    )
    before = (await client.get("/v1/guardrails/policy")).json()

    paused = await client.put(f"/v1/projects/{test_project.id}/guardrails/paused/email-drafter", headers=owner)
    assert paused.json()["paused_agents"] == ["email-drafter"]
    await client.put(
        f"/v1/projects/{test_project.id}/budget",
        json={
            "monthly_budget_usd": 100,
            "budget_enforcement_mode": "hard_cap",
            "budget_alert_thresholds": [100],
            "budget_fallback_model": "gpt-4o-mini",
        },
        headers=owner,
    )

    policy = (await client.get("/v1/guardrails/policy")).json()
    assert policy["paused_agents"] == ["email-drafter"]
    assert policy["fail_mode"] == "open"
    assert policy["guardrails"][0]["mode"] == "block"
    assert policy["budget"]["budget_usd"] == 100
    assert policy["budget"]["spend_mtd_usd"] == 0
    assert policy["budget"]["fallback_model"] == "gpt-4o-mini"
    assert policy["version"] and policy["version"] != before["version"]

    resumed = await client.delete(f"/v1/projects/{test_project.id}/guardrails/paused/email-drafter", headers=owner)
    assert resumed.json()["paused_agents"] == []


@pytest.mark.asyncio
async def test_sdk_key_cannot_pause_an_agent(client, test_project):
    response = await client.put(f"/v1/projects/{test_project.id}/guardrails/paused/worker")
    assert response.status_code in (401, 403)


@pytest.mark.asyncio
async def test_a_refused_call_is_a_decision_not_usage(client, test_session, test_project):
    blocked = _event(
        event_id="evt-blocked-1",
        input_tokens=0,
        output_tokens=0,
        cost=0.0,
        metadata={"limit_decision": {"rule": "model", "action": "blocked", "cost_avoided_usd": 0.42, "detail": "o3 is not allowed"}},
    )
    switched = _event(
        event_id="evt-switched-1",
        model="gpt-4o-mini",
        metadata={"limit_decision": {"rule": "budget", "action": "downgraded", "model": "gpt-4o", "fallback_model": "gpt-4o-mini", "cost_avoided_usd": 0.05}},
    )

    result = await _ingest(client, test_project.id, [blocked, switched, _event()])
    assert result["events_stored"] == 2  # the refused call never ran

    events = (await test_session.execute(select(Event))).scalars().all()
    assert sorted(e.model for e in events) == ["gpt-4o", "gpt-4o-mini"]

    # A retried batch must not count the decisions twice.
    await _ingest(client, test_project.id, [blocked, switched])
    decisions = (await test_session.execute(select(LimitDecision))).scalars().all()
    assert sorted(d.action for d in decisions) == ["blocked", "downgraded"]

    summary = (await client.get("/v1/guardrails/decisions?range=24h")).json()
    assert summary["blocked"] == 1 and summary["downgraded"] == 1
    assert summary["cost_avoided_usd"] == pytest.approx(0.47)


@pytest.mark.asyncio
async def test_observed_and_warned_calls_avoid_nothing(client, test_project):
    await _ingest(
        client,
        test_project.id,
        [_event(metadata={"limit_decision": {"rule": "run_cost", "action": "warned", "cost_avoided_usd": 9}})],
    )
    summary = (await client.get("/v1/guardrails/decisions?range=24h")).json()
    assert summary["warned"] == 1
    assert summary["cost_avoided_usd"] == 0


@pytest.mark.asyncio
async def test_a_malformed_decision_is_ignored_not_an_error(client, test_project):
    result = await _ingest(client, test_project.id, [_event(metadata={"limit_decision": {"action": "explode"}})])
    assert result["events_stored"] == 1


@pytest.mark.asyncio
async def test_reported_tools_are_known_before_they_run(client, test_project):
    response = await client.post("/v1/guardrails/tools", json={"agent_name": "researcher", "tools": ["web_search", "send_email", "web_search"]})
    assert response.json()["added"] == 2
    again = await client.post("/v1/guardrails/tools", json={"agent_name": "researcher", "tools": ["web_search"]})
    assert again.json()["added"] == 0

    agents = (await client.get("/v1/guardrails/compliance")).json()["agents"]
    (researcher,) = [a for a in agents if a["agent_name"] == "researcher"]
    assert researcher["known_tools"] == ["send_email", "web_search"]
    assert researcher["observed_tools"] == []


@pytest.mark.asyncio
async def test_preview_judges_history_against_an_unsaved_rule(client, test_session, test_project, owner):
    await _ingest(client, test_project.id, [_event(model="o3"), _event(model="o3"), _event()])

    preview = await client.post(
        f"/v1/projects/{test_project.id}/guardrails/preview",
        json={"agent_name": "worker", "allowed_models": ["gpt-4o"], "mode": "block"},
        headers=owner,
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["status"] == "breach"
    assert [(b["kind"], b["subject"], b["count"]) for b in body["breaches"]] == [("undeclared_model", "o3", 2)]

    # Nothing was saved.
    assert (await client.get("/v1/guardrails")).json() == []


@pytest.mark.asyncio
async def test_hard_cap_records_usage_and_reports_exhaustion(client, test_session, test_project, owner):
    await client.put(
        f"/v1/projects/{test_project.id}/budget",
        json={"monthly_budget_usd": 0.01, "budget_enforcement_mode": "hard_cap", "budget_alert_thresholds": [100]},
        headers=owner,
    )
    await _ingest(client, test_project.id, [_event(cost=0.05)])
    await _ingest(client, test_project.id, [_event(cost=0.05)])

    assert len((await test_session.execute(select(Event))).scalars().all()) == 2
    budget = (await client.get("/v1/guardrails/policy")).json()["budget"]
    assert budget["exhausted"] is True


@pytest.mark.asyncio
async def test_the_sdk_standalone_record_is_accepted_and_kept_out_of_usage(client, test_session, test_project):
    """The exact shape agentcost/limits.py sends for a refused call and for a
    tool decision (LimitsEngine._record_standalone)."""

    def record(action, **extra):
        return {
            "event_id": f"sa-{action}",
            "agent_name": "worker",
            "model": "none",
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cost": 0.0,
            "latency_ms": 0,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "success": action != "blocked",
            "metadata": {"limit_decision": {"rule": "tool", "action": action, "detail": "x",
                                            "model": None, "tool_name": "send_email",
                                            "cost_avoided_usd": 0.0, "standalone": True}},
            "tool_name": "send_email",
        }

    result = await _ingest(client, test_project.id, [record("blocked"), record("observed")])
    assert result["events_stored"] == 0
    assert (await test_session.execute(select(Event))).scalars().all() == []
    decisions = (await test_session.execute(select(LimitDecision))).scalars().all()
    assert sorted((d.action, d.tool_name, d.model) for d in decisions) == [
        ("blocked", "send_email", None), ("observed", "send_email", None)]


@pytest.mark.asyncio
async def test_stops_and_switches_alert_once_per_agent_rule_and_hour(client, test_session, test_project, owner):
    from app.models.db_models import Notification

    def blocked(n):
        return _event(
            event_id=f"evt-stop-{n}", input_tokens=0, output_tokens=0, cost=0.0,
            metadata={"limit_decision": {"rule": "model", "action": "blocked", "cost_avoided_usd": 0.2,
                                         "detail": "o3 is not among the allowed models", "standalone": True}},
        )

    watched = _event(event_id="evt-watch", metadata={"limit_decision": {"rule": "model", "action": "observed"}})
    await _ingest(client, test_project.id, [blocked(1), blocked(2), watched])

    alerts = (
        await test_session.execute(select(Notification).where(Notification.type == "limit_action"))
    ).scalars().all()
    assert len(alerts) == 1  # one recipient, one (agent, rule, action)
    alert = alerts[0]
    assert alert.title == "Stopped worker: model not allowed"
    assert "2 calls in the latest batch" in alert.body and "$0.40 not spent" in alert.body
    assert alert.payload["action"] == "blocked" and alert.payload["manage_url"].endswith("/guardrails")

    # The same stop again within the hour is not alerted twice.
    await _ingest(client, test_project.id, [blocked(3)])
    again = (
        await test_session.execute(select(Notification).where(Notification.type == "limit_action"))
    ).scalars().all()
    assert len(again) == 1


@pytest.mark.asyncio
async def test_policy_answers_304_while_nothing_it_acts_on_changes(client, test_project, owner):
    first = await client.get("/v1/guardrails/policy")
    etag = first.headers["etag"]
    assert first.status_code == 200 and etag == f'"{first.json()["version"]}"'

    again = await client.get("/v1/guardrails/policy", headers={"If-None-Match": etag})
    assert again.status_code == 304 and again.content == b""

    # Spend that does not change what a client decides keeps it unchanged...
    await _ingest(client, test_project.id, [_event()])
    assert (await client.get("/v1/guardrails/policy", headers={"If-None-Match": etag})).status_code == 304

    # ...a changed rule does not.
    r = await client.put(f"/v1/projects/{test_project.id}/guardrails",
                         json={"agent_name": "worker", "allowed_models": ["gpt-4o-mini"]}, headers=owner)
    assert r.status_code == 200, r.text
    changed = await client.get("/v1/guardrails/policy", headers={"If-None-Match": etag})
    assert changed.status_code == 200 and changed.headers["etag"] != etag


@pytest.mark.asyncio
async def test_policy_carries_prices_for_the_models_its_rules_name(client, test_session, test_project, owner):
    from app.models.db_models import ModelPricing

    test_session.add(ModelPricing(model_name="gpt-4o-mini", provider="openai",
                                  input_price_per_1k=0.00015, output_price_per_1k=0.0006, is_active=True))
    await test_session.commit()
    r = await client.put(f"/v1/projects/{test_project.id}/guardrails",
                         json={"agent_name": "worker", "allowed_models": ["gpt-4o-mini"]}, headers=owner)
    assert r.status_code == 200
    prices = (await client.get("/v1/guardrails/policy")).json()["prices"]
    assert prices["gpt-4o-mini"]["output"] == pytest.approx(0.0006)
