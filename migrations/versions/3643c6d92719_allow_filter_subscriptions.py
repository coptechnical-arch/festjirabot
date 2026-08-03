"""allow filter subscriptions

Revision ID: 3643c6d92719
Revises: 5d10ccbefcd5
Create Date: 2026-08-03 15:05:53.537306
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "3643c6d92719"
down_revision: str | None = "5d10ccbefcd5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Saved Jira filters become a subscription target of their own.

    Storing the filter id (rather than a snapshot of its JQL) means edits to
    the filter in Jira are picked up automatically.
    """
    op.drop_constraint("ck_subscriptions_target_type", "subscriptions", type_="check")
    op.create_check_constraint(
        "ck_subscriptions_target_type",
        "subscriptions",
        "target_type IN ('project','issue','jql','filter')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM subscriptions WHERE target_type = 'filter'")
    op.drop_constraint("ck_subscriptions_target_type", "subscriptions", type_="check")
    op.create_check_constraint(
        "ck_subscriptions_target_type",
        "subscriptions",
        "target_type IN ('project','issue','jql')",
    )
