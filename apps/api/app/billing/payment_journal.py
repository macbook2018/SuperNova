"""Balanced sandbox postings. Callers serialize changes by locking the tenant first."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.billing import BillingLedgerAccount, BillingLedgerPosting, BillingLedgerTransaction
from app.models.payments import PaymentOrder, PaymentRefund


def _account_key(tenant_id: UUID, kind: str, currency: str) -> str:
    return f"tenant:{tenant_id}:sandbox:{kind}:{currency}"


def _account(db: Session, tenant_id: UUID, kind: str, currency: str) -> BillingLedgerAccount:
    key = _account_key(tenant_id, kind, currency)
    account = db.scalar(select(BillingLedgerAccount).where(BillingLedgerAccount.account_key == key))
    if account is None:
        account = BillingLedgerAccount(
            tenant_id=tenant_id, kind=kind, currency=currency, account_key=key
        )
        db.add(account)
        db.flush()
    return account


def wallet_balance_minor(db: Session, tenant_id: UUID, currency: str) -> int:
    return int(
        db.scalar(
            select(func.coalesce(func.sum(BillingLedgerPosting.amount_minor), 0))
            .join(BillingLedgerAccount, BillingLedgerPosting.account_id == BillingLedgerAccount.id)
            .where(BillingLedgerAccount.account_key == _account_key(tenant_id, "wallet", currency))
        )
        or 0
    )


def pending_topup_refunds_minor(db: Session, tenant_id: UUID, currency: str) -> int:
    return int(
        db.scalar(
            select(func.coalesce(func.sum(PaymentRefund.amount_minor), 0))
            .join(PaymentOrder, PaymentOrder.id == PaymentRefund.order_id)
            .where(
                PaymentOrder.tenant_id == tenant_id,
                PaymentOrder.currency == currency,
                PaymentOrder.kind == "topup",
                PaymentRefund.state == "pending",
            )
        )
        or 0
    )


def post_transaction(
    db: Session,
    *,
    tenant_id: UUID,
    currency: str,
    kind: str,
    reference_id: str,
    idempotency_key: str,
    positive_account: str,
    negative_account: str,
    amount_minor: int,
    metadata: dict | None = None,
) -> BillingLedgerTransaction:
    if amount_minor <= 0 or positive_account == negative_account:
        raise ValueError("a journal transaction requires a positive amount and distinct accounts")
    details = dict(metadata or {}, tenant_id=str(tenant_id))
    existing = db.scalar(
        select(BillingLedgerTransaction).where(
            BillingLedgerTransaction.idempotency_key == idempotency_key
        )
    )
    if existing:
        account_amounts = dict(
            db.execute(
                select(BillingLedgerAccount.account_key, BillingLedgerPosting.amount_minor)
                .join(
                    BillingLedgerPosting, BillingLedgerPosting.account_id == BillingLedgerAccount.id
                )
                .where(BillingLedgerPosting.transaction_id == existing.id)
            ).all()
        )
        expected = {
            _account_key(tenant_id, positive_account, currency): amount_minor,
            _account_key(tenant_id, negative_account, currency): -amount_minor,
        }
        if (
            existing.mode != "sandbox"
            or existing.kind != kind
            or existing.currency != currency
            or existing.reference_id != reference_id
            or existing.metadata_json != details
            or expected != account_amounts
        ):
            raise ValueError("conflicting journal idempotency key")
        return existing
    positive = _account(db, tenant_id, positive_account, currency)
    negative = _account(db, tenant_id, negative_account, currency)
    journal = BillingLedgerTransaction(
        idempotency_key=idempotency_key,
        kind=kind,
        mode="sandbox",
        currency=currency,
        reference_id=reference_id,
        metadata_json=details,
    )
    db.add(journal)
    db.flush()
    db.add_all(
        [
            BillingLedgerPosting(
                transaction_id=journal.id, account_id=positive.id, amount_minor=amount_minor
            ),
            BillingLedgerPosting(
                transaction_id=journal.id, account_id=negative.id, amount_minor=-amount_minor
            ),
        ]
    )
    db.flush()
    return journal
