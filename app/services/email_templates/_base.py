"""Shared layout and building blocks for every AgentCost email.

Emails are light by default, the convention for business email, with a dark
variant for clients that honour ``prefers-color-scheme`` (Apple Mail, iOS,
Outlook for Mac). Everything is inline-styled and table-based so it renders
the same in Gmail and Outlook; the ``ac-*`` classes exist only for the dark
mode overrides in the <style> block.
"""

from datetime import datetime
from html import escape as html_escape
from typing import Iterable, Optional

from ...config import get_settings

SITE_URL = "https://agentcost.tech"
LOGO_URL = f"{SITE_URL}/icon-192.png"

FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif"
MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"

# Palette (light). Dark equivalents live in _DARK_CSS.
INK = "#09090b"
TEXT = "#3f3f46"
MUTED = "#71717a"
SUBTLE = "#a1a1aa"
LINE = "#e4e4e7"
PAGE = "#f4f4f5"
PANEL = "#fafafa"
LINK = "#0369a1"
WARN = "#b45309"
DANGER = "#b91c1c"

_DARK_CSS = """
:root { color-scheme: light dark; supported-color-schemes: light dark; }
@media (prefers-color-scheme: dark) {
  .ac-page { background-color: #09090b !important; }
  .ac-card { background-color: #18181b !important; border-color: #27272a !important; }
  .ac-ink { color: #fafafa !important; }
  .ac-text { color: #d4d4d8 !important; }
  .ac-muted { color: #a1a1aa !important; }
  .ac-panel { background-color: #1f1f23 !important; border-color: #27272a !important; }
  .ac-line { border-color: #27272a !important; }
  .ac-link { color: #38bdf8 !important; }
  .ac-code { background-color: #27272a !important; color: #fafafa !important; }
  .ac-btn { background-color: #fafafa !important; }
  .ac-btn a { color: #09090b !important; }
}
@media only screen and (max-width: 620px) {
  .ac-pad { padding-left: 24px !important; padding-right: 24px !important; }
  .ac-outer { padding: 16px 8px !important; }
}
"""


def get_current_year() -> int:
    return datetime.now().year


def esc(value: Optional[str]) -> str:
    """Escape untrusted values for safe HTML embedding."""
    if value is None:
        return ""
    return html_escape(str(value), quote=True)


# ---------------------------------------------------------------------------
# Building blocks. Each returns an HTML fragment for the card body.
# ---------------------------------------------------------------------------


def heading(text: str, *, color: str = INK) -> str:
    """Email title. ``text`` is escaped."""
    cls = "ac-ink" if color == INK else ""
    return (
        f'<h1 class="{cls}" style="margin: 0 0 20px 0; font-family: {FONT}; font-size: 22px; '
        f'line-height: 30px; font-weight: 600; letter-spacing: -0.01em; color: {color};">{esc(text)}</h1>'
    )


def para(html: str, *, last: bool = False) -> str:
    """Body paragraph. ``html`` must already be escaped."""
    margin = "0" if last else "0 0 16px 0"
    return (
        f'<p class="ac-text" style="margin: {margin}; font-family: {FONT}; font-size: 15px; '
        f'line-height: 24px; color: {TEXT};">{html}</p>'
    )


def greeting(name: Optional[str]) -> str:
    return para(f"Hi {esc(name.split()[0]) if name and name.strip() else 'there'},")


def strong(text: str) -> str:
    """Emphasised inline value. ``text`` is escaped."""
    return f'<strong class="ac-ink" style="font-weight: 600; color: {INK};">{esc(text)}</strong>'


def link(href: str, label: str) -> str:
    return (
        f'<a class="ac-link" href="{esc(href)}" style="color: {LINK}; text-decoration: underline;">'
        f"{esc(label)}</a>"
    )


def note(html: str, *, top: int = 24) -> str:
    """Small secondary text. ``html`` must already be escaped."""
    return (
        f'<p class="ac-muted" style="margin: {top}px 0 0 0; font-family: {FONT}; font-size: 13px; '
        f'line-height: 20px; color: {MUTED};">{html}</p>'
    )


def button(href: str, label: str, *, top: int = 8) -> str:
    """Primary action. A table cell carries the colour so Outlook shows it."""
    return f"""\
<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin: {top}px 0 8px 0; border-collapse: separate;">
  <tr>
    <td class="ac-btn" bgcolor="{INK}" style="border-radius: 8px; background-color: {INK};">
      <a href="{esc(href)}" target="_blank" style="display: inline-block; padding: 12px 22px; font-family: {FONT}; font-size: 14px; line-height: 20px; font-weight: 600; color: #ffffff; text-decoration: none; border-radius: 8px;">{esc(label)}</a>
    </td>
  </tr>
</table>"""


def link_fallback(href: str) -> str:
    """The raw URL under a button, for clients that block it."""
    return note(
        "If the button doesn&rsquo;t work, paste this link into your browser:<br>"
        f'<a class="ac-link" href="{esc(href)}" style="color: {LINK}; text-decoration: none; '
        f'word-break: break-all;">{esc(href)}</a>'
    )


def panel(inner_html: str) -> str:
    """Bordered box for details such as a role, a date or figures."""
    return f"""\
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="margin: 8px 0 24px 0; border-collapse: separate;">
  <tr>
    <td class="ac-panel" style="padding: 16px 20px; background-color: {PANEL}; border: 1px solid {LINE}; border-radius: 8px;">
      {inner_html}
    </td>
  </tr>
</table>"""


def label(text: str) -> str:
    """Small uppercase caption inside a panel."""
    return (
        f'<p class="ac-muted" style="margin: 0 0 4px 0; font-family: {FONT}; font-size: 12px; '
        f'line-height: 16px; font-weight: 600; letter-spacing: 0.04em; text-transform: uppercase; '
        f'color: {MUTED};">{esc(text)}</p>'
    )


def rows(items: Iterable[tuple[str, str]]) -> str:
    """Label/value table for figures. Values must already be escaped."""
    items = list(items)
    out = []
    for i, (name, value) in enumerate(items):
        border = "" if i == len(items) - 1 else f"border-bottom: 1px solid {LINE};"
        out.append(
            f'<tr><td class="ac-muted ac-line" style="padding: 9px 0; {border} font-family: {FONT}; font-size: 14px; color: {MUTED};">{esc(name)}</td>'
            f'<td class="ac-ink ac-line" align="right" style="padding: 9px 0; {border} font-family: {FONT}; font-size: 14px; font-weight: 600; color: {INK};">{value}</td></tr>'
        )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
        f'style="border-collapse: collapse;">{"".join(out)}</table>'
    )


def bullets(items: Iterable[str]) -> str:
    """Compact list. Items must already be escaped."""
    out = "".join(
        f'<tr><td class="ac-muted" valign="top" style="width: 18px; padding: 4px 0; font-family: {FONT}; font-size: 15px; line-height: 24px; color: {SUBTLE};">&bull;</td>'
        f'<td class="ac-text" style="padding: 4px 0; font-family: {FONT}; font-size: 15px; line-height: 24px; color: {TEXT};">{item}</td></tr>'
        for item in items
    )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" '
        f'style="margin: 0 0 16px 0; border-collapse: collapse;">{out}</table>'
    )


def sign_off() -> str:
    return (
        f'<p class="ac-text" style="margin: 24px 0 0 0; font-family: {FONT}; font-size: 15px; '
        f'line-height: 24px; color: {TEXT};">The AgentCost team</p>'
    )


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------


def layout(content: str, *, preheader: str = "", notice: str = "", year: Optional[int] = None) -> str:
    """Wrap ``content`` in the AgentCost email shell.

    ``preheader`` is the inbox preview line (plain text). ``notice`` is an
    escaped line under the card saying why the recipient got this email.
    """
    current_year = year or get_current_year()
    app_url = get_settings().frontend_url.rstrip("/") or SITE_URL

    pre = ""
    if preheader:
        # Trailing filler stops clients pulling body text into the preview.
        pre = (
            '<div style="display: none; max-height: 0; overflow: hidden; mso-hide: all; '
            f'font-size: 1px; line-height: 1px; color: {PAGE}; opacity: 0;">{esc(preheader)}'
            + "&#8199;&#65279;&#847; " * 40
            + "</div>"
        )

    footer_link = f'color: {MUTED}; text-decoration: underline;'
    notice_html = (
        f'<p class="ac-muted" style="margin: 0 0 10px 0; font-family: {FONT}; font-size: 12px; '
        f'line-height: 18px; color: {MUTED};">{notice}</p>'
        if notice
        else ""
    )

    return f"""\
<!DOCTYPE html>
<html lang="en" xmlns="http://www.w3.org/1999/xhtml">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta http-equiv="X-UA-Compatible" content="IE=edge">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<meta name="format-detection" content="telephone=no, date=no, address=no, email=no">
<title>AgentCost</title>
<style>{_DARK_CSS}</style>
</head>
<body class="ac-page" style="margin: 0; padding: 0; font-family: {FONT}; width: 100%; background-color: {PAGE}; -webkit-font-smoothing: antialiased; -webkit-text-size-adjust: 100%;">
{pre}
<table role="presentation" class="ac-page" cellpadding="0" cellspacing="0" border="0" width="100%" bgcolor="{PAGE}" style="background-color: {PAGE};">
  <tr>
    <td class="ac-outer" align="center" style="padding: 40px 16px;">
      <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="max-width: 560px;">
        <tr>
          <td class="ac-card" bgcolor="#ffffff" style="background-color: #ffffff; border: 1px solid {LINE}; border-radius: 12px;">
            <table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%">
              <tr>
                <td class="ac-pad" style="padding: 32px 40px 0 40px;">
                  <a href="{esc(SITE_URL)}" target="_blank" style="text-decoration: none;">
                    <img src="{LOGO_URL}" width="32" height="32" alt="" style="display: inline-block; vertical-align: middle; border: 0; border-radius: 8px;">
                    <span class="ac-ink" style="display: inline-block; vertical-align: middle; margin-left: 10px; font-family: {FONT}; font-size: 17px; font-weight: 600; letter-spacing: -0.01em; color: {INK};">AgentCost</span>
                  </a>
                </td>
              </tr>
              <tr>
                <td class="ac-pad ac-text" style="padding: 32px 40px 40px 40px; font-family: {FONT}; font-size: 15px; line-height: 24px; color: {TEXT};">
{content}
                </td>
              </tr>
            </table>
          </td>
        </tr>
        <tr>
          <td class="ac-pad" style="padding: 24px 40px 0 40px;">
            {notice_html}
            <p class="ac-muted" style="margin: 0; font-family: {FONT}; font-size: 12px; line-height: 18px; color: {MUTED};">
              <a href="{esc(app_url)}" style="{footer_link}">Dashboard</a>&nbsp;&nbsp;&middot;&nbsp;&nbsp;<a href="{SITE_URL}/docs" style="{footer_link}">Docs</a>&nbsp;&nbsp;&middot;&nbsp;&nbsp;<a href="{SITE_URL}/privacy" style="{footer_link}">Privacy</a>
            </p>
            <p class="ac-muted" style="margin: 10px 0 0 0; font-family: {FONT}; font-size: 12px; line-height: 18px; color: {SUBTLE};">&copy; {current_year} AgentCost</p>
          </td>
        </tr>
      </table>
    </td>
  </tr>
</table>
</body>
</html>"""
