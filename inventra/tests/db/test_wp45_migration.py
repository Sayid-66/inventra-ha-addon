import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session
from inventra_backend.services.location_kind import suggest_location_kind
from inventra_backend.services.snapshot_service import fetch_snapshot_page


def migrate(path, direction, revision):
    subprocess.run([sys.executable, "-m", "alembic", direction, revision],
                   cwd=Path(__file__).resolve().parents[2],
                   env={**os.environ, "INVENTRA_DB_PATH": str(path)}, check=True, timeout=30)


@pytest.mark.parametrize("name,kind", [("Reisfach", "PANTRY"), ("Kühl-Eisfach", "FREEZER"), ("Kuhlschrank", "FRIDGE"), ("Ku\u0308hlschrank", "FRIDGE"), ("Eisfach", "FREEZER"), ("Kühlschrank Eisfach", "FREEZER"),
    ("Vorratstruhe", "FREEZER"), ("Speisekammer", "PANTRY"), ("Kühlschrank", "FRIDGE"),
    ("Tiefkuehl", "FREEZER"), ("FREEZER", "FREEZER"), ("Kuehlschrank", "FRIDGE")])
def test_suggest_kind(name, kind):
    assert suggest_location_kind(name) == kind


@pytest.mark.parametrize("counter", [0, 40])
def test_populated_upgrade_snapshot_and_downgrade(tmp_path, counter):
    path = tmp_path / "wp45.db"
    migrate(path, "upgrade", "0012_batch_stored_at")
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as db:
        db.execute(text("UPDATE revision_counter SET current_revision=:v WHERE id=0"), {"v": counter})
        db.execute(text("INSERT INTO products (id,name,version,deleted_at) VALUES ('p','Milk',2,'2026-01-01'), ('live','Bread',1,NULL)"))
        for id_, name in [("f", "Kühlschrank Eisfach"), ("v", "Speisekammer"), ("k", "Kühlschrank"), ("t", "Vorratstruhe"), ("unused", "Unused")]:
            db.execute(text("INSERT INTO locations (id,name,normalized_name,version) VALUES (:id,:name,:name,1)"), {"id": id_, "name": name})
        for id_, location, stored in [("null", "f", None), ("equal", "f", 100), ("different", "f", 200), ("fresh", "k", 100), ("empty", "v", None)]:
            db.execute(text("INSERT INTO batches (id,product_id,location_id,event_timestamp,stored_at,is_content_tracked,remaining_quantity) VALUES (:id,'p',:location,100,:stored,0,0)"), {"id": id_, "location": location, "stored": stored})
        db.execute(text("INSERT INTO change_log (revision,entity_type,entity_id,change_kind,snapshot,created_at) VALUES (20,'Product','p','UPDATE','{}','2026-01-01')"))
    with engine.begin() as db:
        db.execute(text("UPDATE locations SET deleted_at='2026-01-01' WHERE id IN ('v','unused')"))
        db.execute(text("UPDATE products SET unit_id=(SELECT id FROM units LIMIT 1) WHERE id='live'"))
    migrate(path, "upgrade", "head")
    with engine.connect() as db:
        assert db.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0014_wp45_event_fields"
        rows = {r["id"]: r for r in db.execute(text("SELECT * FROM batches")).mappings()}
        assert {k: r["freeze_state"] for k,r in rows.items()} == {"null": "FROZEN_UNKNOWN", "equal": "FROZEN_UNKNOWN", "different": "FROZEN_BY_ME", "fresh": "FRESH", "empty": "FRESH"}
        assert rows["equal"]["stored_at"] is None and rows["different"]["stored_at"] == 200
        assert all(r["thawed_at"] is None and r["date_kind"] is None for r in rows.values())
        revision = max(counter,20)+1
        logs = db.execute(text("SELECT * FROM change_log WHERE revision=:v"), {"v": revision}).mappings().all()
        assert len(logs) == 12
        assert {r["entity_type"] for r in logs} == {"Location", "Batch", "Product"}
        assert all(r["change_kind"] == ("DELETE" if r["entity_type"] == "Location" and r["entity_id"] == "unused" else "UPDATE") for r in logs)
        assert next(json.loads(r["snapshot"]) for r in logs if r["entity_type"] == "Product" and r["entity_id"] == "p")["deletedAt"] is not None
    with Session(engine) as db:
        from inventra_backend.db.models import Location, Batch, Product
        from inventra_backend.services.location_service import _to_dict as location_dict
        from inventra_backend.services.product_service import _to_dict as product_dict
        from inventra_backend.services.inventory_service import _batch_to_dict
        serializers = {"Location": (Location, location_dict), "Batch": (Batch, _batch_to_dict), "Product": (Product, product_dict)}
        for log in logs:
            model, serialize = serializers[log["entity_type"]]
            assert json.dumps(json.loads(log["snapshot"]), sort_keys=True) == json.dumps(serialize(db.get(model, log["entity_id"])), sort_keys=True)
        assert next(json.loads(r["snapshot"]) for r in logs if r["entity_type"] == "Location" and r["entity_id"] == "v")["deletedAt"] is not None
        entities = fetch_snapshot_page(db,None,None,None)["entities"]
        assert next(e for e in entities if e["entityType"] == "Location" and e["entityId"] == "v")["changeKind"] == "UPDATE"
        assert next(e for e in entities if e["entityType"] == "Location" and e["entityId"] == "unused")["changeKind"] == "DELETE"
        assert next(e for e in entities if e["entityType"] == "Product" and e["entityId"] == "p")["changeKind"] == "UPDATE"
        assert all({"freezeState", "thawedAt", "dateKind"} <= e["snapshot"].keys() for e in entities if e["entityType"] == "Batch")
        assert all("kind" in e["snapshot"] for e in entities if e["entityType"] == "Location")
        assert all("shelfLifeRuleId" in e["snapshot"] for e in entities if e["entityType"] == "Product")
    migrate(path, "upgrade", "head")
    with engine.connect() as db:
        assert db.execute(text("SELECT current_revision FROM revision_counter WHERE id=0")).scalar_one() == revision
    migrate(path, "downgrade", "0012_batch_stored_at")
    assert "freeze_state" not in {r["name"] for r in inspect(engine).get_columns("batches")}
    assert "kind" not in {r["name"] for r in inspect(engine).get_columns("locations")}
    assert "shelf_life_rule_id" not in {r["name"] for r in inspect(engine).get_columns("products")}
    engine.dispose()


def test_missing_location_backfills_fresh(tmp_path):
    path = tmp_path / "orphan.db"
    migrate(path, "upgrade", "0012_batch_stored_at")
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as db:
        db.execute(text("PRAGMA foreign_keys=OFF"))
        db.execute(text("INSERT INTO products (id,name,version) VALUES ('p','Milk',1)"))
        db.execute(text("INSERT INTO batches (id,product_id,location_id,event_timestamp,is_content_tracked,remaining_quantity) "
                        "VALUES ('b','p','missing',100,0,1)"))
    migrate(path, "upgrade", "0013_wp45_batch_state")
    with engine.connect() as db:
        assert db.execute(text("SELECT freeze_state FROM batches WHERE id='b'")).scalar_one() == "FRESH"
    engine.dispose()


def test_empty_upgrade_allocates_no_revision(tmp_path):
    path = tmp_path / "empty.db"
    migrate(path, "upgrade", "0013_wp45_batch_state")
    engine = create_engine(f"sqlite:///{path}")
    with engine.connect() as db:
        assert db.execute(text("SELECT current_revision FROM revision_counter WHERE id=0")).scalar_one() == 0
        assert db.execute(text("SELECT COUNT(*) FROM change_log")).scalar_one() == 0
    engine.dispose()


def test_downgrade_restores_unknown_purchase_date_only_when_determinable(tmp_path):
    path = tmp_path / "restore.db"
    migrate(path, "upgrade", "0012_batch_stored_at")
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as db:
        db.execute(text("INSERT INTO products (id,name,version) VALUES ('p','Fish',1)"))
        db.execute(text("INSERT INTO locations (id,name,normalized_name,version) VALUES ('f','Freezer','freezer',1), ('other','Other freezer','other',1)"))
        db.execute(text("INSERT INTO purchase_events (id,product_id,location_id,timestamp,barcode,quantity,user_id,source) VALUES ('purchase','p','f',90,'123',1,'test','ANDROID')"))
        db.execute(text("INSERT INTO purchase_events (id,product_id,location_id,timestamp,barcode,quantity,user_id,source) VALUES ('relocated','p','other',80,'123',1,'test','ANDROID')"))
        # Previously NULL relocated stock must not acquire an invented freezing date.
        # accepted lossy behaviour: NULL and event_timestamp both map to FROZEN_UNKNOWN/NULL
        for id_, purchase, stored in [("equal", "purchase", 100), ("null_same", "purchase", None), ("null", "relocated", None), ("moved_equal", "relocated", 100), ("missing", None, None), ("known", "purchase", 200)]:
            db.execute(text("INSERT INTO batches (id,product_id,location_id,purchase_event_id,event_timestamp,stored_at,is_content_tracked,remaining_quantity) VALUES (:id,'p','f',:purchase,100,:stored,0,1)"), {"id": id_, "purchase": purchase, "stored": stored})
    migrate(path, "upgrade", "0013_wp45_batch_state")
    migrate(path, "downgrade", "0012_batch_stored_at")
    with engine.connect() as db:
        assert dict(db.execute(text("SELECT id,stored_at FROM batches")).all()) == {"equal": 100, "null_same": 100, "null": None, "moved_equal": None, "missing": None, "known": 200}
    engine.dispose()


@pytest.mark.parametrize("reference", ["purchase", "consumption", "correction", "relocation_from", "relocation_to"])
def test_deleted_location_referenced_by_event_is_updated(tmp_path, reference):
    path = tmp_path / "referenced.db"
    migrate(path, "upgrade", "0012_batch_stored_at")
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as db:
        db.execute(text("INSERT INTO products (id,name,version) VALUES ('p','Fish',1)"))
        db.execute(text("INSERT INTO locations (id,name,normalized_name,version,deleted_at) VALUES ('deleted','Old','old',1,'2026-01-01'), ('live','Live','live',1,NULL)"))
        common = "id,product_id,timestamp,user_id,source"
        values = "'event','p',100,'test','ANDROID'"
        if reference == "purchase":
            sql = f"INSERT INTO purchase_events ({common},location_id,barcode,quantity) VALUES ({values},'deleted','123',1)"
        elif reference == "consumption":
            sql = f"INSERT INTO consumption_events ({common},location_id,stock_kind,quantity) VALUES ({values},'deleted','UNIT',1)"
        elif reference == "correction":
            sql = f"INSERT INTO correction_events ({common},location_id,stock_kind,old_quantity,new_quantity) VALUES ({values},'deleted','UNIT',0,1)"
        else:
            from_id, to_id = ("deleted", "live") if reference == "relocation_from" else ("live", "deleted")
            sql = f"INSERT INTO relocation_events ({common},from_location_id,to_location_id,stock_kind,quantity) VALUES ({values},'{from_id}','{to_id}','UNIT',1)"
        db.execute(text(sql))
    migrate(path, "upgrade", "0013_wp45_batch_state")
    with engine.connect() as db:
        logs = db.execute(text("SELECT entity_id,change_kind,snapshot FROM change_log WHERE entity_type='Location'")).mappings().all()
        assert {row["entity_id"]: row["change_kind"] for row in logs} == {"deleted": "UPDATE", "live": "UPDATE"}
        assert next(json.loads(row["snapshot"]) for row in logs if row["entity_id"] == "deleted")["deletedAt"] is not None
    engine.dispose()
