import json
import time

from sqlalchemy import select
from sqlalchemy.orm import Session

from inventra_backend.db.base import get_engine
from inventra_backend.db.models import Batch, BatchAdjustmentEvent, ChangeLog, Location, Product
from tests.ids import test_uuid


def setup_stock():
    with Session(get_engine()) as db:
        db.add_all([Product(id=test_uuid("p"), name="Food"), Product(id=test_uuid("other"), name="Other")])
        for key,kind in (("f","FREEZER"),("k","FRIDGE"),("v","PANTRY")):
            db.add(Location(id=test_uuid(key), name=key, normalized_name=key, kind=kind))
        db.flush()
        for key,product,location,content,qty in (
            ("selected","p","f",False,2), ("neighbour","p","f",False,5),
            ("wrong-product","other","f",False,5), ("wrong-location","p","k",False,5),
            ("wrong-kind","p","f",True,5),
        ):
            db.add(Batch(id=test_uuid(key), product_id=test_uuid(product), location_id=test_uuid(location),
                         event_timestamp=1000, remaining_quantity=qty, is_content_tracked=content,
                         freeze_state="FROZEN_UNKNOWN" if location == "f" else "FRESH"))
        db.commit()


def test_purchase_http_matrix_and_persisted_fields(api_client_with_device):
    client,device = api_client_with_device
    headers = {"Authorization": f"Bearer {device.token}"}
    setup_stock()
    cases = [
        ("f", {}, 201, "FROZEN_UNKNOWN", None),
        ("f", {"freezeState":"FROZEN_BY_ME"}, 201, "FROZEN_BY_ME", 1000),
        ("f", {"freezeState":"FROZEN_BY_ME", "freezeDate":900, "dateKind":"USE_BY"}, 201, "FROZEN_BY_ME", 900),
        ("f", {"freezeState":"BOUGHT_FROZEN"}, 201, "BOUGHT_FROZEN", None),
        ("f", {"freezeState":"FROZEN_UNKNOWN"}, 201, "FROZEN_UNKNOWN", None),
        ("f", {"freezeState":"FRESH"}, 422, "INVALID_FREEZE_STATE", None),
        ("k", {"freezeState":"FROZEN_BY_ME"}, 422, "INVALID_FREEZE_STATE", None),
        ("k", {"freezeState":"BOUGHT_FROZEN"}, 422, "INVALID_FREEZE_STATE", None),
        ("k", {"freezeState":"FROZEN_UNKNOWN"}, 422, "INVALID_FREEZE_STATE", None),
        ("k", {"freezeDate":900}, 422, "INVALID_FREEZE_STATE", None),
        ("f", {"freezeState":"FROZEN_BY_ME", "freezeDate":1001}, 422, "INVALID_FREEZE_DATE", None),
    ]
    for index,(location,fields,status,state,stored) in enumerate(cases):
        event_id = test_uuid(f"purchase-{index}")
        payload = {"operationId":test_uuid(f"purchase-op-{index}"),"id":event_id,
                   "productId":test_uuid("p"),"barcode":"123","locationId":test_uuid(location),
                   "quantity":1,"timestamp":1000,**fields}
        response = client.post("/api/v1/purchases",json=payload,headers=headers)
        assert response.status_code == status, response.text
        if status == 422:
            assert response.json()["error"]["code"] == state
            continue
        for key,value in fields.items():
            assert response.json()[key] == value
        with Session(get_engine()) as db:
            batch = db.scalars(select(Batch).where(Batch.purchase_event_id == event_id)).one()
            log = db.scalars(select(ChangeLog).where(ChangeLog.entity_id == batch.id)).one()
            data = json.loads(log.snapshot)
            assert (data["freezeState"],data["storedAt"],data["dateKind"]) == (state,stored,fields.get("dateKind"))
            event_log = db.scalars(select(ChangeLog).where(ChangeLog.entity_id == event_id)).one()
            assert json.loads(event_log.snapshot) == response.json()


def test_batch_selection_http_errors_and_success(api_client_with_device):
    client,device = api_client_with_device
    headers = {"Authorization": f"Bearer {device.token}"}
    setup_stock()
    counter = 0
    for endpoint in ("consumptions","corrections","relocations"):
        for key in ("missing","wrong-product","wrong-location","wrong-kind","selected"):
            counter += 1
            payload = {"operationId":test_uuid(f"op-{counter}"),"id":test_uuid(f"event-{counter}"),
                       "productId":test_uuid("p"),"stockKind":"STK","timestamp":2000,"batchId":test_uuid(key)}
            if endpoint == "relocations":
                payload.update(fromLocationId=test_uuid("f"),toLocationId=test_uuid("v"),quantity=3)
            else:
                payload["locationId"] = test_uuid("f")
                payload.update({"quantity":3} if endpoint == "consumptions" else {"newQuantity":4})
            response = client.post(f"/api/v1/{endpoint}",json=payload,headers=headers)
            assert response.status_code == 422, response.text
            assert response.json()["error"]["code"] == ("INSUFFICIENT_STOCK" if key == "selected" else "BATCH_MISMATCH")
        # Restore the selected lot between event types, then take only one unit.
        with Session(get_engine()) as db:
            db.get(Batch,test_uuid("selected")).remaining_quantity = 2
            db.commit()
        counter += 1
        payload.update(operationId=test_uuid(f"op-{counter}"),id=test_uuid(f"event-{counter}"))
        payload.update({"newQuantity":6} if endpoint == "corrections" else {"quantity":1})
        response = client.post(f"/api/v1/{endpoint}",json=payload,headers=headers)
        assert response.status_code == 201, response.text
        assert response.json()["batchId"] == test_uuid("selected")
        with Session(get_engine()) as db:
            selected = db.get(Batch,test_uuid("selected"))
            assert selected.remaining_quantity == 1
            assert db.get(Batch,test_uuid("neighbour")).remaining_quantity == 5
            log = db.scalars(select(ChangeLog).where(ChangeLog.entity_id == selected.id)
                             .order_by(ChangeLog.id.desc())).first()
            assert json.loads(log.snapshot)["remainingQuantity"] == 1


def test_adjustments_http_validation_replay_and_capabilities(api_client_with_device):
    client,device = api_client_with_device
    headers = {"Authorization": f"Bearer {device.token}"}
    setup_stock()
    cases = [({}, "VALIDATION_ERROR"), ({"mhd":None}, "VALIDATION_ERROR"),
             ({"mhd":"invalid"}, "VALIDATION_ERROR"), ({"dateKind":None}, "VALIDATION_ERROR"),
             ({"freezeState":"FRESH"}, "INVALID_FREEZE_STATE"),
             ({"freezeState":"FROZEN_BY_ME"}, "INVALID_FREEZE_DATE"),
             ({"freezeState":"FROZEN_BY_ME","freezeDate":int(time.time()*1000)+100000}, "INVALID_FREEZE_DATE"),
             ({"freezeDate":900}, "VALIDATION_ERROR"),
             ({"freezeState":"BOUGHT_FROZEN","freezeDate":900}, "INVALID_FREEZE_DATE")]
    for index,(fields,code) in enumerate(cases):
        response = client.post("/api/v1/batch-adjustments",headers=headers,json={
            "operationId":test_uuid(f"bad-op-{index}"),"id":test_uuid(f"bad-event-{index}"),
            "batchId":test_uuid("selected"),**fields})
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == code
    response = client.post("/api/v1/batch-adjustments",headers=headers,json={
        "operationId":test_uuid("fridge-op"),"id":test_uuid("fridge-event"),
        "batchId":test_uuid("wrong-location"),"freezeState":"FROZEN_UNKNOWN"})
    assert response.status_code == 422 and response.json()["error"]["code"] == "INVALID_FREEZE_STATE"
    with Session(get_engine()) as db:
        db.get(Batch,test_uuid("selected")).thawed_at = 500
        db.commit()
    payload = {"operationId":test_uuid("adjust-op"),"id":test_uuid("adjust-event"),
               "batchId":test_uuid("selected"),"freezeState":"FROZEN_BY_ME","freezeDate":900,
               "mhd":"2027-01-01","dateKind":"USE_BY"}
    first = client.post("/api/v1/batch-adjustments",json=payload,headers=headers)
    second = client.post("/api/v1/batch-adjustments",json=payload,headers=headers)
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    data = first.json()
    assert (data["storedAt"],data["thawedAt"],data["dateKind"],data["mhd"]) == (900,500,"USE_BY","2027-01-01")
    with Session(get_engine()) as db:
        assert len(db.scalars(select(BatchAdjustmentEvent)).all()) == 1
        logs = db.scalars(select(ChangeLog)).all()
        assert len(logs) == 1 and logs[0].entity_type == "Batch" and logs[0].revision == 1
        assert json.loads(logs[0].snapshot) == data
    for url in ("/api/v1/sync?since_revision=0","/api/v1/snapshot"):
        response = client.get(url,headers=headers)
        assert response.status_code == 200
        assert response.json()["capabilities"] == ["wp45-batches-v1"]
        assert response.json()["dataEpoch"] == 2
    payload["freezeDate"] = 800
    mismatch = client.post("/api/v1/batch-adjustments",json=payload,headers=headers)
    assert mismatch.status_code == 409 and mismatch.json()["error"]["code"] == "OPERATION_ID_PAYLOAD_MISMATCH"


def test_batch_adjustments_require_valid_token(api_client):
    payload = {"operationId": test_uuid("unauth-op"), "id": test_uuid("unauth-event"),
               "batchId": test_uuid("selected"), "dateKind": "USE_BY"}
    for headers in ({}, {"Authorization": "Bearer invalid-token"}):
        response = api_client.post("/api/v1/batch-adjustments", json=payload, headers=headers)
        assert response.status_code == 401, response.text
