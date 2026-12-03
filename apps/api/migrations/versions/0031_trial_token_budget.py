"""Use a shared raw input-plus-output Token budget for the private trial."""

from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa
from alembic import op

revision = "0031_trial_token_budget"
down_revision = "0030_private_trial"
branch_labels = None
depends_on = None

TRIAL = uuid5(NAMESPACE_URL, "supernova/billing/private-day-trial/v1")


def _change(old_code, code, unit, units):
    db = op.get_bind()
    rights = sa.Table("billing_plan_entitlements", sa.MetaData(), autoload_with=db)
    result = db.execute(
        rights.update()
        .where(rights.c.plan_id == TRIAL, rights.c.resource_code == old_code)
        .values(resource_code=code, unit=unit, included_units=units, hard_limit_units=units)
    )
    if result.rowcount != 1:
        raise RuntimeError("Expected exactly one private trial allowance")


def upgrade():
    _change("chat_rounds", "trial_tokens", "Token", 30_000)


def downgrade():
    _change("trial_tokens", "chat_rounds", "轮", 30)
