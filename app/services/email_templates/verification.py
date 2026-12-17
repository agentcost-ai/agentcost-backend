"""Email verification template."""

from typing import Optional
from ._base import base_wrapper, cta_button, esc


def get_verification_email_html(name: Optional[str], verification_link: str) -> str:
    display_name = esc(name) if name else "there"

    body = f"""\
    <tr>
        <td style="padding: 40px;">
            <h2 style="margin: 0 0 16px 0; font-size: 22px; font-weight: 600; color: #ffffff;">Confirm your email address</h2>
            <p style="margin: 0 0 24px 0; font-size: 15px; line-height: 1.6; color: #a1a1aa;">Hey {display_name},</p>
            <p style="margin: 0 0 32px 0; font-size: 15px; line-height: 1.6; color: #a1a1aa;">Thanks for creating an AgentCost account. Please confirm that this is your email address, so you can accept invitations from your team and receive account notices such as budget alerts.</p>
            {cta_button(verification_link, "Confirm email address")}
            <p style="margin: 32px 0 0 0; font-size: 13px; line-height: 1.6; color: #71717a;">If the button doesn&rsquo;t work, copy and paste this link into your browser:</p>
            <p style="margin: 8px 0 0 0; font-size: 13px; word-break: break-all; color: #a1a1aa;">{esc(verification_link)}</p>
            <p style="margin: 32px 0 0 0; font-size: 13px; line-height: 1.6; color: #71717a;">Only the most recent confirmation link works. If you didn&rsquo;t create an AgentCost account, you can safely ignore this email.</p>
        </td>
    </tr>"""

    return base_wrapper(body)
