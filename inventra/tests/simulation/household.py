import json
from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from inventra_backend.db.base import get_engine
from inventra_backend.db.models import (
    Batch, BatchAdjustmentEvent, ChangeLog, ConsumptionEvent, CorrectionEvent,
    Location, ProcessedOperation, Product, PurchaseEvent, RelocationEvent,
)
from tests.ids import test_uuid as uid

DAY = 86_400_000
START = 1_760_000_000_000
EVENTS = {"purchases": PurchaseEvent, "consumptions": ConsumptionEvent,
          "corrections": CorrectionEvent, "relocations": RelocationEvent,
          "batch-adjustments": BatchAdjustmentEvent}


def payload(key, **fields):
    return dict(operationId=uid("op-"+key), id=uid(key), **fields)


def buy(key, product, loc, qty, name=None, **fields):
    if name:
        fields["newProduct"] = {"name": name}
    fields.setdefault("timestamp", START)
    return payload(key, productId=uid(product), locationId=uid(loc),
                   quantity=qty, barcode="bc-"+product, **fields)


def take(key, product, loc, qty, **fields):
    fields.setdefault("timestamp", START + DAY)
    return payload(key, productId=uid(product), locationId=uid(loc),
                   stockKind="STK", quantity=qty, **fields)


def state():
    with get_engine().connect() as conn:
        return {model.__tablename__: conn.execute(
            select(model.__table__).order_by(*model.__table__.primary_key)
        ).all() for model in (Location, Product, Batch, ChangeLog, ProcessedOperation, *EVENTS.values())}


def batches():
    with Session(get_engine()) as db:
        return {b.id: b for b in db.scalars(select(Batch))}


def index(rows):
    return {(r["entityType"], r["entityId"]): (r["changeKind"], r["snapshot"]) for r in rows}


class House:
    def __init__(self, pair):
        self.client, device = pair
        self.headers = {"Authorization": f"Bearer {device.token}"}
        self.rev = 0
        self.continuous = {}
        self.previous = {}

    def request(self, path, body=None, status=201, method="POST"):
        r = self.client.request(method, "/api/v1/"+path, json=body, headers=self.headers)
        assert r.status_code == status, r.text
        return r.json()

    def get(self, path):
        return self.request(path, status=200, method="GET")

    def reject(self, path, body, code="VALIDATION_ERROR", status=422, method="POST"):
        before = state()
        error = self.request(path, body, status, method)
        assert state() == before
        assert error["error"]["code"] == code
        return error

    def audit(self):
        delta = self.get(f"sync?since_revision={self.rev}")
        snap = self.get("snapshot")
        assert snap["nextCursor"] is None
        assert delta["hasMore"] is False
        assert delta["nextRevision"] == snap["snapshotRevision"] == self.rev + 1
        assert delta["capabilities"] == snap["capabilities"] == ["wp45-batches-v1"]
        assert delta["dataEpoch"] == snap["dataEpoch"] == 2
        with Session(get_engine()) as db:
            logs = db.scalars(select(ChangeLog).where(ChangeLog.revision > self.rev)
                              .order_by(ChangeLog.id))
            assert delta["changes"] == [
                dict(revision=r.revision, entityType=r.entity_type, entityId=r.entity_id,
                     changeKind=r.change_kind, snapshot=json.loads(r.snapshot)) for r in logs]
            active = set(db.scalars(select(Product.id).where(Product.deleted_at.is_(None))))
        updates = index(delta["changes"])
        self.continuous.update(updates)
        self.previous.update(updates)
        fresh = index(snap["entities"])
        assert self.previous == fresh == self.continuous
        self.previous = fresh
        self.rev += 1
        totals = Counter()
        by_location = Counter()
        rows = batches()
        assert {k for (t, k), (kind, _) in fresh.items()
                if t == "Batch" and kind != "DELETE"} == set(rows)
        for (t, k), (kind, data) in fresh.items():
            if t == "Batch" and kind == "DELETE":
                assert data == {"id": k, "remainingQuantity": 0}
        for k, b in rows.items():
            assert b.remaining_quantity >= 0
            if b.product_id in active and b.remaining_quantity:
                totals[b.product_id] += b.remaining_quantity
                by_location[b.product_id, b.location_id] += b.remaining_quantity
            assert fresh["Batch", k][1] == dict(
                id=k, productId=b.product_id, locationId=b.location_id,
                purchaseEventId=b.purchase_event_id, correctionEventId=b.correction_event_id,
                mhd=b.mhd, eventTimestamp=b.event_timestamp, storedAt=b.stored_at,
                freezeState=b.freeze_state, thawedAt=b.thawed_at, dateKind=b.date_kind,
                isContentTracked=False, contentUnitLabel=None, remainingQuantity=b.remaining_quantity)
        stock = self.get("stock")
        assert {r["productId"]: r["totalStk"] for r in stock} == dict(totals)
        assert {(r["productId"], loc["locationId"]): loc["quantity"]
                for r in stock for loc in r["stkByLocation"]} == dict(by_location)
        return updates

    def step(self, path, body):
        result = self.request(path, body)
        updates = self.audit()
        if path == "locations":
            assert result == dict(id=body["id"], name=body["name"], kind=body["kind"],
                                  version=1, deletedAt=None)
            assert updates["Location", body["id"]] == ("CREATE", result)
            return
        model = EVENTS[path]
        with Session(get_engine()) as db:
            event = db.get(model, body["id"])
            assert event is not None
            assert (event.user_id, event.source_device_id, event.source) == ("u1", "d1", "ANDROID")
            if path != "batch-adjustments":
                assert (result["userId"], result["sourceDeviceId"], result["source"]) == ("u1", "d1", "ANDROID")
                for field in ("batchId", "freezeState", "freezeDate", "dateKind"):
                    if field not in body:
                        assert field not in result
            for key, attr in (("productId", "product_id"), ("locationId", "location_id"),
                              ("fromLocationId", "from_location_id"), ("toLocationId", "to_location_id"),
                              ("timestamp", "timestamp"), ("quantity", "quantity"),
                              ("newQuantity", "new_quantity"), ("batchId", "batch_id"),
                              ("freezeDate", "freeze_date"), ("freezeState", "freeze_state"),
                              ("dateKind", "date_kind"), ("mhd", "mhd")):
                if key in body:
                    assert getattr(event, attr) == body[key]
                    if path != "batch-adjustments":
                        assert result[key] == body[key]
        if path == "batch-adjustments":
            assert updates == {("Batch", body["batchId"]): ("UPDATE", result)}
        else:
            assert result["eventId"] == body["id"]
            assert updates[model.__name__, body["id"]][1] == result
        return result
