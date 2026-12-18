"""Project invitation for an existing user."""

from typing import Optional

from ._base import button, esc, greeting, heading, label, layout, note, panel, para, strong

ROLE_DESCRIPTIONS = {
    "admin": "full access to manage the project, invite members and view all data",
    "member": "access to view analytics, create events and export data",
    "viewer": "read-only access to the project's analytics and events",
}


def role_panel(role: str) -> str:
    """Shared with the new-user invitation."""
    desc = ROLE_DESCRIPTIONS.get(role.lower(), "access to the project")
    return panel(
        label("Your role")
        + f'<p class="ac-ink" style="margin: 0; font-size: 16px; line-height: 24px; font-weight: 600; color: #09090b;">{esc(role.capitalize())}</p>'
        + f'<p class="ac-muted" style="margin: 2px 0 0 0; font-size: 13px; line-height: 20px; color: #71717a;">Gives you {esc(desc)}.</p>'
    )


def get_invitation_email_html(
    invitee_name: Optional[str],
    project_name: str,
    inviter_name: str,
    role: str,
    dashboard_link: str,
) -> str:
    content = (
        heading(f"Join {project_name} on AgentCost")
        + greeting(invitee_name)
        + para(f"{strong(inviter_name)} invited you to the {strong(project_name)} project.")
        + role_panel(role)
        + button(dashboard_link, "View invitation")
        + note("You can accept or decline the invitation from your dashboard.")
    )
    return layout(
        content,
        preheader=f"{inviter_name} invited you to {project_name}.",
        notice="You received this because a project member invited this address. "
        "If you don&rsquo;t want to join, you can ignore this email.",
    )
