"""Project invitation for someone without an account."""

from ._base import button, heading, layout, para, strong
from .invitation import role_panel


def get_new_user_invitation_email_html(
    email: str,
    project_name: str,
    inviter_name: str,
    role: str,
    register_link: str,
) -> str:
    content = (
        heading(f"Join {project_name} on AgentCost")
        + para("Hi there,")
        + para(
            f"{strong(inviter_name)} invited you to the {strong(project_name)} project on "
            "AgentCost, where teams track and control what their AI agents cost."
        )
        + role_panel(role)
        + para(
            f"To accept, create an account with this address ({strong(email)}). Once you "
            "confirm your email, the invitation will be waiting in your dashboard."
        )
        + button(register_link, "Create account")
    )
    return layout(
        content,
        preheader=f"{inviter_name} invited you to {project_name}.",
        notice="You received this because a project member invited this address. "
        "If you don&rsquo;t want to join, you can ignore this email.",
    )
