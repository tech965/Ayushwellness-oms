"""Historical Order Recovery: shopify_recovery_scans / shopify_recovery_executions

Revision ID: a1f4c7e9b3d8
Revises: b6d8f0a2c4e6
Create Date: 2026-12-04 00:00:00.000000

Additive and reversible. Two new tables (`shopify_recovery_scans`,
`shopify_recovery_executions`) plus their two Postgres enum-backed
`status` columns (and `shopify_recovery_scans.source`) -- see
`app/models/shopify_recovery.py` for the full field list and the ORM's
own reasoning for not reusing `SyncJob`/`SyncError`. Includes
`shopify_recovery_scans.coverage_verified`/`coverage_note` from the
start (added here rather than as a follow-up migration, since this one
had not yet been applied to any real database when that need arose --
see that model's own docstring for the `scopes_verified` vs
`coverage_verified` distinction).

Also idempotently seeds two new permission codes (`INSERT ... WHERE NOT
EXISTS`, same style as `c3d9f1a7e5b2_seed_ims_permissions_and_roles.py`):

  shopify_recovery.read     -- granted to every role that currently
                                holds sync_jobs.read
  shopify_recovery.execute  -- granted to every role that currently
                                holds sync_jobs.manage

Grants are derived from `role_permissions`/`permissions` AT MIGRATION
TIME rather than a hardcoded role-name list, so this stays correct
however `sync_jobs.read`/`sync_jobs.manage` happen to be assigned on the
database this runs against (dev/staging/prod can differ) -- not run
against any real database as part of this change; see the plan's
"Hard safety constraints".

`downgrade()` drops both tables and their enums. The two permission
rows (and their role grants) are deliberately left in place -- they may
already be assigned to real users by the time this is ever downgraded;
leaving an unused permission is harmless (same policy as
`c9e1a5d3f7b2_remittance_reconciliation.py`).
"""

from __future__ import annotations

from collections.abc import Sequence

import app.db.base
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "a1f4c7e9b3d8"
down_revision: str | None = "b6d8f0a2c4e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GUID = app.db.base.GUID()
DT = app.db.base.AwareDateTime()
JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")

SCAN_STATUSES = ("queued", "running", "completed", "failed", "scope_denied")
SCAN_SOURCES = ("shopify_api", "csv_import")
EXECUTION_STATUSES = ("queued", "running", "completed", "failed")

NEW_PERMISSIONS = {
    "shopify_recovery.read": "View Historical Order Recovery scans and recovery executions",
    "shopify_recovery.execute": (
        "Run a Historical Order Recovery discovery scan / CSV import and confirm a gated "
        "recovery execution"
    ),
}


def _base_columns() -> list[sa.Column]:
    return [
        sa.Column("id", GUID, nullable=False),
        sa.Column("created_at", DT, server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", DT, server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    ]


def upgrade() -> None:
    bind = op.get_bind()

    postgresql.ENUM(*SCAN_STATUSES, name="shopify_recovery_scan_status").create(
        bind, checkfirst=True
    )
    postgresql.ENUM(*SCAN_SOURCES, name="shopify_recovery_scan_source").create(
        bind, checkfirst=True
    )
    postgresql.ENUM(*EXECUTION_STATUSES, name="shopify_recovery_execution_status").create(
        bind, checkfirst=True
    )

    op.create_table(
        "shopify_recovery_scans",
        sa.Column("integration_id", GUID, nullable=False),
        sa.Column(
            "status",
            postgresql.ENUM(*SCAN_STATUSES, name="shopify_recovery_scan_status", create_type=False),
            server_default="queued",
            nullable=False,
        ),
        sa.Column(
            "source",
            postgresql.ENUM(*SCAN_SOURCES, name="shopify_recovery_scan_source", create_type=False),
            server_default="shopify_api",
            nullable=False,
        ),
        sa.Column("date_from", DT, nullable=True),
        sa.Column("date_to", DT, nullable=True),
        sa.Column("started_at", DT, nullable=True),
        sa.Column("completed_at", DT, nullable=True),
        sa.Column("scopes_verified", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("coverage_verified", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("coverage_note", sa.String(length=1000), nullable=True),
        sa.Column("granted_scopes", JSON, nullable=True),
        sa.Column("scan_incomplete", sa.Boolean(), server_default="false", nullable=False),
        sa.Column(
            "shopify_total_orders_scanned", sa.Integer(), server_default="0", nullable=False
        ),
        sa.Column("oms_total_shopify_orders", sa.Integer(), server_default="0", nullable=False),
        sa.Column("missing_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("confirmed_safe_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("needs_review_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("excluded_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("missing_by_month", JSON, nullable=True),
        sa.Column("duplicate_order_number_candidates", JSON, nullable=True),
        sa.Column("result_report", JSON, nullable=True),
        sa.Column("error_message", sa.String(length=1000), nullable=True),
        sa.Column("csv_upload_filename", sa.String(length=255), nullable=True),
        sa.Column("created_by_user_id", GUID, nullable=True),
        sa.ForeignKeyConstraint(["integration_id"], ["integrations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        *_base_columns(),
    )
    op.create_index(
        "ix_shopify_recovery_scans_integration_id", "shopify_recovery_scans", ["integration_id"]
    )
    op.create_index("ix_shopify_recovery_scans_status", "shopify_recovery_scans", ["status"])

    op.create_table(
        "shopify_recovery_executions",
        sa.Column("scan_id", GUID, nullable=False),
        sa.Column("integration_id", GUID, nullable=False),
        sa.Column(
            "status",
            postgresql.ENUM(
                *EXECUTION_STATUSES, name="shopify_recovery_execution_status", create_type=False
            ),
            server_default="queued",
            nullable=False,
        ),
        sa.Column("requested_external_ids", JSON, nullable=False),
        sa.Column("started_at", DT, nullable=True),
        sa.Column("completed_at", DT, nullable=True),
        sa.Column("created_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("updated_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("skipped_already_present_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("recovered_ids", JSON, nullable=True),
        sa.Column("still_missing_ids", JSON, nullable=True),
        sa.Column("already_present_ids", JSON, nullable=True),
        sa.Column("failures", JSON, nullable=True),
        sa.Column("confirmed_by_user_id", GUID, nullable=True),
        sa.Column("confirmation_phrase_matched", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("error_message", sa.String(length=1000), nullable=True),
        sa.ForeignKeyConstraint(["scan_id"], ["shopify_recovery_scans.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["integration_id"], ["integrations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["confirmed_by_user_id"], ["users.id"], ondelete="SET NULL"),
        *_base_columns(),
    )
    op.create_index(
        "ix_shopify_recovery_executions_scan_id", "shopify_recovery_executions", ["scan_id"]
    )
    op.create_index(
        "ix_shopify_recovery_executions_integration_id",
        "shopify_recovery_executions",
        ["integration_id"],
    )
    op.create_index("ix_shopify_recovery_executions_status", "shopify_recovery_executions", ["status"])

    # --- Idempotent permission seed (same "WHERE NOT EXISTS" style as
    # c3d9f1a7e5b2_seed_ims_permissions_and_roles.py) ------------------
    for code, description in NEW_PERMISSIONS.items():
        module, action = code.split(".", 1)
        bind.execute(
            sa.text(
                "INSERT INTO permissions (id, code, module, action, description) "
                "SELECT gen_random_uuid(), :code, :module, :action, :description "
                "WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE code = :code)"
            ),
            {"code": code, "module": module, "action": action, "description": description},
        )

    # Grant shopify_recovery.read to every role already holding
    # sync_jobs.read, and shopify_recovery.execute to every role already
    # holding sync_jobs.manage -- derived from the live role_permissions
    # table, not a hardcoded role-name list (see module docstring).
    bind.execute(
        sa.text(
            "INSERT INTO role_permissions (id, role_id, permission_id) "
            "SELECT gen_random_uuid(), rp.role_id, new_p.id "
            "FROM role_permissions rp "
            "JOIN permissions old_p ON old_p.id = rp.permission_id AND old_p.code = :old_code "
            "JOIN permissions new_p ON new_p.code = :new_code "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM role_permissions existing "
            "  WHERE existing.role_id = rp.role_id AND existing.permission_id = new_p.id"
            ")"
        ),
        {"old_code": "sync_jobs.read", "new_code": "shopify_recovery.read"},
    )
    bind.execute(
        sa.text(
            "INSERT INTO role_permissions (id, role_id, permission_id) "
            "SELECT gen_random_uuid(), rp.role_id, new_p.id "
            "FROM role_permissions rp "
            "JOIN permissions old_p ON old_p.id = rp.permission_id AND old_p.code = :old_code "
            "JOIN permissions new_p ON new_p.code = :new_code "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM role_permissions existing "
            "  WHERE existing.role_id = rp.role_id AND existing.permission_id = new_p.id"
            ")"
        ),
        {"old_code": "sync_jobs.manage", "new_code": "shopify_recovery.execute"},
    )


def downgrade() -> None:
    op.drop_index("ix_shopify_recovery_executions_status", table_name="shopify_recovery_executions")
    op.drop_index(
        "ix_shopify_recovery_executions_integration_id", table_name="shopify_recovery_executions"
    )
    op.drop_index("ix_shopify_recovery_executions_scan_id", table_name="shopify_recovery_executions")
    op.drop_table("shopify_recovery_executions")

    op.drop_index("ix_shopify_recovery_scans_status", table_name="shopify_recovery_scans")
    op.drop_index("ix_shopify_recovery_scans_integration_id", table_name="shopify_recovery_scans")
    op.drop_table("shopify_recovery_scans")

    bind = op.get_bind()
    postgresql.ENUM(name="shopify_recovery_execution_status").drop(bind, checkfirst=True)
    postgresql.ENUM(name="shopify_recovery_scan_source").drop(bind, checkfirst=True)
    postgresql.ENUM(name="shopify_recovery_scan_status").drop(bind, checkfirst=True)

    # Permission rows / role grants are deliberately NOT removed -- see
    # module docstring.
