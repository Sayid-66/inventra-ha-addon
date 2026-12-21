from contextlib import closing
import sqlite3

from inventra_backend.db.base import get_engine
from tests.db.test_wp45_migration import migrate
from .household import House, batches, uid
from .test_lifecycle import weeks

OLD = "0012_batch_stored_at"


def legacy_rows(path):
    # Compare every surviving 0012 column, including all event identities and links.
    excluded = {"freeze_state", "date_kind", "freeze_date", "thawed_at",
                "kind", "shelf_life_rule_id", "batch_id"}
    with closing(sqlite3.connect(path, timeout=5)) as db:
        result = {}
        for table in ("products", "locations", "batches", "purchase_events",
                      "consumption_events", "relocation_events", "correction_events", "barcodes"):
            names = [r[1] for r in db.execute(f"pragma table_info({table})") if r[1] not in excluded]
            assert names
            result[table] = db.execute(
                f"select {','.join(names)} from {table} order by 1,2").fetchall()
        return result


def test_mixed_upgrade_and_round_trip(tmp_path, request):
    path = tmp_path / "api.db"
    migrate(path, "upgrade", OLD)
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.executescript("""
            PRAGMA foreign_keys=OFF;
            INSERT INTO products(id,name,version,deleted_at) VALUES
              ('live','Bread',1,NULL),('gone','Cake',2,'2025-01-01');
            INSERT INTO locations(id,name,normalized_name,version,deleted_at) VALUES
              ('cold','Freezer','freezer',1,NULL),('old','Keller','keller',2,'2025-02-01');
            INSERT INTO purchase_events(id,product_id,location_id,timestamp,barcode,quantity,user_id,source)
              VALUES ('sale','live','cold',100,'123',2,'u1','ANDROID'),
                     ('moved','live','old',100,'123',1,'u1','ANDROID');
            INSERT INTO batches(id,product_id,location_id,event_timestamp,stored_at,
                                is_content_tracked,remaining_quantity,purchase_event_id) VALUES
              ('equal','live','cold',100,100,0,2,'sale'),
              ('unknown','live','cold',100,NULL,0,1,'moved'),
              ('known','live','cold',100,200,0,3,NULL),
              ('empty','gone','old',100,100,0,0,NULL),
              ('orphan','live','missing',100,NULL,0,1,NULL);
        """)
    # The standard fixture upgrades this exact api.db to head and authenticates a device.
    h = House(request.getfixturevalue("api_client_with_device"))
    updates = h.audit()
    for t, key in (("Location", "old"), ("Product", "gone")):
        kind, data = updates[t, key]
        assert kind == "UPDATE" and data["deletedAt"] is not None
    original = {
        "equal": ("FROZEN_UNKNOWN", None, 2), "unknown": ("FROZEN_UNKNOWN", None, 1),
        "known": ("FROZEN_BY_ME", 200, 3), "empty": ("FRESH", 100, 0),
        "orphan": ("FRESH", None, 1),
    }

    def check_legacy():
        rows = batches()
        for key, values in original.items():
            b = rows[key]
            assert (b.freeze_state, b.stored_at, b.remaining_quantity) == values
            assert b.date_kind is b.thawed_at is None

    check_legacy()
    weeks(h)
    wp45 = batches()
    assert any(b.thawed_at for b in wp45.values())
    assert any(b.date_kind for b in wp45.values())
    with closing(sqlite3.connect(path, timeout=5)) as db:
        assert db.execute("select id from batch_adjustment_events").fetchall() == [(uid("adjust"),)]
    get_engine().dispose()
    before = legacy_rows(path)
    migrate(path, "downgrade", OLD)
    with closing(sqlite3.connect(path, timeout=5)) as db:
        assert db.execute("select version_num from alembic_version").fetchone() == (OLD,)
        dates = dict(db.execute("select id,stored_at from batches"))
        assert dates["equal"] == 100 and dates["unknown"] is None
        assert dates["known"] == 200
        assert "freeze_state" not in {r[1] for r in db.execute("pragma table_info(batches)")}
        # Normalize the documented restoration for a comparison of all other fields.
        columns = [r[1] for r in db.execute("pragma table_info(batches)")]
    down = legacy_rows(path)
    i = columns.index("stored_at")
    down["batches"] = [row[:i] + (None,) + row[i+1:] if row[0] == "equal" else row
                       for row in down["batches"]]
    assert down == before
    migrate(path, "upgrade", "head")
    assert legacy_rows(path) == before
    check_legacy()
    # 0012 cannot represent WP45-only fields. Check the precise losses separately.
    for key, b in batches().items():
        prior = wp45[key]
        assert b.date_kind is b.thawed_at is None
        expected = "FROZEN_UNKNOWN" if prior.freeze_state == "BOUGHT_FROZEN" else prior.freeze_state
        assert b.freeze_state == expected
    with closing(sqlite3.connect(path, timeout=5)) as db:
        assert db.execute("select count(*) from batch_adjustment_events").fetchone() == (0,)
        assert db.execute("select count(*) from purchase_events where freeze_state is not null "
                          "or freeze_date is not null or date_kind is not null").fetchone() == (0,)
        for table in ("consumption_events", "relocation_events", "correction_events"):
            assert db.execute(f"select count(batch_id) from {table}").fetchone() == (0,)
    h.audit()
    assert h.continuous["Location", uid("f")][1]["kind"] == "FREEZER"
