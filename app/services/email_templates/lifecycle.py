"""Lifecycle email template: confirmation reminders, onboarding, check-ins.

The admin writes plain text; this turns it into the branded email. Paragraphs
come from blank lines, single newlines become line breaks, and bare http(s)
URLs become links, so the admin never has to write HTML.
"""

import re
from typing import Optional

from ._base import LINK, MUTED, button, esc, layout, para, sign_off

_URL = re.compile(r"https?://[^\s<]+[^\s<.,;:!?)\]'\"]")


def _linkify(escaped: str) -> str:
    return _URL.sub(
        lambda m: f'<a class="ac-link" href="{m.group(0)}" style="color: {LINK}; text-decoration: underline;">{m.group(0)}</a>',
        escaped,
    )


def render_paragraphs(text: str) -> str:
    """Plain text to escaped HTML paragraphs."""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]
    return "\n".join(
        para(_linkify(esc(block)).replace("\n", "<br>"), last=i == len(blocks) - 1)
        for i, block in enumerate(blocks)
    )


def _preview(text: str) -> str:
    """First sentence after the greeting, for the inbox preview line."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if len(lines) > 1 and len(lines[0]) < 40 and lines[0].endswith(","):
        lines = lines[1:]
    return " ".join(lines)[:140]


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
    cta = button(cta_url, cta_label, top=24) if cta_label and cta_url else ""

    notice = esc(reason)
    if unsubscribe_url:
        notice += (
            f' <a href="{esc(unsubscribe_url)}" style="color: {MUTED}; text-decoration: underline;">'
            "Unsubscribe from product emails</a>."
        )

    content = render_paragraphs(body) + cta + sign_off()
    return layout(content, preheader=_preview(body), notice=notice)
