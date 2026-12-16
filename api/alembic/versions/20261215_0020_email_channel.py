"""email channel: verified addresses, the admin's channel choice, sign-in alerts, sends

Revision ID: 0020
Revises: 0019
Created: 2026-12-15

ADR-0035; SPEC F8.AC7, F8.AC18-F8.AC21 and section 11 row 43; DATA_MODEL sections 3.1,
3.7 and 3.8.

* ``admins.email_verified_at`` -- set only by a verification link (decision 3);
  ``email_bounced_at`` and ``email_bounce_reason`` -- the provider reported a hard bounce,
  an invalid address or a block (decision 4);
* ``admins.recovery_channel`` -- ``telegram`` (the default, so nothing changes for an
  existing account) or ``email``; ``signin_alerts`` -- off by default;
* ``auth_challenge_kind`` gains ``email_verify``;
* ``email_messages`` -- one row per message sent, for the delivery check; 30 days.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # A new enum value may not be USED in the transaction that adds it; this revision
    # only adds it, and nothing below refers to it.
    op.execute("ALTER TYPE auth_challenge_kind ADD VALUE IF NOT EXISTS 'email_verify'")

    op.add_column("admins", sa.Column("email_verified_at", sa.DateTime(timezone=True)))
    op.add_column("admins", sa.Column("email_bounced_at", sa.DateTime(timezone=True)))
    op.add_column("admins", sa.Column("email_bounce_reason", sa.Text()))
    op.add_column(
        "admins",
        sa.Column("recovery_channel", sa.Text(), nullable=False, server_default="telegram"),
    )
    op.add_column(
        "admins",
        sa.Column("signin_alerts", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_check_constraint(
        "recovery_channel_known", "admins", "recovery_channel IN ('telegram', 'email')"
    )
    # A bounced address is not a verified one (decision 4): the job clears the one when
    # it sets the other, and the database refuses the contradiction.
    op.create_check_constraint(
        "bounced_is_not_verified",
        "admins",
        "email_bounced_at IS NULL OR email_verified_at IS NULL",
    )

    op.create_table(
        "email_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("admin_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("recipient", pg.CITEXT(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("provider_message_id", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default="sent"),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column(
            "sent_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["admin_id"], ["admins.id"], ondelete="SET NULL", name="fk_email_messages_admin_id"
        ),
        sa.CheckConstraint(
            "purpose IN ('verify', 'invite', 'reset', 'signin_alert', 'test')",
            name="purpose_known",
        ),
        sa.CheckConstraint(
            "status IN ('sent', 'delivered', 'deferred', 'bounced', 'blocked', 'invalid', "
            "'failed', 'unknown')",
            name="status_known",
        ),
    )
    # The delivery check's queue: messages whose outcome is not final yet.
    op.create_index(
        "ix_email_messages_pending",
        "email_messages",
        ["sent_at"],
        postgresql_where=sa.text("status IN ('sent', 'deferred')"),
    )
    op.create_index("ix_email_messages_admin_id_sent_at", "email_messages", ["admin_id", "sent_at"])


def downgrade() -> None:
    # Forward-only in practice (F14.AC6). The enum value stays: PostgreSQL cannot drop one.
    op.drop_index("ix_email_messages_admin_id_sent_at", table_name="email_messages")
    op.drop_index("ix_email_messages_pending", table_name="email_messages")
    op.drop_table("email_messages")
    op.drop_constraint("bounced_is_not_verified", "admins", type_="check")
    op.drop_constraint("recovery_channel_known", "admins", type_="check")
    op.drop_column("admins", "signin_alerts")
    op.drop_column("admins", "recovery_channel")
    op.drop_column("admins", "email_bounce_reason")
    op.drop_column("admins", "email_bounced_at")
    op.drop_column("admins", "email_verified_at")
