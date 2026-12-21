import pytest
from sqlalchemy.orm import Session

from inventra_backend.db.base import get_engine
from inventra_backend.db.models import ConsumptionEvent, Device
from .household import House, batches, buy, payload, state, uid

VOICE = "consumptions/by-name"


def command(key, spoken, qty=1):
    return dict(operationId=uid("voice-"+key), productName=spoken, quantity=qty)


@pytest.fixture
def kitchen(api_client_with_device):
    h = House(api_client_with_device)
    h.step("locations", payload("k", name="Kitchen", kind="PANTRY"))
    with Session(get_engine()) as db:
        db.get(Device, "d1").default_location_id = uid("k")
        db.commit()
    for product, name in (("t", "Frische Tomaten"), ("c", "K\u00e4se gro\u00df"),
                          ("m", "Bio Frische Milch"), ("h", "H-Milch")):
        h.step("purchases", buy("sale-"+product, product, "k", 4, name))
    return h


def test_spoken_groceries(kitchen):
    h = kitchen
    error = h.reject(VOICE, command("many", "milch"), "AMBIGUOUS_PRODUCT_NAME", 409)
    assert {c["id"] for c in error["candidates"]} == {uid("m"), uid("h")}
    h.reject(VOICE, command("prefix", "Toma"), "PRODUCT_NAME_NOT_FOUND", 404)
    # The resolver strips "en" from Tomaten, so even the stem alone matches.
    stem = h.request(VOICE, command("stem", "Tomat"))
    assert stem["productId"] == uid("t")
    h.audit()
    history = []
    for key, spoken in (("t", "Tomate"), ("c", "KAESE GROSS!"),
                        ("m", "milch bio"), ("h", "H Milch!")):
        body = command(key, spoken)
        result = h.request(VOICE, body)
        assert result["productId"] == uid(key) and result["quantity"] == 1
        assert result["locationId"] == uid("k") and result["source"] == "HOME_ASSISTANT"
        assert h.audit()["ConsumptionEvent", result["eventId"]] == ("EVENT", result)
        with Session(get_engine()) as db:
            event = db.get(ConsumptionEvent, result["eventId"])
            assert (event.product_id, event.quantity) == (uid(key), 1)
        history.append((body, result))
    before = state()
    for body, result in reversed(history):
        assert h.request(VOICE, body) == result
    assert state() == before
    assert {b.product_id: b.remaining_quantity for b in batches().values()} == {
        uid("t"): 2, uid("m"): 3, uid("h"): 3, uid("c"): 3}


def test_voice_payload_conflict(kitchen):
    body = command("same", "Tomate")
    first = kitchen.request(VOICE, body)
    before = state()
    replay = kitchen.client.post("/api/v1/"+VOICE, headers=kitchen.headers,
                                 json=command("same", "H-Milch", 2))
    assert state() == before
    assert replay.status_code == 409, (first, replay.json())
    assert replay.json()["error"]["code"] == "OPERATION_ID_PAYLOAD_MISMATCH"
