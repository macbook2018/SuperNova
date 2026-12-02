import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

CONFIG = Path(__file__).resolve().parents[1] / "alembic.ini"
STAGING_REVISION = "0020_persona_followup"
DRAFT_REVISION = "0012_bot_runtime"
RUNTIME_HEAD = "0021_merge_bot_runtime"
CHANNEL_HEAD = "0023_wecom_kf"
FINANCE_REVISION = "0023_payment_finance"
FINANCE_HEAD = "0024_merge_finance_runtime"
PHASE8_HEAD = "0024_merge_phase7_channels"


def test_runtime_branches_converge():
    scripts = ScriptDirectory.from_config(Config(str(CONFIG)))
    head = scripts.get_current_head()
    assert head is not None
    ancestors = {revision.revision for revision in scripts.walk_revisions(head=head)}
    assert {
        STAGING_REVISION,
        DRAFT_REVISION,
        "0012_platform_rbac",
        RUNTIME_HEAD,
        CHANNEL_HEAD,
        FINANCE_REVISION,
        FINANCE_HEAD,
        PHASE8_HEAD,
    } <= ancestors


@pytest.fixture
def empty_database():
    url = os.environ.get("SUPERNOVA_DATABASE_URL", "")
    if not url.startswith("postgresql"):
        pytest.skip("PostgreSQL migration test requires SUPERNOVA_DATABASE_URL")
    # A real empty database also exercises extension installation on first boot.
    name = f"sn_runtime_migration_{uuid4().hex}"
    database_url = make_url(url).set(database=name)
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0')
        try:
            yield database_url
        finally:
            with admin.connect() as conn:
                conn.exec_driver_sql(f'DROP DATABASE "{name}"')
    finally:
        admin.dispose()


@pytest.mark.parametrize(
    "previous",
    (
        None,
        STAGING_REVISION,
        DRAFT_REVISION,
        RUNTIME_HEAD,
        CHANNEL_HEAD,
        FINANCE_REVISION,
        FINANCE_HEAD,
        PHASE8_HEAD,
    ),
)
def test_runtime_upgrade_preserves_existing_data(empty_database, previous):
    engine = create_engine(empty_database)
    env = {**os.environ, "SUPERNOVA_DATABASE_URL": empty_database.render_as_string(False)}
    apply = [sys.executable, "-m", "alembic", "-c", str(CONFIG), "upgrade"]
    tenant = uuid4()
    version = text("SELECT version_num FROM alembic_version")
    try:
        if previous:
            subprocess.run([*apply, previous], env=env, check=True)
            with engine.begin() as conn:
                assert conn.execute(version).scalars().all() == [previous]
                conn.execute(
                    text("INSERT INTO tenants (id,name) VALUES (:id,'upgrade')"), {"id": tenant}
                )
        subprocess.run([*apply, "head"], env=env, check=True)
        with engine.connect() as conn:
            head = ScriptDirectory.from_config(Config(str(CONFIG))).get_current_head()
            assert conn.execute(version).scalars().all() == [head]
            tables = set(inspect(conn).get_table_names())
            assert {
                "bot_instances",
                "bot_runtime_credentials",
                "platform_roles",
                "billing_payment_orders",
                "billing_invoice_requests",
                "channel_accounts",
                "wecom_kf_messages",
            } <= tables
            assert "knowledge_query_mode" in {
                col["name"] for col in inspect(conn).get_columns("personas")
            }
            if previous:
                assert (
                    conn.scalar(text("SELECT name FROM tenants WHERE id=:id"), {"id": tenant})
                    == "upgrade"
                )
    finally:
        engine.dispose()
