import json

import pytest
from sqlalchemy import select

from inventra_backend.db.models import Batch, BatchAdjustmentEvent, ChangeLog, Location, Product
from inventra_backend.errors import BusinessRuleViolation
from inventra_backend.revision.change_log import ChangeSet
from inventra_backend.services import inventory_service as svc
from inventra_backend.services.events_query_service import list_events
from inventra_backend.services.snapshot_service import fetch_snapshot_page
from inventra_backend.services.sync_service import fetch_sync_page


@pytest.fixture
def stock(db_session, monkeypatch):
    monkeypatch.setattr(svc.time, "time", lambda: 10)
    db_session.add_all([Product(id="p", name="Food"), Product(id="other", name="Other")])
    for id_, kind in (("f", "FREEZER"), ("f2", "FREEZER"), ("k", "FRIDGE"), ("v", "PANTRY")):
        db_session.add(Location(id=id_, name=id_, normalized_name=id_, kind=kind))
    db_session.commit()
    return db_session


def buy(db, location="f", key="buy", quantity=5, content=False, **kwargs):
    result = svc.commit_purchase(
        db, ChangeSet(db), key, key, "p", None, "123", location, quantity,
        None, None, "2026-12-01", None, "g" if content else None,
        quantity if content else None, None, 1000, "u", None, "ANDROID", **kwargs)
    db.flush()
    return result, db.scalar(select(Batch).where(Batch.purchase_event_id == key))


def move(db, source, dest, ts, quantity=1, batch_id=None, content=False):
    result = svc.relocate(db, ChangeSet(db), f"move-{ts}", f"move-{ts}", "p", source,
                          dest, "CONTENT" if content else "STK", quantity, ts, "u", None,
                          "ANDROID", batch_id=batch_id)
    db.flush()
    return result


def batches(db, location):
    return list(db.scalars(select(Batch).where(Batch.location_id == location)).all())


def assert_logged(db, batch, kind="UPDATE"):
    db.flush()
    log = db.scalars(select(ChangeLog).where(ChangeLog.entity_id == batch.id)
                     .order_by(ChangeLog.id.desc())).first()
    assert log.change_kind == kind
    assert json.loads(log.snapshot) == svc._batch_to_dict(batch)
    return log


@pytest.mark.parametrize("location,state,date,expected,stored", [
    ("f", "FROZEN_BY_ME", 900, "FROZEN_BY_ME", 900),
    ("f", "FROZEN_BY_ME", None, "FROZEN_BY_ME", 1000),
    ("f", "BOUGHT_FROZEN", None, "BOUGHT_FROZEN", None),
    ("f", "FROZEN_UNKNOWN", None, "FROZEN_UNKNOWN", None),
    ("f", None, None, "FROZEN_UNKNOWN", None),
    ("k", None, None, "FRESH", None), ("v", "FRESH", None, "FRESH", None),
])
@pytest.mark.parametrize("content", [False, True])
def test_purchase_matrix(stock, location, state, date, expected, stored, content):
    response, batch = buy(stock, location, content=content, freeze_state=state,
                          freeze_date=date, date_kind="USE_BY")
    assert (batch.freeze_state, batch.stored_at, batch.thawed_at, batch.date_kind) == (expected, stored, None, "USE_BY")
    assert batch.remaining_quantity == 5
    assert_logged(stock, batch, "CREATE")
    history = next(e["payload"] for e in list_events(stock) if e["type"] == "PURCHASE")
    assert history == response
    assert history["dateKind"] == "USE_BY"
    assert history.get("freezeState") == state
    assert history.get("freezeDate") == date
    event_log = stock.scalars(select(ChangeLog).where(ChangeLog.entity_type == "PurchaseEvent")).one()
    assert json.loads(event_log.snapshot) == response


@pytest.mark.parametrize("location,state,date,ts,code", [
    ("f", "FRESH", None, 1000, "INVALID_FREEZE_STATE"),
    ("k", "FROZEN_BY_ME", None, 1000, "INVALID_FREEZE_STATE"),
    ("k", "BOUGHT_FROZEN", None, 1000, "INVALID_FREEZE_STATE"),
    ("v", "FROZEN_UNKNOWN", None, 1000, "INVALID_FREEZE_STATE"),
    ("k", "FRESH", 900, 1000, "INVALID_FREEZE_STATE"),
    ("f", "FROZEN_BY_ME", 1001, 1000, "INVALID_FREEZE_DATE"),
    ("f", "FROZEN_BY_ME", 310001, 400000, "INVALID_FREEZE_DATE"),
    ("f", "BOUGHT_FROZEN", 900, 1000, "INVALID_FREEZE_DATE"),
])
def test_purchase_invalid(stock, location, state, date, ts, code):
    with pytest.raises(BusinessRuleViolation) as exc:
        svc.commit_purchase(stock, ChangeSet(stock), "op", "event", "p", None, "123",
                            location, 1, None, None, None, None, None, None, None, ts,
                            "u", None, "ANDROID", freeze_state=state, freeze_date=date)
    assert exc.value.code == code
    assert stock.scalars(select(Batch)).all() == []
    assert stock.scalars(select(ChangeLog)).all() == []


def operation(db, op, batch_id=None, amount=1, stock_kind="STK", correction_total=None):
    cs = ChangeSet(db)
    args = (db, cs, "op", "event", "p")
    if op == "consume":
        return svc.consume(*args, "f", stock_kind, amount, 2000, "u", None, "ANDROID", batch_id=batch_id)
    if op == "correct":
        # newQuantity is the location total, even with a selected batch.
        total = sum(b.remaining_quantity for b in batches(db, "f") if b.is_content_tracked == (stock_kind == "CONTENT"))
        total = total if correction_total is None else correction_total
        return svc.correct_stock(*args, "f", stock_kind, None, total - amount,
                                 None, 2000, "u", None, "ANDROID", batch_id=batch_id)
    return svc.relocate(*args, "f", "k", stock_kind, amount, 2000, "u", None,
                        "ANDROID", batch_id=batch_id)


@pytest.mark.parametrize("op", ["consume", "correct", "relocate"])
@pytest.mark.parametrize("mismatch", ["missing", "product", "location", "stock_kind"])
def test_batch_id_mismatch(stock, op, mismatch):
    _, batch = buy(stock)
    if mismatch == "product":
        batch.product_id = "other"
    elif mismatch == "location":
        batch.location_id = "v"
    elif mismatch == "stock_kind":
        batch.is_content_tracked = True
    stock.flush()
    before = stock.scalar(select(ChangeLog.id).order_by(ChangeLog.id.desc()))
    with pytest.raises(BusinessRuleViolation) as exc:
        with stock.begin_nested():
            # Keep correction valid even when the selected lot no longer belongs to this pool.
            operation(stock, op, "missing" if mismatch == "missing" else batch.id,
                      correction_total=5)
    assert exc.value.code == "BATCH_MISMATCH"
    assert batch.remaining_quantity == 5
    assert stock.scalar(select(ChangeLog.id).order_by(ChangeLog.id.desc())) == before


@pytest.mark.parametrize("batch_id,code", [("missing", "BATCH_MISMATCH"), (None, "INVALID_QUANTITY")])
def test_correction_batch_ownership_precedes_quantity_validation(stock, batch_id, code):
    _, batch = buy(stock)
    before = stock.scalar(select(ChangeLog.id).order_by(ChangeLog.id.desc()))
    with pytest.raises(BusinessRuleViolation) as exc:
        with stock.begin_nested():
            svc.correct_stock(stock, ChangeSet(stock), "invalid", "invalid", "p", "f",
                              "STK", None, -1, None, 2000, "u", None, "ANDROID",
                              batch_id=batch_id)
    assert exc.value.code == code
    assert batch.remaining_quantity == 5
    assert stock.scalar(select(ChangeLog.id).order_by(ChangeLog.id.desc())) == before


@pytest.mark.parametrize("op", ["consume", "correct", "relocate"])
@pytest.mark.parametrize("content", [False, True])
def test_batch_id_no_spill(stock, op, content):
    _, selected = buy(stock, key="first", quantity=2, content=content)
    _, neighbour = buy(stock, key="second", content=content)
    kind = "CONTENT" if content else "STK"
    with pytest.raises(BusinessRuleViolation) as exc:
        with stock.begin_nested():
            operation(stock, op, selected.id, 3, kind)
    assert exc.value.code == "INSUFFICIENT_STOCK"
    assert selected.remaining_quantity == 2 and neighbour.remaining_quantity == 5
    result = operation(stock, op, selected.id, 1, kind)
    assert result["batchId"] == selected.id
    assert selected.remaining_quantity == 1 and neighbour.remaining_quantity == 5
    assert_logged(stock, selected)
    event_log = stock.scalars(select(ChangeLog).where(ChangeLog.change_kind == "EVENT")
                              .order_by(ChangeLog.id.desc())).first()
    assert json.loads(event_log.snapshot) == result
    assert next(e["payload"] for e in list_events(stock) if e["eventId"] == "event") == result
    if op == "relocate":
        moved = batches(stock, "k")[0]
        assert (moved.freeze_state, moved.stored_at, moved.thawed_at, moved.date_kind, moved.mhd) == ("FRESH", None, 2000, None, selected.mhd)
        assert_logged(stock, moved, "CREATE")


@pytest.mark.parametrize("op", ["consume", "correct", "relocate"])
def test_fifo_without_batch_id(stock, op):
    _, later = buy(stock, key="later", quantity=2)
    _, earlier = buy(stock, key="earlier", quantity=2)
    later.mhd, earlier.mhd = None, "2025-01-01"
    result = operation(stock, op, amount=3)
    assert "batchId" not in result
    assert stock.get(Batch, earlier.id) is None
    assert later.remaining_quantity == 1
    assert_logged(stock, later)
    log = stock.scalars(select(ChangeLog).where(ChangeLog.entity_id == earlier.id)
                        .order_by(ChangeLog.id.desc())).first()
    assert json.loads(log.snapshot) == {"id": earlier.id, "remainingQuantity": 0}


@pytest.mark.parametrize("location", ["f", "k"])
@pytest.mark.parametrize("selected", [False, True])
def test_correction_up(stock, location, selected):
    _, batch = buy(stock, location, date_kind="BEST_BEFORE")
    batch.thawed_at = 500
    old = svc._batch_to_dict(batch)
    result = svc.correct_stock(stock, ChangeSet(stock), "up", "up", "p", location,
                               "STK", None, 7, "2027-01-01", 2000, "u", None,
                               "ANDROID", batch_id=batch.id if selected else None)
    stock.flush()
    assert (result["oldQuantity"], result["newQuantity"]) == (5, 7)
    if selected:
        old["remainingQuantity"] = 7
        assert svc._batch_to_dict(batch) == old
        assert len(batches(stock, location)) == 1
        assert_logged(stock, batch)
    else:
        assert svc._batch_to_dict(batch) == old
        new = next(b for b in batches(stock, location) if b.id != batch.id)
        assert (new.remaining_quantity, new.freeze_state, new.stored_at, new.thawed_at,
                new.date_kind, new.mhd) == (2, "FROZEN_UNKNOWN" if location == "f" else "FRESH",
                                          None, None, None, "2027-01-01")
        assert_logged(stock, new, "CREATE")


def test_transitions_and_split_thaw_marker(stock):
    _, source = buy(stock, "f", freeze_state="FROZEN_BY_ME", freeze_date=900, date_kind="USE_BY")
    move(stock, "f", "k", 2000, 2, source.id)
    thawed = batches(stock, "k")[0]
    assert (thawed.freeze_state, thawed.stored_at, thawed.thawed_at) == ("FRESH", None, 2000)
    assert_logged(stock, thawed, "CREATE")
    move(stock, "k", "f2", 3000, 1, thawed.id)
    refrozen = batches(stock, "f2")[0]
    assert (refrozen.freeze_state, refrozen.stored_at, refrozen.thawed_at, refrozen.date_kind) == ("FROZEN_BY_ME", 3000, 2000, "USE_BY")
    assert_logged(stock, refrozen, "CREATE")
    move(stock, "k", "f2", 3001, 1, thawed.id)
    assert len(batches(stock, "f2")) == 2
    assert {b.thawed_at for b in batches(stock, "f2")} == {2000}
    move(stock, "f2", "f", 4000, 1, refrozen.id)
    moved = next(b for b in batches(stock, "f") if b.thawed_at is not None)
    assert (moved.stored_at, moved.thawed_at, moved.date_kind) == (3000, 2000, "USE_BY")
    assert_logged(stock, moved, "CREATE")


def test_thaw_does_not_merge_never_frozen_neighbour(stock):
    # Same origin and all old merge criteria: only thawed_at distinguishes them.
    _, source = buy(stock, "v")
    move(stock, "v", "k", 1500, 1, source.id)
    never_frozen = batches(stock, "k")[0]
    move(stock, "v", "f", 2000, 1, source.id)
    frozen = batches(stock, "f")[0]
    move(stock, "f", "k", 3000, 1, frozen.id)
    assert len(batches(stock, "k")) == 2
    assert never_frozen.thawed_at is None and never_frozen.remaining_quantity == 1
    thawed = next(b for b in batches(stock, "k") if b.id != never_frozen.id)
    assert (thawed.freeze_state, thawed.stored_at, thawed.thawed_at) == ("FRESH", None, 3000)
    assert_logged(stock, thawed, "CREATE")


@pytest.mark.parametrize("field,value", [
    (None, None), ("stored_at", 999), ("thawed_at", 500), ("date_kind", "USE_BY"),
    ("mhd", "2027-01-01"), ("freeze_state", "BOUGHT_FROZEN"),
    ("product_id", "other"), ("is_content_tracked", True), ("content_unit_label", "g"),
    ("event_timestamp", 999),
])
def test_merge_requires_full_equality(stock, field, value):
    _, source = buy(stock, freeze_state="FROZEN_BY_ME", freeze_date=900)
    move(stock, "f", "f2", 2000, 1, source.id)
    destination = batches(stock, "f2")[0]
    if field:
        setattr(destination, field, value)
    stock.flush()
    move(stock, "f", "f2", 3000, 1, source.id)
    rows = batches(stock, "f2")
    if field is None:
        assert len(rows) == 1 and destination.remaining_quantity == 2
        assert_logged(stock, destination)
    else:
        assert len(rows) == 2 and destination.remaining_quantity == 1
        incoming = next(b for b in rows if b.id != destination.id)
        assert (incoming.stored_at, incoming.thawed_at, incoming.date_kind) == (900, None, None)
        assert_logged(stock, incoming, "CREATE")


def test_non_freezer_move_preserves_lot_data(stock):
    _, source = buy(stock, "k", date_kind="BEST_BEFORE")
    source.thawed_at = 500
    source.stored_at = 400  # Historical data is not invented or rewritten.
    move(stock, "k", "v", 2000, 1, source.id)
    moved = batches(stock, "v")[0]
    assert (moved.freeze_state, moved.stored_at, moved.thawed_at, moved.date_kind) == ("FRESH", 400, 500, "BEST_BEFORE")
    assert_logged(stock, moved, "CREATE")


@pytest.mark.parametrize("fields,state,stored", [
    ({"freeze_state": "FROZEN_BY_ME", "freeze_date": 900}, "FROZEN_BY_ME", 900),
    ({"freeze_state": "BOUGHT_FROZEN"}, "BOUGHT_FROZEN", None),
    ({"freeze_state": "FROZEN_UNKNOWN"}, "FROZEN_UNKNOWN", None),
    ({"mhd": "2027-01-01", "date_kind": "USE_BY"}, "FROZEN_UNKNOWN", None),
])
def test_adjustment_happy_replay_revision_and_no_merge(stock, fields, state, stored):
    _, batch = buy(stock)
    batch.thawed_at = 500
    neighbour = Batch(**{column.name: getattr(batch, column.name) for column in Batch.__table__.columns})
    neighbour.id = "neighbour"
    stock.add(neighbour)
    stock.flush()
    before = stock.scalar(select(ChangeLog.revision).order_by(ChangeLog.id.desc()))
    result = svc.adjust_batch(stock, ChangeSet(stock), "adjust", "adjust", batch.id,
                              "u", None, "ANDROID", **fields)
    assert result == svc._batch_to_dict(batch)
    assert (result["freezeState"], result["storedAt"], result["thawedAt"]) == (state, stored, 500)
    assert result["mhd"] == fields.get("mhd", "2026-12-01")
    assert result["dateKind"] == fields.get("date_kind")
    log = assert_logged(stock, batch)
    assert log.revision == before + 1
    assert len(stock.scalars(select(ChangeLog).where(ChangeLog.revision == log.revision)).all()) == 1
    assert len(batches(stock, "f")) == 2 and neighbour.remaining_quantity == 5
    event = stock.scalars(select(BatchAdjustmentEvent)).one()
    assert event.batch_id == batch.id and event.freeze_state == fields.get("freeze_state")
    assert event.freeze_date == fields.get("freeze_date") and event.date_kind == fields.get("date_kind")
    assert [e["type"] for e in list_events(stock)] == ["PURCHASE"]
    assert svc.adjust_batch(stock, ChangeSet(stock), "adjust", "adjust", batch.id,
                            "u", None, "ANDROID", **fields) == result
    assert assert_logged(stock, batch).revision == log.revision
    assert len(stock.scalars(select(BatchAdjustmentEvent)).all()) == 1


@pytest.mark.parametrize("location,fields,code", [
    ("f", {}, "EMPTY_BATCH_ADJUSTMENT"),
    ("f", {"freeze_state": "FRESH"}, "INVALID_FREEZE_STATE"),
    ("f", {"freeze_state": "FROZEN_BY_ME"}, "INVALID_FREEZE_DATE"),
    ("f", {"freeze_state": "FROZEN_BY_ME", "freeze_date": 10001}, "INVALID_FREEZE_DATE"),
    ("f", {"freeze_state": "BOUGHT_FROZEN", "freeze_date": 900}, "INVALID_FREEZE_DATE"),
    ("f", {"mhd": "2027-01-01", "freeze_date": 900}, "INVALID_FREEZE_STATE"),
    ("k", {"freeze_state": "FRESH"}, "INVALID_FREEZE_STATE"),
    ("k", {"freeze_state": "FROZEN_UNKNOWN"}, "INVALID_FREEZE_STATE"),
    ("k", {"mhd": "2027-01-01", "freeze_date": 900}, "INVALID_FREEZE_STATE"),
])
def test_adjustment_invalid(stock, location, fields, code):
    _, batch = buy(stock, location)
    old = svc._batch_to_dict(batch)
    with pytest.raises(BusinessRuleViolation) as exc:
        with stock.begin_nested():
            svc.adjust_batch(stock, ChangeSet(stock), "adjust", "adjust", batch.id,
                             "u", None, "ANDROID", **fields)
    assert exc.value.code == code
    assert svc._batch_to_dict(batch) == old
    assert stock.scalars(select(BatchAdjustmentEvent)).all() == []


@pytest.mark.parametrize("invalid", ["missing", "empty", "deleted_product", "deleted_location"])
def test_adjustment_requires_active_batch(stock, invalid):
    from datetime import datetime
    _, batch = buy(stock)
    if invalid == "empty":
        batch.remaining_quantity = 0
    elif invalid == "deleted_product":
        stock.get(Product, "p").deleted_at = datetime(2026, 1, 1)
    elif invalid == "deleted_location":
        stock.get(Location, "f").deleted_at = datetime(2026, 1, 1)
    with pytest.raises(BusinessRuleViolation) as exc:
        svc.adjust_batch(stock, ChangeSet(stock), "adjust", "adjust",
                         "missing" if invalid == "missing" else batch.id,
                         "u", None, "ANDROID", date_kind="USE_BY")
    assert exc.value.code == {"deleted_product": "PRODUCT_NOT_FOUND", "deleted_location": "LOCATION_NOT_FOUND"}.get(invalid, "BATCH_NOT_FOUND")


def test_capabilities_empty_and_populated(stock):
    for page in (fetch_sync_page(stock, 0), fetch_snapshot_page(stock, None, None, None)):
        assert page["capabilities"] == ["wp45-batches-v1"] and page["dataEpoch"] == 2
    buy(stock)
    for page in (fetch_sync_page(stock, 0), fetch_snapshot_page(stock, None, None, None)):
        assert page["capabilities"] == ["wp45-batches-v1"] and page["dataEpoch"] == 2


@pytest.mark.parametrize("thawed_at", [None, 500])
@pytest.mark.parametrize("content", [False, True])
def test_fresh_lot_leaving_rekinded_freezer_keeps_marker(stock, thawed_at, content):
    _, source = buy(stock, "k", content=content, date_kind="USE_BY")
    source.thawed_at = thawed_at
    source.stored_at = 400
    stock.get(Location, "k").kind = "FREEZER"
    move(stock, "k", "v", 2000, 1, source.id, content=content)
    moved = batches(stock, "v")[0]
    assert (moved.freeze_state, moved.stored_at, moved.thawed_at, moved.date_kind) == (
        "FRESH", 400, thawed_at, "USE_BY")
    assert_logged(stock, moved, "CREATE")


@pytest.mark.parametrize("op", ["consume", "correct", "relocate"])
@pytest.mark.parametrize("content", [False, True])
def test_empty_selected_batch_is_mismatch_and_not_revived(stock, op, content):
    _, batch = buy(stock, content=content)
    batch.remaining_quantity = 0
    stock.flush()
    before = stock.scalar(select(ChangeLog.id).order_by(ChangeLog.id.desc()))
    with pytest.raises(BusinessRuleViolation) as exc:
        with stock.begin_nested():
            operation(stock, op, batch.id, amount=-1 if op == "correct" else 1,
                      stock_kind="CONTENT" if content else "STK")
    assert exc.value.code == "BATCH_MISMATCH"
    assert stock.get(Batch, batch.id).remaining_quantity == 0
    assert stock.scalar(select(ChangeLog.id).order_by(ChangeLog.id.desc())) == before


def test_list_events_sql_count_is_bounded(stock):
    from sqlalchemy import event
    from inventra_backend.db.models import PurchaseEvent
    stock.add_all([PurchaseEvent(
        id=f"history-{i}", product_id="p", timestamp=i, barcode="123", location_id="f",
        quantity=1, user_id="u", source="ANDROID", freeze_state="FROZEN_BY_ME",
        freeze_date=i, date_kind="USE_BY") for i in range(50)])
    stock.commit()
    stock.expunge_all()
    statements = []
    connection = stock.connection()
    def count(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)
    event.listen(connection, "before_cursor_execute", count)
    try:
        history = list_events(stock, "p")
    finally:
        event.remove(connection, "before_cursor_execute", count)
    assert len(history) == 50
    assert all(e["payload"]["dateKind"] == "USE_BY" for e in history)
    assert [e["payload"]["freezeDate"] for e in history] == list(range(50))
    assert len(statements) < 10, statements
