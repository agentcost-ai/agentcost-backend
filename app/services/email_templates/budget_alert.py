"""Budget threshold and hard-cap notice."""

from datetime import datetime
from typing import Optional

from ._base import DANGER, WARN, button, esc, greeting, heading, layout, panel, para, rows, strong

_CURRENCY_SYMBOLS = {"USD": "$", "INR": "₹"}


def _format_currency(amount: float, currency: str = "USD") -> str:
    sym = _CURRENCY_SYMBOLS.get((currency or "USD").upper(), "$")
    try:
        return f"{sym}{amount:,.2f}"
    except (TypeError, ValueError):
        return f"{sym}0.00"


def _format_period(period_key: str) -> str:
    """"2026-12" to "December 2026"; anything else is shown as given."""
    try:
        return datetime.strptime(period_key, "%Y-%m").strftime("%B %Y")
    except (TypeError, ValueError):
        return period_key


_MODE_LABELS = {
    "off": "Tracking only",
    "warn": "Notify on thresholds",
    "hard_cap": "Stop calls when budget is reached",
}


def get_budget_alert_email_html(
    *,
    project_name: str,
    threshold_percent: float,
    utilization_percent: float,
    spent_amount: float,
    budget_amount: float,
    period_key: str,
    enforcement_mode: str,
    dashboard_link: str,
    recipient_name: Optional[str] = None,
    currency: str = "USD",
) -> str:
    mode = (enforcement_mode or "warn").lower()
    is_cap = mode == "hard_cap" and utilization_percent >= 100
    over = is_cap or utilization_percent >= 100
    accent = DANGER if over else WARN

    if is_cap:
        title = f"{project_name} reached its budget cap"
        intro = (
            "This project is set to <strong>Stop calls when budget is reached</strong>, so the "
            "AgentCost SDKs now refuse new LLM calls, or switch them to your fallback model if "
            "you chose one, until the month ends or the budget is raised. Usage is still recorded."
        )
    else:
        title = f"{project_name} has used {threshold_percent:.0f}% of its budget"
        intro = "This is an early notice so you can act before spend goes further."

    figures = rows(
        [
            ("Spent this month", esc(_format_currency(spent_amount, currency))),
            ("Monthly budget", esc(_format_currency(budget_amount, currency))),
            ("Used", f'<span style="color: {accent};">{utilization_percent:.1f}%</span>'),
            ("Mode", esc(_MODE_LABELS.get(mode, mode))),
        ]
    )

    content = (
        heading(title)
        + greeting(recipient_name)
        + para(f"Project {strong(project_name)}, {esc(_format_period(period_key))} (UTC).")
        + para(intro)
        + panel(figures)
        + button(dashboard_link, "Review budget")
    )
    return layout(
        content,
        preheader=f"{_format_currency(spent_amount, currency)} of {_format_currency(budget_amount, currency)} used ({utilization_percent:.0f}%).",
        notice="You received this because you own or administer this project. Change "
        "thresholds or enforcement in Settings &rarr; Budget.",
    )
