"""Lifecycle email template: confirmation reminders, onboarding, check-ins.

The admin writes plain text; this turns it into the branded email. Paragraphs
come from blank lines, single newlines become line breaks, and bare http(s)
URLs become links, so the admin never has to write HTML.
"""

import re
from typing import Optional

from ._base import base_wrapper, cta_button, esc

_URL = re.compile(r"https?://[^\s<]+[^\s<.,;:!?)\]'\"]")

_P = 'style="margin: 0 0 20px 0; font-size: 15px; line-height: 1.65; color: #a1a1aa;"'
_LINK = 'style="color: #ffffff; text-decoration: underline;"'
_FINE = 'style="margin: 0; font-size: 12px; line-height: 1.6; color: #71717a;"'


def _linkify(escaped: str) -> str:
    return _URL.sub(lambda m: f'<a href="{m.group(0)}" {_LINK}>{m.group(0)}</a>', escaped)


def render_paragraphs(text: str) -> str:
    """Plain text to escaped HTML paragraphs."""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]
    return "\n".join(
        f"<p {_P}>{_linkify(esc(block)).replace(chr(10), '<br>')}</p>" for block in blocks
    )


def get_lifecycle_email_html(
    *,
    body: str,
    cta_label: Optional[str] = None,
    cta_url: Optional[str] = None,
    reason: str,
    unsubscribe_url: Optional[str] = None,
) -> str:
    """Render a lifecycle email.

    ``reason`` says why the recipient is getting it (required by good practice
    and, for product email, by law in most markets). ``unsubscribe_url`` is
    given for product email only; account email has no opt-out.
    """
    cta = ""
    if cta_label and cta_url:
        cta = f'<div style="margin: 12px 0 8px 0;">{cta_button(cta_url, cta_label)}</div>'

    fine_print = esc(reason)
    if unsubscribe_url:
        fine_print += (
            f' <a href="{esc(unsubscribe_url)}" style="color: #a1a1aa; text-decoration: underline;">'
            "Unsubscribe from product emails</a>."
        )

    content = f"""\
    <tr>
        <td style="padding: 40px 40px 32px 40px;">
            {render_paragraphs(body)}
            {cta}
            <p style="margin: 28px 0 0 0; font-size: 15px; line-height: 1.65; color: #a1a1aa;">The AgentCost team</p>
        </td>
    </tr>
    <tr>
        <td style="padding: 0 40px 28px 40px;">
            <p {_FINE}>{fine_print}</p>
        </td>
    </tr>"""
    return base_wrapper(content)
