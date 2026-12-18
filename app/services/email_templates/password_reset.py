"""Password reset."""

from typing import Optional

from ._base import button, greeting, heading, layout, link_fallback, note, para, strong


def get_password_reset_email_html(name: Optional[str], reset_link: str) -> str:
    content = (
        heading("Reset your password")
        + greeting(name)
        + para(
            "We received a request to reset the password for your AgentCost account. "
            f"Use the button below to choose a new one. The link expires in {strong('24 hours')}."
        )
        + button(reset_link, "Reset password")
        + link_fallback(reset_link)
    )
    return layout(
        content,
        preheader="Use this link to choose a new password. It expires in 24 hours.",
        notice="If you didn&rsquo;t ask to reset your password, you can ignore this email. "
        "Your password stays the same.",
    )
