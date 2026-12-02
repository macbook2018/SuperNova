"""Merge the deployed Phase 6/RBAC chain with the original AstrBot branch."""

from alembic import op

revision = "0021_merge_bot_runtime"
down_revision = ("0020_persona_followup", "0012_bot_runtime")
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Usage holds the authenticated instance ID as historical attribution. Deleting
    # the runtime must not erase that ID from previously recorded shadow usage.
    op.drop_constraint("fk_usage_records_bot_instance", "usage_records", type_="foreignkey")


def downgrade() -> None:
    # PostgreSQL validates existing rows first. If an attributed instance has
    # already been deleted, the rollback aborts without rewriting its history.
    op.create_foreign_key(
        "fk_usage_records_bot_instance",
        "usage_records",
        "bot_instances",
        ["bot_instance_id"],
        ["id"],
        ondelete="SET NULL",
    )
