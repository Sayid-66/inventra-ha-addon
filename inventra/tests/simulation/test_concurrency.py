from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from .household import House, batches, buy, index, payload, state, take, uid


def test_six_diners_want_the_last_three_servings(api_client_with_device):
    h = House(api_client_with_device)
    h.step("locations", payload("k", name="Kitchen", kind="FRIDGE"))
    h.step("purchases", buy("soup", "p", "k", 3, "Soup"))
    selected, = batches()
    h.step("purchases", buy("reserve", "p", "k", 7))
    reserve, = set(batches()) - {selected}
    gate = Barrier(6, timeout=10)

    def serve(i):
        body = take(f"meal-{i}", "p", "k", 1, batchId=selected)
        gate.wait(timeout=10)
        r = h.client.post("/api/v1/consumptions", headers=h.headers, json=body)
        return body["id"], r.status_code, r.json()

    pool = ThreadPoolExecutor(max_workers=6)
    try:
        tasks = [pool.submit(serve, i) for i in range(6)]
        results = [task.result(timeout=20) for task in tasks]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    assert sorted(status for _, status, _ in results) == [201]*3 + [422]*3
    winners = {}
    for key, status, result in results:
        if status == 201:
            assert (result["eventId"], result["quantity"], result["batchId"]) == (key, 1, selected)
            winners[key] = result
        else:
            assert result["error"]["code"] == "BATCH_MISMATCH"
    assert {b.id: b.remaining_quantity for b in batches().values()} == {reserve: 7}
    assert h.get("stock")[0]["totalStk"] == 7
    assert {r.id for r in state()["consumption_events"]} == winners.keys()
    delta = h.get(f"sync?since_revision={h.rev}")
    assert delta["nextRevision"] == h.rev+3
    changes = delta["changes"]
    assert len(changes) == 6
    assert [r["snapshot"]["remainingQuantity"] for r in changes if r["entityType"] == "Batch"] == [2, 1, 0]
    assert {r["entityId"]: r["snapshot"] for r in changes if r["entityType"] == "ConsumptionEvent"} == winners
    h.continuous.update(index(changes))
    assert h.continuous == index(h.get("snapshot")["entities"])
