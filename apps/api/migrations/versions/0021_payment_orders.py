"""Add isolated payment orders, refund instructions and verified provider evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0021_payment_orders"
down_revision = "0020_persona_followup"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint("ck_billing_ledger_transaction_mode", "billing_ledger_transactions")
    op.create_check_constraint(
        "ck_billing_ledger_transaction_mode",
        "billing_ledger_transactions",
        "mode IN ('shadow','sandbox','live')",
    )
    op.create_table(
        "billing_payment_orders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("plan_id", sa.Uuid(), sa.ForeignKey("billing_plans.id")),
        sa.Column("subscription_id", sa.Uuid(), sa.ForeignKey("tenant_subscriptions.id")),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("refunded_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("currency_exponent", sa.Integer(), nullable=False),
        sa.Column("pricing_snapshot", sa.JSON(), nullable=False),
        sa.Column("provider", sa.String(24), nullable=False),
        sa.Column("merchant_id", sa.String(100), nullable=False),
        sa.Column("provider_reference", sa.String(128)),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column(
            "payment_tx_id", sa.Uuid(), sa.ForeignKey("billing_ledger_transactions.id"), unique=True
        ),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name="uq_payment_order_key"),
        sa.UniqueConstraint(
            "provider",
            "merchant_id",
            "provider_reference",
            name="uq_payment_order_provider_reference",
        ),
        sa.CheckConstraint(
            "amount_minor > 0 AND refunded_minor BETWEEN 0 AND amount_minor",
            name="ck_payment_order_amount",
        ),
        sa.CheckConstraint(
            "kind IN ('topup','purchase','renew','upgrade','downgrade')",
            name="ck_payment_order_kind",
        ),
        sa.CheckConstraint(
            "state IN ('pending','failed','paid','partially_refunded','refunded')",
            name="ck_payment_order_state",
        ),
    )
    op.create_index(
        "ix_payment_orders_merchant_day",
        "billing_payment_orders",
        ["provider", "merchant_id", "paid_at"],
    )
    op.create_index(
        "uq_payment_pending_plan",
        "billing_payment_orders",
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("kind <> 'topup' AND state = 'pending'"),
        sqlite_where=sa.text("kind <> 'topup' AND state = 'pending'"),
    )
    op.create_table(
        "billing_payment_refunds",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "order_id", sa.Uuid(), sa.ForeignKey("billing_payment_orders.id"), nullable=False
        ),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("provider_reference", sa.String(128), unique=True),
        sa.Column(
            "refund_tx_id", sa.Uuid(), sa.ForeignKey("billing_ledger_transactions.id"), unique=True
        ),
        sa.Column("refunded_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("order_id", "idempotency_key", name="uq_payment_refund_key"),
        sa.CheckConstraint("amount_minor > 0", name="ck_payment_refund_amount"),
        sa.CheckConstraint(
            "state IN ('pending','failed','refunded')", name="ck_payment_refund_state"
        ),
    )
    op.create_index("ix_payment_refunds_day", "billing_payment_refunds", ["refunded_at"])
    op.create_table(
        "billing_payment_events",
        sa.Column("event_id", sa.String(128), primary_key=True),
        sa.Column(
            "order_id", sa.Uuid(), sa.ForeignKey("billing_payment_orders.id"), nullable=False
        ),
        sa.Column("refund_id", sa.Uuid(), sa.ForeignKey("billing_payment_refunds.id")),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("payload_hash", sa.String(64), nullable=False),
        sa.Column("provider_reference", sa.String(128), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_payment_events_order", "billing_payment_events", ["order_id"])
    op.create_table(
        "billing_simulator_statement",
        sa.Column("event_id", sa.String(128), primary_key=True),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("refund_id", sa.Uuid()),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("merchant_id", sa.String(100), nullable=False),
        sa.Column("provider_reference", sa.String(128), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_sim_statement_merchant_day",
        "billing_simulator_statement",
        ["merchant_id", "occurred_at"],
    )
    op.create_index(
        "ix_sim_statement_order_time", "billing_simulator_statement", ["order_id", "occurred_at"]
    )


def downgrade():
    # Removing the sandbox mode while journals exist would orphan their evidence.
    # Fail before dropping anything; normal operational rollback is by configuration.
    if (
        op.get_bind()
        .execute(sa.text("SELECT 1 FROM billing_ledger_transactions WHERE mode='sandbox' LIMIT 1"))
        .scalar()
    ):
        raise RuntimeError("sandbox ledger exists; disable collection and retain payment evidence")
    op.drop_table("billing_simulator_statement")
    op.drop_table("billing_payment_events")
    op.drop_table("billing_payment_refunds")
    op.drop_table("billing_payment_orders")
    op.drop_constraint("ck_billing_ledger_transaction_mode", "billing_ledger_transactions")
    op.create_check_constraint(
        "ck_billing_ledger_transaction_mode",
        "billing_ledger_transactions",
        "mode IN ('shadow','live')",
    )
