"""capture handoff v2: capture_mode and server_hints on visits

Revision ID: 0019
Revises: 0018
Created: 2026-12-15

ADR-0034; SPEC F3.AC5, F3.AC6 and section 11 row 42; DATA_MODEL section 5.1.

`capture_mode` says how a visit was enriched: the page's own report (`client_js`), the
sweeper with server facts only (`server_fallback`), or the no-script marker
(`js_blocked`). `server_hints` holds what the request itself said about the device, each
value with its source -- shown, never read by the classifier or the inference engine.

Existing finalised visits are backfilled from their stage: every `enriched` visit had its
page's report, every `server_only` one did not. NULL stays legal for any stage (pending
and rate-limited rows, and visits written before this revision by other paths), but a
mode can never contradict its stage.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CAPTURE_MODE = pg.ENUM(
    "client_js", "server_fallback", "js_blocked", name="capture_mode", create_type=False
)


def upgrade() -> None:
    CAPTURE_MODE.create(op.get_bind(), checkfirst=True)
    op.add_column("visits", sa.Column("capture_mode", CAPTURE_MODE, nullable=True))
    op.add_column("visits", sa.Column("server_hints", pg.JSONB(), nullable=True))

    op.execute(
        """
        UPDATE visits
        SET capture_mode = CASE stage
            WHEN 'enriched' THEN 'client_js'::capture_mode
            ELSE 'server_fallback'::capture_mode
        END
        WHERE stage IN ('enriched', 'server_only')
        """
    )

    op.create_check_constraint(
        "capture_mode_matches_stage",
        "visits",
        "capture_mode IS NULL"
        " OR (capture_mode = 'client_js' AND stage = 'enriched')"
        " OR (capture_mode IN ('server_fallback', 'js_blocked') AND stage = 'server_only')",
    )


def downgrade() -> None:
    # Forward-only in practice (F14.AC6); kept so a development database can step back.
    op.drop_constraint("capture_mode_matches_stage", "visits", type_="check")
    op.drop_column("visits", "server_hints")
    op.drop_column("visits", "capture_mode")
    CAPTURE_MODE.drop(op.get_bind(), checkfirst=True)
