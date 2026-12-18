"""Internal notice of new feedback, sent to the AgentCost admin address."""

from ._base import button, esc, heading, layout, panel, rows


def get_feedback_admin_email_html(
    feedback_type: str,
    title: str,
    description: str,
    submitted_by: str,
    link: str,
) -> str:
    content = (
        heading("New feedback")
        + panel(rows([("Type", esc(feedback_type)), ("From", esc(submitted_by))]))
        + panel(
            f'<p class="ac-ink" style="margin: 0 0 6px 0; font-size: 15px; line-height: 24px; font-weight: 600; color: #09090b;">{esc(title)}</p>'
            + f'<p class="ac-text" style="margin: 0; font-size: 15px; line-height: 24px; color: #3f3f46;">{esc(description).replace(chr(10), "<br>")}</p>'
        )
        + button(link, "Review feedback")
    )
    return layout(content, preheader=f"{feedback_type}: {title}")
