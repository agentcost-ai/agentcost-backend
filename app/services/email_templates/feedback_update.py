"""Status update on feedback a user submitted."""

from typing import Optional

from ._base import button, esc, greeting, heading, label, layout, panel, para, rows, strong

STATUS_LABELS = {
    "open": "Open",
    "in_progress": "In progress",
    "completed": "Completed",
    "rejected": "Not planned",
    "duplicate": "Duplicate",
}


def get_feedback_update_email_html(
    name: Optional[str],
    title: str,
    status: str,
    admin_response: Optional[str],
    link: str,
) -> str:
    response = ""
    if admin_response:
        response = panel(
            label("Our response")
            + f'<p class="ac-text" style="margin: 0; font-size: 15px; line-height: 24px; color: #3f3f46;">{esc(admin_response).replace(chr(10), "<br>")}</p>'
        )
    content = (
        heading("Update on your feedback")
        + greeting(name)
        + para(f"There&rsquo;s an update on {strong(title)}.")
        + panel(rows([("Status", esc(STATUS_LABELS.get(status, status)))]))
        + response
        + button(link, "View request")
    )
    return layout(
        content,
        preheader=f"Status: {STATUS_LABELS.get(status, status)}. {title}",
        notice="You received this because you sent feedback to AgentCost.",
    )
