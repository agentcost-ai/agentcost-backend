"""Welcome email template for new users — sent after successful registration."""

from typing import Optional
from ._base import base_wrapper, cta_button, esc


def get_welcome_email_html(
    name: Optional[str],
    dashboard_link: str,
) -> str:
    display_name = esc(name) if name else "there"

    body = f"""\
    <tr>
        <td style="padding: 40px;">
            <h2 style="margin: 0 0 16px 0; font-size: 22px; font-weight: 600; color: #ffffff;">Welcome to AgentCost!</h2>
            <p style="margin: 0 0 24px 0; font-size: 15px; line-height: 1.6; color: #a1a1aa;">Hey {display_name},</p>
            <p style="margin: 0 0 8px 0; font-size: 15px; line-height: 1.6; color: #a1a1aa;">
                Thank you for joining AgentCost &mdash; the developer-first platform for tracking, analysing, and optimising your AI&nbsp;agent costs.
            </p>
            <p style="margin: 0 0 8px 0; font-size: 15px; line-height: 1.6; color: #a1a1aa;">
                Your feedback directly shapes the product. We read every suggestion and prioritise features based on what our community needs most.
            </p>

            <!-- What you get -->
            <table role="presentation" style="width: 100%; margin: 24px 0; border-collapse: collapse;">
                <tr>
                    <td style="padding: 20px; background-color: #1c1c1f; border-radius: 8px; border: 1px solid #27272a;">
                        <p style="margin: 0 0 12px 0; font-size: 14px; font-weight: 600; color: #ffffff;">Here&rsquo;s what you can do right away:</p>
                        <table role="presentation" style="width: 100%; border-collapse: collapse;">
                            <tr>
                                <td style="padding: 6px 0; font-size: 14px; color: #a1a1aa;">&#x2022;&ensp;Install the SDK and start tracking LLM calls in under 2 minutes</td>
                            </tr>
                            <tr>
                                <td style="padding: 6px 0; font-size: 14px; color: #a1a1aa;">&#x2022;&ensp;View per-agent and per-model cost breakdowns on your dashboard</td>
                            </tr>
                            <tr>
                                <td style="padding: 6px 0; font-size: 14px; color: #a1a1aa;">&#x2022;&ensp;Get automated optimisation recommendations to cut costs</td>
                            </tr>
                            <tr>
                                <td style="padding: 6px 0; font-size: 14px; color: #a1a1aa;">&#x2022;&ensp;Detect caching opportunities and duplicate queries</td>
                            </tr>
                        </table>
                    </td>
                </tr>
            </table>

            {cta_button(dashboard_link, "Open Dashboard")}

            <p style="margin: 32px 0 0 0; font-size: 13px; line-height: 1.6; color: #71717a;">
                Questions or ideas? Reply to this email or use the feedback button in the dashboard &mdash; we&rsquo;d love to hear from you.
            </p>
        </td>
    </tr>"""

    return base_wrapper(body)
