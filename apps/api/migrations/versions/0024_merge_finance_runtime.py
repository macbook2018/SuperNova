"""Merge the payment finance and bot runtime migration branches."""

revision = "0024_merge_finance_runtime"
down_revision = ("0023_payment_finance", "0021_merge_bot_runtime")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
