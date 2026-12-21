from types import SimpleNamespace

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from inventra_backend.db.base import get_engine
from inventra_backend.db.models import Batch
from inventra_backend.services import inventory_service
from .household import START, House, batches, buy, payload, state, take, uid


def test_names_kinds_and_reuse(api_client_with_device):
    h = House(api_client_with_device)
    name = "K\u00fcche \U0001f951"
    h.step("locations", payload("one", name=name, kind="FRIDGE"))
    h.reject("locations", payload("duplicate", name="  "+name.upper()+" "), "DUPLICATE_ENTITY", 409)
    h.reject("locations", payload("oversize", name="a"*5000))
    h.reject("purchases", buy("long", "a", "one", 1, "b"*5000))
    for kind in ("ICE", "freezer", "", 4):
        h.reject("locations", payload("invalid", name="Cold", kind=kind))
    deleted = h.request("locations/"+uid("one"), dict(operationId=uid("del"), version=1), 200, "DELETE")
    assert deleted["version"] == 2 and deleted["deletedAt"]
    assert h.audit()["Location", uid("one")] == ("DELETE", deleted)
    h.step("locations", payload("two", name=name.upper(), kind="PANTRY"))
    assert [r["id"] for r in h.get("locations")] == [uid("two")]
    h.step("purchases", buy("fruit", "apple", "two", 3, "\u00c4pfel \U0001f34e"))
    assert h.continuous["Product", uid("apple")][1]["name"] == "\u00c4pfel \U0001f34e"


def test_skew_and_quantities(api_client_with_device, monkeypatch):
    h = House(api_client_with_device)
    monkeypatch.setattr(inventory_service, "time", SimpleNamespace(time=lambda: START/1000))
    h.step("locations", payload("f", name="Freezer", kind="FREEZER"))
    for qty in (-1, 0, 1.5, 1_000_001, 10**40, "NaN", "Infinity"):
        h.reject("purchases", buy("bad", "food", "f", qty, "Food"))
    for offset in (300001, 300000):
        body = buy("edge", "food", "f", 4, "Food", freezeState="FROZEN_BY_ME",
                   timestamp=START+offset, freezeDate=START+offset)
        if offset > 300000:
            h.reject("purchases", body, "INVALID_FREEZE_DATE")
        else:
            h.step("purchases", body)
    b, = batches().values()
    assert b.stored_at == START+300000
    h.reject("batch-adjustments", payload("bad-time", batchId=b.id, freezeState="FROZEN_BY_ME",
                                          freezeDate=START+1), "INVALID_FREEZE_DATE")
    h.step("batch-adjustments", payload("now", batchId=b.id, freezeState="FROZEN_BY_ME",
                                       freezeDate=START))
    assert batches()[b.id].stored_at == START
    for qty in (-1, 0, 0.125, "NaN"):
        h.reject("consumptions", take("bad", "food", "f", qty))
    h.reject("consumptions", take("huge", "food", "f", 10**40))
    h.reject("consumptions", dict(take("kind", "food", "f", 1), stockKind="PACK"))
    h.reject("purchases", buy("bad", "food", "f", 1, dateKind="SELL_BY"))
    h.reject("purchases", buy("bad", "food", "f", 1, freezeState="ICY"))


def test_stale_and_foreign_lots(api_client_with_device):
    h = House(api_client_with_device)
    for loc in ("a", "b"):
        h.step("locations", payload(loc, name=loc, kind="PANTRY"))
    for key, product, loc, name in (("x", "p", "a", "Flour"), ("y", "q", "a", "Sugar"),
                                    ("z", "p", "b", None), ("d", "p", "a", None)):
        h.step("purchases", buy(key, product, loc, 2, name))
    ids = {b.purchase_event_id: b.id for b in batches().values()}
    gone = ids[uid("d")]
    h.step("consumptions", take("finish", "p", "a", 2, batchId=gone))
    assert gone not in batches()
    with Session(get_engine()) as db:
        db.add(Batch(id=uid("empty"), product_id=uid("p"), location_id=uid("a"),
                     remaining_quantity=0, event_timestamp=START, is_content_tracked=False,
                     freeze_state="FRESH"))
        db.commit()
    for bad in (ids[uid("y")], ids[uid("z")], gone, uid("empty"), uid("missing")):
        h.reject("consumptions", take("try", "p", "a", 1, batchId=bad), "BATCH_MISMATCH")
        h.reject("corrections", payload("fix", productId=uid("p"), locationId=uid("a"),
                 stockKind="STK", batchId=bad, newQuantity=4, timestamp=START), "BATCH_MISMATCH")
        h.reject("relocations", payload("move", productId=uid("p"), fromLocationId=uid("a"),
                 toLocationId=uid("b"), stockKind="STK", batchId=bad, quantity=1,
                 timestamp=START), "BATCH_MISMATCH")
    for fields in ({}, {"batchId": ids[uid("x")]}):
        h.reject("consumptions", take("too-many", "p", "a", 3, **fields), "INSUFFICIENT_STOCK")


def test_legacy_and_future_fields(api_client_with_device):
    h = House(api_client_with_device)
    for loc, name in (("f", "Freezer"), ("k", "Keller")):
        result = h.request("locations", payload(loc, name=name))
        assert result["kind"] == ("FREEZER" if loc == "f" else "PANTRY")
        h.audit()
    extra = {"futureClient": {"quality": "ok"}}
    purchase = h.step("purchases", buy("first", "p", "f", 6, "Soup"))
    b, = batches().values()
    assert (b.freeze_state, b.stored_at, b.date_kind) == ("FROZEN_UNKNOWN", None, None)
    # Wire shape emitted when the peer has no WP45 capability. The HTTP peer
    # here is always head, so this exercises payload compatibility only.
    intended = buy("second", "p", "k", 2, freezeState="FRESH", dateKind="USE_BY", **extra)
    fallback = {k: v for k, v in intended.items() if k not in {"freezeState", "dateKind"}}
    another = h.step("purchases", fallback)
    move = h.step("relocations", payload("move", productId=uid("p"), fromLocationId=uid("f"),
                  toLocationId=uid("k"), stockKind="STK", quantity=2, timestamp=START+1, **extra))
    use = h.step("consumptions", take("eat", "p", "f", 1, **extra))
    fix = h.step("corrections", payload("correct", productId=uid("p"), locationId=uid("f"),
                 newQuantity=5, timestamp=START+2, stockKind="STK", **extra))
    assert (fix["oldQuantity"], fix["newQuantity"]) == (3, 5)
    for event in (purchase, another, move, use, fix):
        assert not {"freezeState", "freezeDate", "dateKind", "batchId", "futureClient"} & event.keys()
    assert sorted((b.remaining_quantity, b.freeze_state, b.stored_at, b.thawed_at or 0)
                  for b in batches().values()) == [
        (2, "FRESH", None, 0), (2, "FRESH", None, START+1),
        (2, "FROZEN_UNKNOWN", None, 0), (3, "FROZEN_UNKNOWN", None, 0)]


def test_out_of_range_correction(api_client_with_device):
    h = House(api_client_with_device)
    h.step("locations", payload("k", name="Shelf", kind="PANTRY"))
    h.step("purchases", buy("first", "p", "k", 2, "Tea"))
    before = state()
    client = TestClient(h.client.app, raise_server_exceptions=False)
    response = client.post("/api/v1/corrections", headers=h.headers, json=payload(
        "huge", productId=uid("p"), locationId=uid("k"), stockKind="STK",
        newQuantity=2**63, timestamp=START))
    assert state() == before
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
