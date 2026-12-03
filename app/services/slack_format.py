"""
AgentCost Backend - Slack messages for the project webhook

A project webhook pointed at a Slack incoming webhook (hooks.slack.com) gets
a readable message instead of the raw JSON event, with buttons that open the
dashboard at the place to act: pause the agent, turn a watching rule into a
stopping one, raise the budget.

The buttons are plain links. They act nothing by themselves: the dashboard
asks the signed-in member to confirm, with their own permissions, so a
forwarded message or a link preview can never pause an agent.
"""

from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlsplit

from ..config import get_settings


def is_slack_webhook(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == "hooks.slack.com" or host.endswith(".hooks.slack.com")


def _link(path: str) -> str:
    return get_settings().frontend_url.rstrip("/") + path


def _agent_link(agent: str, action: str) -> str:
    return _link(f"/guardrails?agent={quote(agent, safe='')}&do={action}")


def _button(text: str, url: str, primary: bool = False) -> Dict[str, Any]:
    button: Dict[str, Any] = {
        "type": "button",
        "text": {"type": "plain_text", "text": text},
        "url": url,
    }
    if primary:
        button["style"] = "primary"
    return button


def _money(value: Any) -> Optional[str]:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return f"${amount:,.2f}" if amount >= 0.01 else None


def _summary(event_type: str, data: Dict[str, Any]) -> tuple:
    """(headline, detail, buttons) for one event."""
    agent = str(data.get("agent_name") or "")

    if event_type == "limit.action":
        count = int(data.get("count") or 0)
        calls = f"{count} call{'s' if count != 1 else ''}"
        saved = _money(data.get("cost_avoided_usd"))
        if data.get("action") == "downgraded":
            head = f":arrow_down_small: *{agent}* switched to `{data.get('fallback_model') or 'its fallback'}`"
        else:
            head = f":no_entry: *{agent}* stopped before the call"
        detail = f"{data.get('detail') or ''}\n{calls} in the latest batch" + (
            f", about {saved} not spent." if saved else "."
        )
        if data.get("rule") == "budget":
            buttons = [_button("Raise the budget", _link("/settings#budget"), primary=True)]
        else:
            buttons = [_button("Edit limits", _agent_link(agent, "edit"), primary=True)]
        if data.get("rule") != "paused":
            buttons.append(_button(f"Pause {agent}", _agent_link(agent, "pause")))
        return head, detail.strip(), buttons

    if event_type == "guardrail.breach":
        count = int(data.get("count") or 0)
        head = f":warning: *{agent}* broke its limits, and the call ran"
        detail = (
            f"`{data.get('subject')}` ({str(data.get('kind') or '').replace('_', ' ')}), "
            f"{count} time{'s' if count != 1 else ''} in the latest batch. "
            "Its rule only records or warns, or the call came from an SDK that does not apply limits."
        )
        return head, detail, [
            _button("Stop these from now on", _agent_link(agent, "enforce"), primary=True),
            _button(f"Pause {agent}", _agent_link(agent, "pause")),
            _button("Open Guardrails", _link("/guardrails")),
        ]

    if event_type == "budget.threshold_crossed":
        crossed = ", ".join(f"{t:g}%" for t in data.get("thresholds_crossed") or [])
        currency = data.get("currency") or "USD"
        head = f":money_with_wings: Budget {crossed} used"
        detail = (
            f"{data.get('spend_mtd')} of {data.get('budget')} {currency} this month "
            f"({data.get('utilization_percent')}%)."
        )
        return head, detail, [_button("Open budget", _link("/settings#budget"), primary=True)]

    if event_type == "webhook.test":
        return ":white_check_mark: AgentCost is connected to this channel", (
            "Stops, switches, breaches and budget alerts will arrive here."
        ), []

    return f"AgentCost: {event_type}", "", [_button("Open AgentCost", _link("/dashboard"))]


def slack_message(event_type: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """Block Kit body for a Slack incoming webhook."""
    head, detail, buttons = _summary(event_type, data)
    blocks: List[Dict[str, Any]] = [
        {"type": "section", "text": {"type": "mrkdwn", "text": head + (f"\n{detail}" if detail else "")}}
    ]
    if buttons:
        blocks.append({"type": "actions", "elements": buttons})
    # `text` is what notifications and screen readers show.
    plain = head.replace("*", "").replace("`", "")
    return {"text": plain, "blocks": blocks}
