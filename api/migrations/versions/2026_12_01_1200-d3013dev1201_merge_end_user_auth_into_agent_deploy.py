"""Join End User Auth to the deployed Agent migration history.

Revision ID: d3013dev1201
Revises: c1120oauthfix, 6ef794ace1e2
Create Date: 2026-12-01

Deploy already has the BYOA schema through its historical revisions. This
joins the new End User Auth branch without replaying consolidated BYOA DDL.
"""

revision = "d3013dev1201"
down_revision = ("c1120oauthfix", "6ef794ace1e2")
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Join the two applied histories without changing schema or data."""
    pass


def downgrade() -> None:
    """Restore both predecessor heads without changing their schema or data."""
    pass
