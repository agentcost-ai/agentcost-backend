"""Welcome email, sent after registration."""

from typing import Optional

from ._base import MONO, bullets, button, esc, greeting, heading, layout, note, para


def _code(text: str) -> str:
    return (
        f'<code class="ac-code" style="font-family: {MONO}; font-size: 13px; padding: 2px 6px; white-space: nowrap; '
        f'border-radius: 4px; background-color: #f4f4f5; color: #09090b;">{esc(text)}</code>'
    )


def get_welcome_email_html(name: Optional[str], dashboard_link: str) -> str:
    content = (
        heading("Welcome to AgentCost")
        + greeting(name)
        + para(
            "Your account is ready. AgentCost shows what your AI agents cost, broken down "
            "by agent, model and run, and points out where you can spend less."
        )
        + para("Getting started takes a few minutes:")
        + bullets(
            [
                "Create a project and an API key in the dashboard.",
                f"Install the SDK with {_code('pip install agentcost')} or {_code('npm install @agentcost/sdk')}.",
                "Send your first LLM calls and watch costs appear per agent and model.",
                "Review optimisation suggestions, such as caching and cheaper models.",
            ]
        )
        + button(dashboard_link, "Open dashboard")
        + note(
            "Questions or ideas? Use <strong>Feedback</strong> in the dashboard. "
            "We read every message."
        )
    )
    return layout(
        content,
        preheader="Your account is ready. Here is how to start tracking agent costs.",
        notice="You received this because you created an AgentCost account.",
    )
