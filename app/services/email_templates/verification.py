"""Email confirmation."""

from typing import Optional

from ._base import button, greeting, heading, layout, link_fallback, note, para


def get_verification_email_html(name: Optional[str], verification_link: str) -> str:
    content = (
        heading("Confirm your email address")
        + greeting(name)
        + para(
            "Thanks for creating an AgentCost account. Please confirm this is your email "
            "address so you can accept invitations from your team and receive account "
            "notices such as budget alerts."
        )
        + button(verification_link, "Confirm email address")
        + link_fallback(verification_link)
        + note("Only the most recent confirmation link works.")
    )
    return layout(
        content,
        preheader="Confirm your email address to finish setting up your account.",
        notice="You received this because this address was used to create an AgentCost "
        "account. If that wasn&rsquo;t you, you can ignore this email.",
    )
