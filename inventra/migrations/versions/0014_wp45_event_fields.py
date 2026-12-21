"""Persist optional WP45 event fields without changing historical events."""
from alembic import op
import sqlalchemy as sa

revision = "0014_wp45_event_fields"
down_revision = "0013_wp45_batch_state"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    required = {
        "locations": ("kind",),
        "batches": ("freeze_state", "thawed_at", "date_kind"),
        "products": ("shelf_life_rule_id",),
    }
    missing = []
    for table, columns in required.items():
        present = {column["name"] for column in inspector.get_columns(table)} if inspector.has_table(table) else set()
        missing.extend(f"{table}.{name}" for name in columns if name not in present)
    if missing:
        raise RuntimeError(
            f"Migration 0013 was applied in an outdated form (missing: {', '.join(missing)}); restore a backup and re-run."
        )

    for name, type_ in (("freeze_state", sa.String(32)), ("freeze_date", sa.Integer()), ("date_kind", sa.String(16))):
        op.add_column("purchase_events", sa.Column(name, type_, nullable=True))
    for table in ("consumption_events", "correction_events", "relocation_events"):
        op.add_column(table, sa.Column("batch_id", sa.String(36), nullable=True))
    op.create_table(
        "batch_adjustment_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("batch_id", sa.String(36), nullable=False),
        sa.Column("product_id", sa.String(36), sa.ForeignKey("products.id"), nullable=False),
        sa.Column("timestamp", sa.Integer(), nullable=False),
        sa.Column("mhd", sa.String(10), nullable=True),
        sa.Column("date_kind", sa.String(16), nullable=True),
        sa.Column("freeze_state", sa.String(32), nullable=True),
        sa.Column("freeze_date", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("source_device_id", sa.String(36), nullable=True),
        sa.Column("source", sa.String(16), nullable=False),
    )


def downgrade():
    op.drop_table("batch_adjustment_events")
    for table, columns in (
        ("purchase_events", ("date_kind", "freeze_date", "freeze_state")),
        ("consumption_events", ("batch_id",)),
        ("correction_events", ("batch_id",)),
        ("relocation_events", ("batch_id",)),
    ):
        with op.batch_alter_table(table) as batch_op:
            for column in columns:
                batch_op.drop_column(column)
