"""Model price-watch emails: the double opt-in confirmation and the change digest."""

from ._base import base_wrapper, cta_button, esc


def _model_list(models: list[str]) -> str:
    items = "".join(
        f'<li style="margin: 0 0 6px 0; font-family: ui-monospace, Menlo, monospace; font-size: 13px; color: #e4e4e7;">{esc(m)}</li>'
        for m in models
    )
    return f'<ul style="margin: 0 0 24px 0; padding-left: 18px;">{items}</ul>'


def get_price_watch_confirm_email_html(*, models: list[str], confirm_link: str) -> str:
    body = f"""\
    <tr>
        <td style="padding: 32px 40px;">
            <h2 style="margin: 0 0 12px 0; font-size: 20px; font-weight: 600; color: #ffffff;">Confirm your model alerts</h2>
            <p style="margin: 0 0 16px 0; font-size: 15px; line-height: 24px; color: #a1a1aa;">
                Someone asked AgentCost to email this address when these models change price
                or get a retirement date:
            </p>
            {_model_list(models)}
            {cta_button(confirm_link, "Confirm alerts")}
            <p style="margin: 24px 0 0 0; font-size: 13px; line-height: 20px; color: #71717a;">
                If this wasn't you, ignore this email. Nothing is sent until the button is pressed.
            </p>
        </td>
    </tr>"""
    return base_wrapper(body)


def _fmt_rate(value: float | None) -> str:
    if value is None:
        return "–"
    # Per 1M tokens reads better than per 1k for most current models.
    return f"${value * 1000:,.2f}"


def get_price_watch_digest_email_html(*, changes: list[dict], manage_link: str, unsubscribe_link: str) -> str:
    """``changes`` items: {model, kind, detail, old_input, new_input, old_output, new_output}."""
    rows = []
    for c in changes:
        detail = esc(c.get("detail", ""))
        rates = ""
        if c["kind"] == "price":
            rates = (
                f'<div style="margin-top: 6px; font-size: 13px; color: #a1a1aa;">'
                f'Input {_fmt_rate(c.get("old_input"))} → <span style="color:#ffffff;">{_fmt_rate(c.get("new_input"))}</span>'
                f' &nbsp;·&nbsp; Output {_fmt_rate(c.get("old_output"))} → <span style="color:#ffffff;">{_fmt_rate(c.get("new_output"))}</span>'
                f' <span style="color:#71717a;">per 1M tokens</span></div>'
            )
        accent = "#ff5a1f" if c["kind"] in ("retiring", "retirement", "removed") else "#ffd23f"
        rows.append(
            f"""\
            <tr><td style="padding: 14px 0; border-bottom: 1px solid #27272a;">
                <div style="font-family: ui-monospace, Menlo, monospace; font-size: 13px; color: #ffffff;">{esc(c["model"])}</div>
                <div style="margin-top: 4px; font-size: 14px; color: {accent};">{detail}</div>
                {rates}
            </td></tr>"""
        )
    body = f"""\
    <tr>
        <td style="padding: 32px 40px;">
            <h2 style="margin: 0 0 8px 0; font-size: 20px; font-weight: 600; color: #ffffff;">Your models changed</h2>
            <p style="margin: 0 0 20px 0; font-size: 15px; line-height: 24px; color: #a1a1aa;">
                From AgentCost's daily sync of 3,500+ model prices.
            </p>
            <table role="presentation" style="width: 100%; border-collapse: collapse; margin-bottom: 28px;">
                {"".join(rows)}
            </table>
            {cta_button(manage_link, "See current prices")}
            <p style="margin: 24px 0 0 0; font-size: 12px; line-height: 18px; color: #71717a; text-align: center;">
                You asked for these alerts. <a href="{esc(unsubscribe_link)}" style="color: #a1a1aa;">Unsubscribe</a>
            </p>
        </td>
    </tr>"""
    return base_wrapper(body)
