"""A project webhook pointed at Slack gets a message with buttons."""

import json

import httpx
import pytest

from app.services import slack_format, webhook_service


def test_only_slack_hosts_are_treated_as_slack():
    assert slack_format.is_slack_webhook("https://hooks.slack.com/services/T/B/x")
    assert not slack_format.is_slack_webhook("https://example.com/hooks.slack.com")
    assert not slack_format.is_slack_webhook("https://hooks.slack.com.evil.test/x")


def test_a_stop_links_to_edit_and_pause_never_acts_by_itself():
    body = slack_format.slack_message("limit.action", {
        "agent_name": "research agent", "rule": "model", "action": "blocked", "count": 3,
        "cost_avoided_usd": 1.2, "detail": "o3 is not among the allowed models",
    })
    text = body["blocks"][0]["text"]["text"]
    assert "research agent" in text and "3 calls" in text and "$1.20 not spent" in text
    urls = [b["url"] for b in body["blocks"][1]["elements"]]
    assert urls[0].endswith("/guardrails?agent=research%20agent&do=edit")
    assert urls[1].endswith("/guardrails?agent=research%20agent&do=pause")
    assert body["text"]


def test_a_spent_budget_offers_to_raise_it():
    body = slack_format.slack_message("limit.action", {
        "agent_name": "a", "rule": "budget", "action": "downgraded", "fallback_model": "gpt-4o-mini", "count": 1,
    })
    first = body["blocks"][1]["elements"][0]
    assert first["text"]["text"] == "Raise the budget" and first["url"].endswith("/settings#budget")


def test_a_breach_offers_to_start_stopping():
    body = slack_format.slack_message("guardrail.breach", {
        "agent_name": "email-drafter", "kind": "write_in_readonly", "subject": "send_email", "count": 2,
    })
    assert body["blocks"][1]["elements"][0]["url"].endswith("agent=email-drafter&do=enforce")


@pytest.mark.asyncio
async def test_delivery_to_slack_sends_the_message_not_the_event(monkeypatch):
    sent = {}

    async def fake_post(self, url, content=None, headers=None):
        sent["body"] = json.loads(content)
        return httpx.Response(200)

    async def allowed(url):
        return None

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(webhook_service, "_destination_blocked", allowed)
    result = await webhook_service.deliver(
        "https://hooks.slack.com/services/T/B/x", "webhook.test", {"project_id": "p"}
    )
    assert result.delivered
    assert "blocks" in sent["body"] and "event" not in sent["body"]
