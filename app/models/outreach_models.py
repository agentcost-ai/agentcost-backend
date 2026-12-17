"""
AgentCost Backend - Lifecycle email models

Admin-controlled policy for email verification and the lifecycle emails sent
to accounts: confirmation reminders, onboarding, check-ins and re-engagement.

* OutreachSettings  -- one row (id=1): verification policy and sending rules
* OutreachCampaign  -- one row per email kind: copy, timing, automatic on/off
* OutreachSend      -- every lifecycle email sent, automatic or manual
"""

from sqlalchemy import (
    Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint,
)
from sqlalchemy.sql import func

from ..common import generate_uuid
from ..database import Base


class OutreachSettings(Base):
    """Singleton (id=1) holding the verification policy and sending rules.

    Everything here defaults to "off": deploying this changes nothing for
    users until an admin turns a policy on.
    """

    __tablename__ = "outreach_settings"

    id = Column(Integer, primary_key=True, default=1)

    # Verification policy. When required, an unconfirmed account keeps full
    # use of the dashboard for grace_days, then must confirm to continue.
    # SDK ingestion is never blocked: a customer's agents keep reporting.
    verification_required = Column(Boolean, default=False, nullable=False)
    verification_grace_days = Column(Integer, default=7, nullable=False)
    # When the policy was switched on. Accounts older than this get the full
    # grace period from this moment, so enabling it never locks anyone out
    # on the spot.
    verification_enforced_since = Column(DateTime(timezone=True), nullable=True)

    # Sending rules for lifecycle emails. The sender defaults to the
    # system address (RESEND_SENDER_EMAIL); a friendlier one such as
    # team@ suits emails that invite replies. Must be on the verified domain.
    from_name = Column(String(100), nullable=True)
    from_email = Column(String(320), nullable=True)
    reply_to_email = Column(String(320), nullable=True)
    daily_send_limit = Column(Integer, default=200, nullable=False)
    min_hours_between_emails = Column(Integer, default=48, nullable=False)

    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    updated_by_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class OutreachCampaign(Base):
    """Copy, timing and automation state for one kind of lifecycle email.

    Rows are created from the defaults in outreach_service on first read, so
    the admin always starts from finished copy rather than a blank form.
    """

    __tablename__ = "outreach_campaigns"

    kind = Column(String(40), primary_key=True)
    enabled = Column(Boolean, default=False, nullable=False)
    # Days after the campaign's trigger (signup, inactivity...) or, for the
    # final verification notice, days before the deadline.
    delay_days = Column(Integer, nullable=False)
    subject = Column(String(200), nullable=False)
    body = Column(Text, nullable=False)
    cta_label = Column(String(60), nullable=True)
    # When automation was last switched on. Automatic sends only reach
    # accounts whose trigger falls after this, so turning a campaign on never
    # mails the whole existing user base at once.
    enabled_at = Column(DateTime(timezone=True), nullable=True)

    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    updated_by_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class OutreachSend(Base):
    """One lifecycle email to one user.

    ``dedupe_key`` makes automatic sends race-proof across workers: the row is
    inserted before the email goes out, and the unique constraint stops a
    second process from sending the same email to the same person.
    """

    __tablename__ = "outreach_sends"

    id = Column(String(36), primary_key=True, default=generate_uuid)
    user_id = Column(String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    kind = Column(String(40), nullable=False)  # campaign kind, or "custom"
    trigger = Column(String(10), nullable=False)  # "auto" or "manual"
    dedupe_key = Column(String(120), nullable=False)
    subject = Column(String(200), nullable=False)
    status = Column(String(10), nullable=False, default="sending")  # sending, sent, failed
    admin_id = Column(String(36), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key", name="uq_outreach_user_dedupe"),
        Index("idx_outreach_sends_user", "user_id", "created_at"),
        Index("idx_outreach_sends_created", "created_at"),
    )
