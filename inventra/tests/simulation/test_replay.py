from random import Random

from .household import START, House, batches, buy, payload, state, take, uid


def test_catalogue_and_inventory_retries(api_client_with_device):
    h = House(api_client_with_device)
    history = []

    def book(path, body, conflict, method="POST"):
        status = 201 if method == "POST" else 200
        result = h.request(path, body, status, method)
        h.audit()
        before = state()
        assert h.request(path, body, status, method) == result
        assert state() == before
        h.reject(path, dict(body, **conflict), "OPERATION_ID_PAYLOAD_MISMATCH", 409, method)
        history.append((path, body, method, status, result))
        return result

    for path in ("locations", "products"):
        key = "temporary-"+path
        item = path+"/"+uid(key)
        book(path, payload(key, name="Temporary"), dict(name="Other"))
        book(item, dict(operationId=uid("rename-"+key), name="New", version=1),
             dict(name="Different"), "PATCH")
        deleted = book(item, dict(operationId=uid("delete-"+key), version=2),
                       dict(version=3), "DELETE")
        assert deleted["deletedAt"] and deleted["version"] == 3
    book("locations", payload("f", name="Cold", kind="FREEZER"), dict(kind="FRIDGE"))
    book("locations", payload("v", name="Shelf", kind="PANTRY"), dict(name="Other"))
    book("purchases", buy("bag", "p", "f", 8, "Peas", freezeState="FROZEN_BY_ME",
                          freezeDate=START), dict(freezeDate=START-1))
    lot, = batches()
    book("batch-adjustments", payload("date", batchId=lot, dateKind="USE_BY"),
         dict(dateKind="BEST_BEFORE"))
    book("corrections", payload("up", productId=uid("p"), locationId=uid("f"), stockKind="STK",
         timestamp=START+1, batchId=lot, newQuantity=9), dict(newQuantity=10))
    book("relocations", payload("move", productId=uid("p"), fromLocationId=uid("f"),
         toLocationId=uid("v"), stockKind="STK", batchId=lot, timestamp=START+2, quantity=3),
         dict(quantity=2))
    book("consumptions", take("eat", "p", "f", 6, batchId=lot), dict(quantity=5))
    h.step("purchases", buy("later", "p", "v", 1, timestamp=START+100_000_000))
    before = state()
    for path, body, method, status, result in reversed(history):
        assert h.request(path, body, status, method) == result
    assert state() == before
    assert lot not in batches()
    assert h.get("stock")[0]["totalStk"] == 4


def test_fifty_offline_writes_retried_twice(api_client_with_device):
    h = House(api_client_with_device)
    rng = Random(452026)
    h.step("locations", payload("v", name="Shelf", kind="PANTRY"))
    h.step("purchases", buy("start", "p", "v", 35, "Beans"))
    total = 35
    history = []
    for i in range(50):
        key = f"day-{i}"
        ts = START + (i+1)*43_200_000
        qty = rng.randint(1, 5)
        action = rng.choice(["buy", "eat", "count"])
        if action == "buy" or total <= qty:
            path, body = "purchases", buy(key, "p", "v", qty, timestamp=ts)
            total += qty
        elif action == "eat":
            path, body = "consumptions", take(key, "p", "v", qty, timestamp=ts)
            total -= qty
        else:
            total += rng.choice([-qty, qty])
            path = "corrections"
            body = payload(key, productId=uid("p"), locationId=uid("v"), stockKind="STK",
                           newQuantity=total, timestamp=ts)
        history.append((path, body, h.step(path, body)))
        assert sum(b.remaining_quantity for b in batches().values()) == total
    before = state()
    for _ in range(2):
        rng.shuffle(history)
        for path, body, result in history:
            assert h.request(path, body) == result
        assert state() == before
        assert h.get(f"sync?since_revision={h.rev}")["changes"] == []
