"""
Email Service using Resend

Handles all outgoing emails: verification, password reset, invitations, feedback.
Templates live in the ``email_templates`` package to keep this module lean.
"""

import resend
import asyncio
from typing import Optional

from ..config import get_settings
from .email_templates import (
    get_verification_email_html,
    get_password_reset_email_html,
    get_invitation_email_html,
    get_new_user_invitation_email_html,
    get_feedback_admin_email_html,
    get_feedback_update_email_html,
    get_admin_direct_email_html,
    get_welcome_email_html,
    get_account_deletion_email_html,
    get_budget_alert_email_html,
    get_price_watch_confirm_email_html,
    get_price_watch_digest_email_html,
)

settings = get_settings()

# Configure Resend with settings from config
resend.api_key = settings.resend_api_key

SENDER_EMAIL = settings.resend_sender_email
SENDER_NAME = settings.resend_sender_name
FRONTEND_URL = settings.frontend_url


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _send(
    to: str | list[str],
    subject: str,
    html: str,
    *,
    reply_to: Optional[str] = None,
    headers: Optional[dict[str, str]] = None,
    sender: Optional[str] = None,
) -> bool:
    """Low-level send wrapper used by every public function.

    ``sender`` is a full From value ("Name <address>"); the system sender
    is used when it is omitted.
    """
    if not resend.api_key:
        print(f"[EMAIL] RESEND_API_KEY not set - skipping email to {to}")
        return False

    try:
        recipients = [to] if isinstance(to, str) else to
        params = {
            "from": sender or f"{SENDER_NAME} <{SENDER_EMAIL}>",
            "to": recipients,
            "subject": subject,
            "html": html,
        }
        if reply_to:
            params["reply_to"] = reply_to
        if headers:
            params["headers"] = headers

        response = resend.Emails.send(params)

        if response and response.get("id"):
            print(f"[EMAIL] Email sent to {to} (id: {response['id']})")
            return True

        print(f"[EMAIL] Failed to send email to {to}: {response}")
        return False
    except Exception as e:
        print(f"[EMAIL] Error sending email to {to}: {e}")
        return False


async def _send_async(
    to: str | list[str],
    subject: str,
    html: str,
    *,
    reply_to: Optional[str] = None,
    headers: Optional[dict[str, str]] = None,
    sender: Optional[str] = None,
) -> bool:
    """Async wrapper that runs the blocking _send in a thread executor."""
    return await asyncio.to_thread(
        _send, to, subject, html, reply_to=reply_to, headers=headers, sender=sender
    )


async def send_lifecycle_email(
    email: str,
    subject: str,
    html: str,
    *,
    reply_to: Optional[str] = None,
    headers: Optional[dict[str, str]] = None,
    sender: Optional[str] = None,
) -> bool:
    """Send an already-rendered lifecycle email (see outreach_service)."""
    return await _send_async(
        email, subject, html, reply_to=reply_to, headers=headers, sender=sender
    )


# ---------------------------------------------------------------------------
# Public email senders
# ---------------------------------------------------------------------------


async def send_verification_email(
    email: str,
    token: str,
    name: Optional[str] = None,
) -> bool:
    """Send email verification link to user."""
    verification_link = f"{FRONTEND_URL}/auth/verify-email?token={token}"
    html = get_verification_email_html(name, verification_link)
    return await _send_async(email, "Confirm your email address for AgentCost", html)


async def send_password_reset_email(
    email: str,
    token: str,
    name: Optional[str] = None,
) -> bool:
    """Send password reset link to user."""
    reset_link = f"{FRONTEND_URL}/auth/reset-password?token={token}"
    html = get_password_reset_email_html(name, reset_link)
    return await _send_async(email, "Reset your AgentCost password", html)


async def send_invitation_email(
    email: str,
    project_name: str,
    inviter_name: str,
    role: str,
    invitee_name: Optional[str] = None,
) -> bool:
    """Send project invitation email to an existing user."""
    dashboard_link = FRONTEND_URL
    html = get_invitation_email_html(
        invitee_name, project_name, inviter_name, role, dashboard_link
    )
    return await _send_async(
        email,
        f"You've been invited to {project_name} on AgentCost",
        html,
    )


async def send_new_user_invitation_email(
    email: str,
    project_name: str,
    inviter_name: str,
    role: str,
) -> bool:
    """Send project invitation email to an unregistered user."""
    register_link = f"{FRONTEND_URL}/auth/register"
    html = get_new_user_invitation_email_html(
        email, project_name, inviter_name, role, register_link
    )
    return await _send_async(
        email,
        f"You've been invited to {project_name} on AgentCost",
        html,
    )


async def send_feedback_admin_notification(
    feedback_id: str,
    feedback_type: str,
    title: str,
    description: str,
    submitted_by: str,
) -> bool:
    """Notify admins that new feedback has been submitted."""
    admin_email = settings.feedback_admin_email
    if not admin_email:
        print("[EMAIL] Feedback admin email not configured - skipping notification")
        return False

    link = f"{FRONTEND_URL}/feedback?feedback_id={feedback_id}"
    html = get_feedback_admin_email_html(
        feedback_type=feedback_type,
        title=title,
        description=description,
        submitted_by=submitted_by,
        link=link,
    )
    return await _send_async(admin_email, "New feedback submitted", html)


async def send_feedback_update_email(
    email: str,
    title: str,
    status: str,
    admin_response: Optional[str],
    name: Optional[str] = None,
    feedback_id: Optional[str] = None,
) -> bool:
    """Notify a user about a feedback status update."""
    link_suffix = f"?feedback_id={feedback_id}" if feedback_id else ""
    link = f"{FRONTEND_URL}/feedback{link_suffix}"
    html = get_feedback_update_email_html(
        name=name,
        title=title,
        status=status,
        admin_response=admin_response,
        link=link,
    )
    return await _send_async(email, "Your feedback has been updated", html)


async def send_welcome_email(
    email: str,
    name: Optional[str] = None,
) -> bool:
    """Send the welcome email to a new user.

    It never mentions signup order: the user number and early-adopter badge
    are visible to admins only.
    """
    html = get_welcome_email_html(name=name, dashboard_link=FRONTEND_URL)
    return await _send_async(email, "Welcome to AgentCost", html)


async def send_account_deletion_email(
    email: str,
    name: Optional[str],
    grace_expiry_date: str,
) -> bool:
    """
    Notify user that their account is scheduled for deletion.
    
    Includes grace period expiry date and reactivation link.
    """
    login_link = f"{FRONTEND_URL}/auth/login"
    grace_days = settings.deletion_grace_days
    
    html = get_account_deletion_email_html(
        email=email,
        name=name,
        grace_days=grace_days,
        expiry_date=grace_expiry_date,
        login_link=login_link,
    )
    
    return await _send_async(
        email, 
        "Action Required: Account Deletion Scheduled", 
        html
    )


async def send_budget_alert_email(
    email: str,
    *,
    project_name: str,
    threshold_percent: float,
    utilization_percent: float,
    spent_amount: float,
    budget_amount: float,
    period_key: str,
    enforcement_mode: str,
    recipient_name: Optional[str] = None,
    currency: str = "USD",
) -> bool:
    """Notify a project owner / admin about a crossed budget threshold."""
    dashboard_link = f"{FRONTEND_URL}/settings"
    is_cap = enforcement_mode.lower() == "hard_cap" and utilization_percent >= 100

    if is_cap:
        subject = f"[AgentCost] Budget hard cap reached for {project_name}"
    else:
        subject = (
            f"[AgentCost] {int(round(threshold_percent))}% budget threshold "
            f"crossed for {project_name}"
        )

    html = get_budget_alert_email_html(
        project_name=project_name,
        threshold_percent=threshold_percent,
        utilization_percent=utilization_percent,
        spent_amount=spent_amount,
        budget_amount=budget_amount,
        period_key=period_key,
        enforcement_mode=enforcement_mode,
        dashboard_link=dashboard_link,
        recipient_name=recipient_name,
        currency=currency,
    )
    return await _send_async(email, subject, html)


async def send_price_watch_confirm_email(email: str, *, models: list[str], confirm_token: str) -> bool:
    """Double opt-in for model price alerts."""
    link = f"{FRONTEND_URL}/alerts/confirm?token={confirm_token}"
    html = get_price_watch_confirm_email_html(models=models, confirm_link=link)
    return await _send_async(email, "Confirm your AgentCost model alerts", html)


async def send_price_watch_digest_email(email: str, *, changes: list[dict], token: str) -> bool:
    """The models a subscriber watches changed price or got a retirement date."""
    names = sorted({c["model"] for c in changes})
    subject = (
        f"{names[0]} changed" if len(names) == 1 else f"{len(names)} of your models changed"
    )
    html = get_price_watch_digest_email_html(
        changes=changes,
        manage_link=f"{FRONTEND_URL}/docs/models",
        unsubscribe_link=f"{FRONTEND_URL}/alerts/unsubscribe?token={token}",
    )
    return await _send_async(email, f"[AgentCost] {subject}", html)


def send_admin_email(to: str, subject: str, body: str) -> bool:
    """
    Send a direct email from the admin panel.

    Public wrapper around ``_send`` that applies the standard admin
    email template so callers do not need to construct raw HTML.
    """
    html = get_admin_direct_email_html(body)
    return _send(to, subject, html)
