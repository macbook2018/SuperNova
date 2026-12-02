"""Merge the Phase 5D finance and Phase 8 channel migration branches."""

revision = "0025_merge_finance_channels"
down_revision = ("0024_merge_finance_runtime", "0024_merge_phase7_channels")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
