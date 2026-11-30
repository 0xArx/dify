"""Join the deployed SaaS End User schema with the upstream Knowledge history.

Revision ID: 6ef794ace1e2
Revises: d9e4f1a7c258, 6b1d2f4e8a90

Main uses this revision for a squash of DDL already deployed incrementally
on SaaS. Retain both parent histories so Alembic only runs missing work.
"""

revision = "6ef794ace1e2"
down_revision = ("d9e4f1a7c258", "6b1d2f4e8a90")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Join both applied revisions without rebuilding tables or replaying backfills."""


def downgrade() -> None:
    """Restore both parent stamps without dropping data owned by their revisions."""
