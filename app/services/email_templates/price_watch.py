"""Model price-watch emails: the double opt-in confirmation and the change digest."""

from ._base import DANGER, LINE, MONO, MUTED, WARN, button, esc, heading, layout, link, note, para


def _model_list(models: list[str]) -> str:
    items = "".join(
        f'<tr><td class="ac-ink ac-line" style="padding: 8px 0; border-bottom: 1px solid {LINE}; '
        f'font-family: {MONO}; font-size: 13px; color: #09090b;">{esc(m)}</td></tr>'
        for m in models
    )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
        f'style="margin: 0 0 24px 0; border-collapse: collapse; border-top: 1px solid {LINE};">{items}</table>'
    )


def get_price_watch_confirm_email_html(*, models: list[str], confirm_link: str) -> str:
    content = (
        heading("Confirm your model alerts")
        + para(
            "Someone asked AgentCost to email this address when these models change price "
            "or get a retirement date:"
        )
        + _model_list(models)
        + button(confirm_link, "Confirm alerts")
        + note("Nothing is sent until you confirm.")
    )
    return layout(
        content,
        preheader="Confirm to get an email when these models change price.",
        notice="If you didn&rsquo;t ask for these alerts, you can ignore this email.",
    )


def _fmt_rate(value: float | None) -> str:
    if value is None:
        return "–"
    # Per 1M tokens reads better than per 1k for most current models.
    return f"${value * 1000:,.2f}"


def get_price_watch_digest_email_html(*, changes: list[dict], manage_link: str, unsubscribe_link: str) -> str:
    """``changes`` items: {model, kind, detail, old_input, new_input, old_output, new_output}."""
    items = []
    for c in changes:
        rates = ""
        if c["kind"] == "price":
            rates = (
                f'<div class="ac-muted" style="margin-top: 4px; font-size: 13px; line-height: 20px; color: {MUTED};">'
                f'Input {_fmt_rate(c.get("old_input"))} &rarr; <strong class="ac-ink" style="color: #09090b;">{_fmt_rate(c.get("new_input"))}</strong>'
                f' &nbsp;&middot;&nbsp; Output {_fmt_rate(c.get("old_output"))} &rarr; <strong class="ac-ink" style="color: #09090b;">{_fmt_rate(c.get("new_output"))}</strong>'
                " per 1M tokens</div>"
            )
        accent = DANGER if c["kind"] in ("retiring", "retirement", "removed") else WARN
        items.append(
            f'<tr><td class="ac-line" style="padding: 14px 0; border-bottom: 1px solid {LINE};">'
            f'<div class="ac-ink" style="font-family: {MONO}; font-size: 13px; line-height: 20px; color: #09090b;">{esc(c["model"])}</div>'
            f'<div style="margin-top: 2px; font-size: 14px; line-height: 22px; color: {accent};">{esc(c.get("detail", ""))}</div>'
            f"{rates}</td></tr>"
        )
    count = len(changes)
    content = (
        heading("Changes to models you watch")
        + para("From AgentCost&rsquo;s daily sync of 3,500+ model prices.")
        + '<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
        f'style="margin: 0 0 24px 0; border-collapse: collapse; border-top: 1px solid {LINE};">{"".join(items)}</table>'
        + button(manage_link, "See current prices")
    )
    return layout(
        content,
        preheader=f"{count} change{'s' if count != 1 else ''} to models you watch.",
        notice=f"You received this because you signed up for model alerts. {link(unsubscribe_link, 'Unsubscribe')}",
    )
