import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from inventra_backend.services import inventory_service as svc

ROOT = Path(__file__).resolve().parents[2]


def migrate(path, command, revision):
    subprocess.run([sys.executable, "-m", "alembic", command, revision], cwd=ROOT,
                   env={**os.environ, "INVENTRA_DB_PATH": str(path)}, check=True, timeout=30)


def test_single_head():
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    assert ScriptDirectory.from_config(cfg).get_heads() == ["0014_wp45_event_fields"]


def test_outdated_0013_rejected_before_upgrade(tmp_path, capfd):
    path = tmp_path / "outdated.db"
    migrate(path, "upgrade", "0012_batch_stored_at")
    migrate(path, "upgrade", "0013_wp45_batch_state")
    engine = create_engine(f"sqlite:///{path}")
    with engine.begin() as db:
        db.execute(text("ALTER TABLE batches DROP COLUMN thawed_at"))
    with pytest.raises(subprocess.CalledProcessError):
        migrate(path, "upgrade", "0014_wp45_event_fields")
    assert ("RuntimeError: Migration 0013 was applied in an outdated form "
            "(missing: batches.thawed_at); restore a backup and re-run.") in capfd.readouterr().err
    assert "freeze_state" not in {c["name"] for c in inspect(engine).get_columns("purchase_events")}
    engine.dispose()


def test_populated_upgrade_nullable_history_and_downgrade(tmp_path):
    path = tmp_path / "events.db"
    migrate(path, "upgrade", "0013_wp45_batch_state")
    engine = create_engine(f"sqlite:///{path}")
    event_tables = ("purchase_events", "consumption_events", "correction_events", "relocation_events")
    with engine.begin() as db:
        db.execute(text("INSERT INTO products (id,name,version) VALUES ('p','Food',1)"))
        db.execute(text("INSERT INTO locations (id,name,normalized_name,kind,version) VALUES ('l','Freezer','freezer','FREEZER',1),('d','Pantry','pantry','PANTRY',1)"))
        db.execute(text("INSERT INTO purchase_events (id,product_id,timestamp,barcode,location_id,quantity,user_id,source) VALUES ('purchase','p',100,'123','l',5,'u','ANDROID')"))
        db.execute(text("INSERT INTO consumption_events (id,product_id,timestamp,location_id,stock_kind,quantity,user_id,source) VALUES ('consume','p',101,'l','STK',1,'u','ANDROID')"))
        db.execute(text("INSERT INTO correction_events (id,product_id,timestamp,location_id,stock_kind,old_quantity,new_quantity,user_id,source) VALUES ('correct','p',102,'l','STK',4,3,'u','ANDROID')"))
        db.execute(text("INSERT INTO relocation_events (id,product_id,timestamp,from_location_id,to_location_id,stock_kind,quantity,user_id,source) VALUES ('relocate','p',103,'l','d','STK',1,'u','ANDROID')"))
        db.execute(text("INSERT INTO batches (id,product_id,purchase_event_id,location_id,event_timestamp,is_content_tracked,remaining_quantity) VALUES ('b','p','purchase','l',100,0,5)"))
        before = {table: dict(db.execute(text(f"SELECT * FROM {table}")).mappings().one()) for table in event_tables}
        logs = db.execute(text("SELECT * FROM change_log")).all()
        revision = db.execute(text("SELECT current_revision FROM revision_counter WHERE id=0")).scalar_one()
        triggers = db.execute(text("SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name")).all()
    def foreign_keys(table):
        # SQLite table recreation may reorder constraints; compare their complete definitions.
        return sorted(inspect(engine).get_foreign_keys(table), key=lambda fk: json.dumps(fk, sort_keys=True))

    fks = {table: foreign_keys(table) for table in (*event_tables, "batches", "products")}
    serializers = {"purchase_events": svc._purchase_event_to_dict, "consumption_events": svc._consumption_event_to_dict,
                   "correction_events": svc._correction_event_to_dict, "relocation_events": svc._relocation_event_to_dict}
    # Literal pre-S2 serializers' key order and payloads (byte identity, not merely equality).
    mappings = {
        "purchase_events": "eventId:id productId:product_id timestamp:timestamp barcode:barcode locationId:location_id quantity:quantity storeId:store_id pricePerUnitCents:price_per_unit_cents mhd:mhd contentUnitLabel:content_unit_label contentTotal:content_total contentBreakdown:content_breakdown userId:user_id sourceDeviceId:source_device_id source:source",
        "consumption_events": "eventId:id productId:product_id timestamp:timestamp locationId:location_id stockKind:stock_kind contentUnitLabel:content_unit_label quantity:quantity userId:user_id sourceDeviceId:source_device_id source:source",
        "correction_events": "eventId:id productId:product_id timestamp:timestamp locationId:location_id stockKind:stock_kind contentUnitLabel:content_unit_label oldQuantity:old_quantity newQuantity:new_quantity mhdForIncrease:mhd_for_increase userId:user_id sourceDeviceId:source_device_id source:source",
        "relocation_events": "eventId:id productId:product_id timestamp:timestamp fromLocationId:from_location_id toLocationId:to_location_id stockKind:stock_kind contentUnitLabel:content_unit_label quantity:quantity userId:user_id sourceDeviceId:source_device_id source:source",
    }
    legacy = {table: json.dumps({key: before[table][column] for key,column in
                                (pair.split(":") for pair in mappings[table].split())}).encode("utf-8")
              for table in event_tables}
    expected_history = []
    for table, event_type in zip(event_tables, ("PURCHASE", "CONSUMPTION", "CORRECTION", "RELOCATION")):
        payload = json.loads(legacy[table])
        expected_history.append({
            "eventId": payload["eventId"], "type": event_type, "productId": payload["productId"],
            "timestamp": payload["timestamp"], "userId": payload["userId"],
            "sourceDeviceId": payload["sourceDeviceId"], "source": payload["source"], "payload": payload,
        })
    migrate(path, "upgrade", "head")
    from inventra_backend.db.models import PurchaseEvent, ConsumptionEvent, CorrectionEvent, RelocationEvent
    with Session(engine) as db:
        from inventra_backend.services.events_query_service import list_events
        assert json.dumps(list_events(db)).encode("utf-8") == json.dumps(expected_history).encode("utf-8")
        for table, model in zip(event_tables, (PurchaseEvent, ConsumptionEvent, CorrectionEvent, RelocationEvent)):
            event = db.get(model, before[table]["id"])
            assert json.dumps(serializers[table](event)).encode("utf-8") == legacy[table]
    with engine.begin() as db:
        assert db.execute(text("SELECT * FROM change_log")).all() == logs
        assert db.execute(text("SELECT current_revision FROM revision_counter WHERE id=0")).scalar_one() == revision
        for table in event_tables:
            row = dict(db.execute(text(f"SELECT * FROM {table}")).mappings().one())
            assert {key:row[key] for key in before[table]} == before[table]
            new = {key: value for key,value in row.items() if key not in before[table]}
            assert set(new) == ({"freeze_state", "freeze_date", "date_kind"} if table == "purchase_events" else {"batch_id"})
            assert all(value is None for value in new.values())
            columns = {c["name"]:c for c in inspect(engine).get_columns(table)}
            assert all(columns[key]["nullable"] for key in new)
        assert db.execute(text("PRAGMA foreign_key_check")).all() == []
        db.execute(text("INSERT INTO batch_adjustment_events (id,batch_id,product_id,timestamp,user_id,source) VALUES ('a','b','p',104,'u','ANDROID')"))
    with engine.connect() as db:
        assert db.execute(text("SELECT count(*) FROM batch_adjustment_events")).scalar_one() == 1
    migrate(path, "downgrade", "0013_wp45_batch_state")
    with engine.connect() as db:
        assert db.execute(text("SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name")).all() == triggers
        assert db.execute(text("PRAGMA foreign_key_check")).all() == []
        assert db.execute(text("SELECT remaining_quantity FROM batches WHERE id='b'")).scalar_one() == 5
        for table in event_tables:
            assert dict(db.execute(text(f"SELECT * FROM {table}")).mappings().one()) == before[table]
        assert "batch_adjustment_events" not in inspect(engine).get_table_names()
        assert {table:foreign_keys(table) for table in fks} == fks
    migrate(path, "upgrade", "head")
    engine.dispose()
