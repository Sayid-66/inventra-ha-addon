import json

import pytest

from inventra_backend.db.models import ProcessedOperation
from inventra_backend.idempotency.operations import _hash_payload
from inventra_backend.revision.change_log import ChangeSet
from inventra_backend.schemas.events import (
    PurchaseCreateRequest, ConsumptionCreateRequest, CorrectionCreateRequest, RelocationCreateRequest,
)
from inventra_backend.services import inventory_service as svc
from tests.ids import test_uuid


@pytest.mark.parametrize("kind", ["purchase", "consume", "correct", "relocate"])
def test_old_client_hash_and_pre_s2_key_replay(db_session, kind):
    ids = {key: test_uuid(key) for key in ("op", "event", "product", "location", "dest")}
    common = {"operationId": ids["op"], "id": ids["event"], "productId": ids["product"], "timestamp": 1000}
    if kind == "purchase":
        request = PurchaseCreateRequest(**common, barcode="123", locationId=ids["location"], quantity=2)
        legacy = {"op": "commit_purchase", "id": ids["event"], "productId": ids["product"],
                  "newProduct": None, "barcode": "123", "locationId": ids["location"], "quantity": 2,
                  "storeId": None, "pricePerUnitCents": None, "mhd": None, "minStock": None,
                  "contentUnitLabel": None, "contentTotal": None, "contentBreakdown": None, "timestamp": 1000}
        def call():
            return svc.commit_purchase(db_session, ChangeSet(db_session), request.operation_id,
                request.id, request.product_id, None, request.barcode, request.location_id,
                request.quantity, None, None, None, None, None, None, None, request.timestamp,
                "u", None, "ANDROID", freeze_state=request.freeze_state,
                freeze_date=request.freeze_date, date_kind=request.date_kind)
    elif kind == "consume":
        request = ConsumptionCreateRequest(**common, locationId=ids["location"], stockKind="STK", quantity=2)
        legacy = {"op": "consume", "id": ids["event"], "productId": ids["product"],
                  "locationId": ids["location"], "stockKind": "STK", "quantity": 2, "timestamp": 1000}
        def call():
            return svc.consume(db_session, ChangeSet(db_session), request.operation_id, request.id,
                request.product_id, request.location_id, request.stock_kind, request.quantity,
                request.timestamp, "u", None, "ANDROID", batch_id=request.batch_id)
    elif kind == "correct":
        request = CorrectionCreateRequest(**common, locationId=ids["location"], stockKind="STK", newQuantity=2)
        legacy = {"op": "correct_stock", "id": ids["event"], "productId": ids["product"],
                  "locationId": ids["location"], "stockKind": "STK", "contentUnitLabel": None,
                  "newQuantity": 2, "mhdForIncrease": None, "timestamp": 1000}
        def call():
            return svc.correct_stock(db_session, ChangeSet(db_session), request.operation_id, request.id,
                request.product_id, request.location_id, request.stock_kind, None, request.new_quantity,
                None, request.timestamp, "u", None, "ANDROID", batch_id=request.batch_id)
    else:
        request = RelocationCreateRequest(**common, fromLocationId=ids["location"], toLocationId=ids["dest"], stockKind="STK", quantity=2)
        legacy = {"op": "relocate", "id": ids["event"], "productId": ids["product"],
                  "fromLocationId": ids["location"], "toLocationId": ids["dest"], "stockKind": "STK",
                  "quantity": 2, "timestamp": 1000}
        def call():
            return svc.relocate(db_session, ChangeSet(db_session), request.operation_id, request.id,
                request.product_id, request.from_location_id, request.to_location_id, request.stock_kind,
                request.quantity, request.timestamp, "u", None, "ANDROID", batch_id=request.batch_id)
    stored_response = {"eventId": ids["event"], "legacy": True}
    old_hash = _hash_payload(legacy)
    db_session.add(ProcessedOperation(operation_id=ids["op"], payload_hash=old_hash,
                                       result_snapshot=json.dumps(stored_response)))
    db_session.flush()
    # Real run_idempotent compares the new path's payload hash to the legacy hash.
    # No product/location rows exist: accidentally executing perform would fail.
    assert call() == stored_response
    assert db_session.get(ProcessedOperation, ids["op"]).payload_hash == old_hash
