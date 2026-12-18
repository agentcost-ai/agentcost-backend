"""A message an administrator writes to a user from the admin panel."""

from ._base import layout
from .lifecycle import render_paragraphs


def get_admin_direct_email_html(body: str) -> str:
    return layout(render_paragraphs(body), preheader=body.strip().split("\n", 1)[0][:120])
