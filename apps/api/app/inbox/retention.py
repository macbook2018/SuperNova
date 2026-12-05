import asyncio
from contextlib import asynccontextmanager, suppress

import structlog
from sqlalchemy import select

from app.billing.refund_workflow import refund_lifespan
from app.db.session import SessionLocal, get_db
from app.inbox.service import purge_expired, recording_policy
from app.models.inbox import InboxSettings


def sweep():
    with SessionLocal() as db:
        tenants = db.scalars(select(InboxSettings.tenant_id)).all()
        for tenant_id in tenants:
            if policy := recording_policy(db, tenant_id):
                purge_expired(db, policy)
            db.commit()


@asynccontextmanager
async def lifespan(app):
    async with refund_lifespan(app):
        if get_db in app.dependency_overrides:
            yield
            return

        async def poll():
            while True:
                try:
                    await asyncio.to_thread(sweep)
                except Exception:
                    structlog.get_logger().exception("inbox_retention_failed")
                await asyncio.sleep(3600)

        task = asyncio.create_task(poll())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
