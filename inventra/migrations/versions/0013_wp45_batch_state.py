"""Backfill WP45 fields and refresh all snapshot entities."""
import json
import logging
from collections import Counter
from datetime import datetime
from alembic import op
import sqlalchemy as sa
from types import SimpleNamespace
from inventra_backend.services.location_kind import suggest_location_kind
revision = "0013_wp45_batch_state"
down_revision = "0012_batch_stored_at"
branch_labels = None
depends_on = None


# Frozen snapshot shapes: 0013 has not been released/applied to live data.
def location_dict(row):
    return {"id": row.id, "name": row.name, "kind": row.kind,
            "version": row.version, "deletedAt": row.deleted_at.isoformat() if row.deleted_at else None}


def product_dict(row):
    unit = row.unit
    return {"id": row.id, "name": row.name, "shelfLifeRuleId": row.shelf_life_rule_id,
            "imageUrl": row.image_url, "minStock": row.min_stock,
            "contentUnitLabel": row.content_unit_label, "brand": row.brand,
            "quantity": row.quantity,
            "unit": {"id": unit.id, "name": unit.name, "abbreviation": unit.abbreviation} if unit else None,
            "category": row.category, "variant": row.variant,
            "fieldProvenance": json.loads(row.field_provenance) if row.field_provenance else {},
            "version": row.version, "deletedAt": row.deleted_at.isoformat() if row.deleted_at else None}


def _batch_to_dict(row):
    return {"id": row.id, "productId": row.product_id,
            "purchaseEventId": row.purchase_event_id, "correctionEventId": row.correction_event_id,
            "locationId": row.location_id, "mhd": row.mhd, "eventTimestamp": row.event_timestamp,
            "storedAt": row.stored_at, "freezeState": row.freeze_state,
            "thawedAt": row.thawed_at, "dateKind": row.date_kind,
            "isContentTracked": row.is_content_tracked, "contentUnitLabel": row.content_unit_label,
            "remainingQuantity": row.remaining_quantity}


def upgrade():
    for table, columns in (
        ("locations", [sa.Column("kind", sa.String(16), nullable=False, server_default="PANTRY")]),
        ("batches", [sa.Column("freeze_state", sa.String(32), nullable=False, server_default="FRESH"), sa.Column("thawed_at", sa.Integer()), sa.Column("date_kind", sa.String(16))]),
        ("products", [sa.Column("shelf_life_rule_id", sa.String(64))]),
    ):
        with op.batch_alter_table(table) as batch_op:
            for column in columns:
                batch_op.add_column(column)
    with op.batch_alter_table("locations") as batch_op:
        batch_op.create_check_constraint("ck_location_kind", "kind IN ('FREEZER','FRIDGE','PANTRY')")
    with op.batch_alter_table("batches") as batch_op:
        batch_op.create_check_constraint("ck_batch_freeze_state", "freeze_state IN ('FRESH','FROZEN_BY_ME','BOUGHT_FROZEN','FROZEN_UNKNOWN')")
        batch_op.create_check_constraint("ck_batch_date_kind", "date_kind IS NULL OR date_kind IN ('BEST_BEFORE','USE_BY')")
    db = op.get_bind()
    for row in db.execute(sa.text("SELECT id,name FROM locations")).mappings().all():
        db.execute(sa.text("UPDATE locations SET kind=:kind WHERE id=:id"), {"id": row["id"], "kind": suggest_location_kind(row["name"])})
    db.execute(sa.text("""UPDATE batches SET freeze_state=CASE
        WHEN COALESCE((SELECT kind FROM locations WHERE id=batches.location_id),'PANTRY') != 'FREEZER' THEN 'FRESH'
        WHEN stored_at IS NULL OR stored_at=event_timestamp THEN 'FROZEN_UNKNOWN'
        ELSE 'FROZEN_BY_ME' END, thawed_at=NULL"""))
    db.execute(sa.text("UPDATE batches SET stored_at=NULL WHERE freeze_state='FROZEN_UNKNOWN'"))
    # Reflection keeps this migration independent of future ORM columns. Typed
    # columns also preserve datetime/boolean conversion used by the serializers.
    metadata = sa.MetaData()
    tables = {name: sa.Table(name, metadata, autoload_with=db)
              for name in ("locations", "batches", "products", "units")}
    def read_rows(name):
        return [SimpleNamespace(**dict(row))
                for row in db.execute(sa.select(tables[name])).mappings()]
    locations = read_rows("locations")
    batches = read_rows("batches")
    products = read_rows("products")
    units = {row.id: row for row in read_rows("units")}
    for product in products:
        product.unit = units.get(product.unit_id)
    logging.getLogger("alembic.runtime.migration").info(
        "WP45 kinds=%s freeze_states=%s",
        dict(Counter(r.kind for r in locations)),
        dict(Counter(r.freeze_state for r in batches)))
    if not (locations or batches or products):
        return
    revision = db.execute(sa.text("SELECT MAX((SELECT current_revision FROM revision_counter WHERE id=0), COALESCE(MAX(revision),0))+1 FROM change_log")).scalar_one()
    db.execute(sa.text("UPDATE revision_counter SET current_revision=:revision WHERE id=0"), {"revision": revision})
    # Keep deleted locations in snapshots while any stock/history references them.
    referenced_locations = set(db.execute(sa.text("""SELECT location_id FROM batches
        UNION SELECT location_id FROM purchase_events
        UNION SELECT location_id FROM consumption_events
        UNION SELECT location_id FROM correction_events
        UNION SELECT from_location_id FROM relocation_events
        UNION SELECT to_location_id FROM relocation_events""")).scalars())
    for entity_type, rows, serialize in (("Location", locations, location_dict), ("Batch", batches, _batch_to_dict), ("Product", products, product_dict)):
        for row in rows:
            db.execute(sa.text("INSERT INTO change_log (revision,entity_type,entity_id,change_kind,snapshot,created_at) VALUES (:revision,:type,:id,:kind,:snapshot,:now)"), {"revision": revision, "type": entity_type, "id": row.id, "kind": "DELETE" if entity_type == "Location" and row.deleted_at is not None and row.id not in referenced_locations else "UPDATE", "snapshot": json.dumps(serialize(row)), "now": datetime.utcnow()})



def downgrade():
    # Reverse only the same-location purchase backfill; downgrade is lossy for
    # all other rows because unknown dates no longer retain their legacy value.
    op.get_bind().execute(sa.text("""UPDATE batches SET stored_at=event_timestamp
        WHERE freeze_state='FROZEN_UNKNOWN' AND stored_at IS NULL
        AND EXISTS (SELECT 1 FROM purchase_events p
                    WHERE p.id=batches.purchase_event_id
                    AND p.location_id=batches.location_id)"""))
    # Native DROP preserves the legacy inline unit FK and its deletion trigger.
    op.drop_column("products", "shelf_life_rule_id")
    with op.batch_alter_table("locations") as batch_op:
        batch_op.drop_constraint("ck_location_kind", type_="check")
    with op.batch_alter_table("batches") as batch_op:
        batch_op.drop_constraint("ck_batch_freeze_state", type_="check")
        batch_op.drop_constraint("ck_batch_date_kind", type_="check")
    for table, columns in (("batches", ["date_kind", "thawed_at", "freeze_state"]), ("locations", ["kind"])):
        with op.batch_alter_table(table) as batch_op:
            for column in columns:
                batch_op.drop_column(column)
