"""Notice that an administrator scheduled the account for deletion."""

from typing import Optional

from ._base import DANGER, button, esc, greeting, heading, label, layout, panel, para, strong


def get_account_deletion_email_html(
    email: str,
    name: Optional[str],
    grace_days: int,
    expiry_date: str,
    login_link: str,
) -> str:
    days = f"{grace_days} day{'s' if grace_days != 1 else ''}"
    content = (
        heading("Your account is scheduled for deletion")
        + greeting(name)
        + para(f"The AgentCost account for {strong(email)} has been scheduled for deletion.")
        + panel(
            label("Deletion date")
            + f'<p class="ac-ink" style="margin: 0; font-size: 16px; line-height: 24px; font-weight: 600; color: #09090b;">{esc(expiry_date)}</p>'
            + f'<p style="margin: 2px 0 0 0; font-size: 13px; line-height: 20px; color: {DANGER};">In {days}</p>'
        )
        + para(
            f"To keep your account, sign in within the next {days}. After that date your "
            "projects, events and settings are permanently deleted and can&rsquo;t be recovered."
        )
        + button(login_link, "Sign in to keep your account")
    )
    return layout(
        content,
        preheader=f"Sign in within {days} to keep your AgentCost account.",
        notice="You received this because of a change to your AgentCost account.",
    )
