import json

import pytest
from sqlalchemy import select

from inventra_backend.db.models import Batch, ChangeLog, Location, Product
from inventra_backend.revision.change_log import ChangeSet
from inventra_backend.services.inventory_service import commit_purchase, correct_stock, relocate
from inventra_backend.services.location_kind import is_freezer_location_name, suggest_location_kind


@pytest.mark.parametrize("name, expected", [
    ("Gefrierfach", True), ("Tiefkühltruhe", True), ("TK", True),
    ("Gefrierfach im Kühlschrank", True), ("Froster", True),
    ("Kühlschrank", False), ("Vorrat", False), ("Keller", False), ("Tkanyok", False),
    ("Tiefkuhl", True), ("Vorrat-TK 2", True), ("TKé", False),
])
def test_is_freezer_location_name(name, expected):
    assert is_freezer_location_name(name) is expected


@pytest.fixture
def stock(db_session):
    db = db_session
    db.add(Product(id="p", name="Milk"))
    for key, name in [("v", "Vorrat"), ("f", "Gefrierfach"), ("k", "Kühlschrank"), ("t", "Tiefkühltruhe")]:
        db.add(Location(id=key, name=name, normalized_name=name.lower(), kind=suggest_location_kind(name)))
    db.commit()
    return db


def purchase(db, location="v", quantity=3):
    commit_purchase(db, ChangeSet(db), "purchase-op", "purchase", "p", None, "123", location,
                    quantity, None, None, None, None, None, None, None, 1000, "u", None, "ANDROID")
    db.flush()


def move(db, source, destination, timestamp, quantity=3):
    relocate(db, ChangeSet(db), f"op-{timestamp}", f"event-{timestamp}", "p", source,
             destination, "STK", quantity, timestamp, "u", None, "ANDROID")
    db.flush()
    log = db.scalars(select(ChangeLog).where(ChangeLog.entity_type == "Batch").order_by(ChangeLog.id.desc())).first()
    return db.get(Batch, json.loads(log.snapshot)["id"])


def assert_logged(db, batch, kind):
    row = db.scalars(select(ChangeLog).where(ChangeLog.entity_id == batch.id).order_by(ChangeLog.id.desc())).first()
    assert row.change_kind == kind
    assert json.loads(row.snapshot)["storedAt"] == batch.stored_at


def test_purchase_stored_at_and_change_log(stock):
    purchase(stock)
    batch = stock.scalar(select(Batch))
    assert batch.stored_at is None
    assert batch.event_timestamp == 1000
    assert_logged(stock, batch, "CREATE")
    from inventra_backend.services.snapshot_service import fetch_snapshot_page
    from inventra_backend.services.sync_service import fetch_sync_page
    snapshot = fetch_snapshot_page(stock, None, None, None)
    delta = fetch_sync_page(stock, 0)
    for entities in (snapshot["entities"], delta["changes"]):
        assert next(e["snapshot"]["storedAt"] for e in entities if e["entityType"] == "Batch") is None


def test_correction_increase_stored_at(stock):
    correct_stock(stock, ChangeSet(stock), "op", "correction", "p", "v", "STK", None,
                  3, None, 2000, "u", None, "ANDROID")
    stock.flush()
    batch = stock.scalar(select(Batch))
    assert batch.stored_at is None
    assert batch.event_timestamp == 2000
    assert_logged(stock, batch, "CREATE")


def test_relocation_into_freezer_and_refreezing(stock):
    purchase(stock)
    batch = move(stock, "v", "f", 2000)
    assert batch.stored_at == 2000
    assert batch.event_timestamp == 1000
    assert_logged(stock, batch, "CREATE")
    assert move(stock, "f", "k", 3000).stored_at is None
    batch = move(stock, "k", "f", 4000)
    assert batch.stored_at == 4000
    assert batch.event_timestamp == 1000


@pytest.mark.parametrize("initial", [1000, None])
def test_freezer_to_freezer_preserves_freezing_date(stock, initial):
    purchase(stock, "f")
    source = stock.scalar(select(Batch))
    source.stored_at = initial
    source.freeze_state = "FROZEN_BY_ME" if initial is not None else "FROZEN_UNKNOWN"
    batch = move(stock, "f", "t", 2000)
    assert batch.freeze_state == ("FROZEN_BY_ME" if initial is not None else "FROZEN_UNKNOWN")
    assert batch.stored_at == initial
    assert batch.event_timestamp == 1000
    assert_logged(stock, batch, "CREATE")


@pytest.mark.parametrize("source", ["v", "k"])
@pytest.mark.parametrize("existing_date", [1500, 5000, None])
def test_relocation_different_freezing_dates_stay_separate(stock, source, existing_date):
    purchase(stock, source)
    destination = move(stock, source, "f", 2000, quantity=1)
    destination.stored_at = existing_date
    batch = move(stock, source, "f", 3000, quantity=2)
    assert batch.id != destination.id
    assert batch.remaining_quantity == 2 and destination.remaining_quantity == 1
    assert batch.stored_at == 3000 and destination.stored_at == existing_date
    assert_logged(stock, batch, "CREATE")


@pytest.mark.parametrize("source_date, existing_date, expected", [
    (None, 1500, None), (1500, None, None), (None, None, None),
    (1000, 1500, 1000), (5000, 1500, 1500),
])
def test_freezer_merge_requires_equal_dates(stock, source_date, existing_date, expected):
    purchase(stock, "f")
    destination = move(stock, "f", "t", 2000, quantity=1)
    destination.stored_at = existing_date
    stock.scalar(select(Batch).where(Batch.location_id == "f")).stored_at = source_date
    batch = move(stock, "f", "t", 3000, quantity=2)
    if source_date == existing_date:
        assert batch.id == destination.id
        assert batch.remaining_quantity == 3
        assert_logged(stock, batch, "UPDATE")
    else:
        assert batch.id != destination.id
        assert batch.remaining_quantity == 2 and destination.remaining_quantity == 1
        assert destination.stored_at == existing_date
        assert_logged(stock, batch, "CREATE")
    assert batch.stored_at == source_date


@pytest.mark.parametrize("source, destination", [("f", "k"), ("k", "f")])
def test_cross_freezer_boundary_replaces_unknown_date(stock, source, destination):
    purchase(stock, source)
    stock.scalar(select(Batch)).stored_at = None
    assert move(stock, source, destination, 2000).stored_at == (2000 if destination == "f" else None)


def test_thaw_at_different_times_stays_separate(stock):
    purchase(stock, "f")
    destination = move(stock, "f", "k", 2000, quantity=1)
    destination.stored_at = None
    stock.scalar(select(Batch).where(Batch.location_id == "f")).stored_at = None
    batch = move(stock, "f", "k", 3000, quantity=2)
    assert batch.id != destination.id
    assert batch.stored_at is None and batch.thawed_at == 3000
    assert destination.thawed_at == 2000
    assert_logged(stock, batch, "CREATE")


@pytest.mark.parametrize("location,state,stored", [("f", "FROZEN_UNKNOWN", None), ("k", "FRESH", None)])
def test_purchase_freeze_state(stock, location, state, stored):
    purchase(stock, location)
    batch = stock.scalar(select(Batch))
    assert batch.freeze_state == state
    assert batch.stored_at == stored
    assert batch.thawed_at is None


def test_correction_into_freezer_without_batch(stock):
    correct_stock(stock, ChangeSet(stock), "op", "correction", "p", "f", "STK", None,
                  3, None, 2000, "u", None, "ANDROID")
    stock.flush()
    batch = stock.scalar(select(Batch))
    assert batch.freeze_state == "FROZEN_UNKNOWN"
    assert batch.stored_at is None


def test_relocation_freeze_and_thaw_markers(stock):
    purchase(stock)
    frozen = move(stock, "v", "f", 2000)
    assert frozen.freeze_state == "FROZEN_BY_ME"
    assert frozen.stored_at == 2000
    thawed = move(stock, "f", "k", 3000)
    assert thawed.thawed_at == 3000
