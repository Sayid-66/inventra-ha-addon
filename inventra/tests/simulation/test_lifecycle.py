from .household import DAY, START, House, batches, buy, payload, take, uid


def weeks(h):
    expected = {}

    def step(path, body, *, new=None, changes=None):
        old = batches()
        before = set(old)
        result = h.step(path, body)
        rows = batches()
        for key, fields in (changes or {}).items():
            expected[key].update(fields)
            if fields.get("remaining_quantity") == 0:
                del expected[key]
        created = rows.keys() - before
        assert len(created) == int(new is not None)
        if new:
            key, = created
            expected[key] = new
        for key, fields in expected.items():
            assert {k: getattr(rows[key], k) for k in fields} == fields
        assert {k for k, b in rows.items() if b.product_id in {uid("fish"), uid("rice")}} == expected.keys()
        if path == "corrections":
            assert result["oldQuantity"] == sum(
                b.remaining_quantity for b in old.values() if b.location_id == body["locationId"])
        return next(iter(created), None)

    def lot(loc, qty, state, stored=None, thaw=None, kind="USE_BY", day=0, product="fish"):
        return dict(product_id=uid(product), location_id=uid(loc), remaining_quantity=qty,
                    freeze_state=state, stored_at=stored, thawed_at=thaw, date_kind=kind,
                    event_timestamp=START + day * DAY)

    for loc, name, kind in (("k", "K\u00fchlschrank", "FRIDGE"), ("f", "Eisfach", "FREEZER"),
                            ("v", "Vorrat", "PANTRY"), ("t", "Tiefkuehltruhe", "FREEZER")):
        step("locations", payload(loc, name=name, kind=kind))
    fresh = step("purchases", buy("catch", "fish", "k", 7, "Lachs", mhd="2026-02-01",
                                  dateKind="USE_BY"), new=lot("k", 7, "FRESH"))
    step("purchases", buy("bag", "rice", "v", 4, "Reis", dateKind="BEST_BEFORE"),
         new=lot("v", 4, "FRESH", kind="BEST_BEFORE", product="rice"))
    bought = step("purchases", buy("box", "fish", "f", 4, timestamp=START+DAY,
                                   freezeState="BOUGHT_FROZEN", dateKind="BEST_BEFORE"),
                  new=lot("f", 4, "BOUGHT_FROZEN", kind="BEST_BEFORE", day=1))
    step("purchases", buy("home", "fish", "f", 2, timestamp=START+2*DAY,
                          freezeState="FROZEN_BY_ME", freezeDate=START+DAY, dateKind="USE_BY"),
         new=lot("f", 2, "FROZEN_BY_ME", START+DAY, day=2))

    def move(day, key, dest, qty, new):
        original = expected[key]
        return step("relocations", payload(str(day), productId=uid("fish"), stockKind="STK",
                    fromLocationId=original["location_id"], toLocationId=uid(dest), quantity=qty,
                    timestamp=START+day*DAY, batchId=key), new=new,
                    changes={key: dict(remaining_quantity=original["remaining_quantity"]-qty)})

    frozen = move(3, fresh, "f", 5, lot("f", 5, "FROZEN_BY_ME", START+3*DAY))
    second = move(5, frozen, "t", 3, lot("t", 3, "FROZEN_BY_ME", START+3*DAY))
    thaw = move(8, second, "k", 3, lot("k", 3, "FRESH", thaw=START+8*DAY))
    move(9, thaw, "f", 2, lot("f", 2, "FROZEN_BY_ME", START+9*DAY, START+8*DAY))
    step("consumptions", take("meal", "fish", "k", 1, batchId=thaw, timestamp=START+10*DAY),
         changes={thaw: dict(remaining_quantity=0)})
    step("consumptions", take("lunch", "fish", "k", 1, timestamp=START+11*DAY),
         changes={fresh: dict(remaining_quantity=1)})
    extra = None
    for day, total, key, remaining in [(12, 12, bought, 6), (14, 11, bought, 5),
                                       (17, 14, None, 3), (21, 13, None, 2)]:
        fields = dict(batchId=key) if key else {}
        new = lot("f", 3, "FROZEN_UNKNOWN", kind=None, day=17) if day == 17 else None
        changed = {} if new else {key or extra: dict(remaining_quantity=remaining)}
        if new:
            fields["mhdForIncrease"] = "2026-01-01"
        created = step("corrections", payload(str(day), productId=uid("fish"), locationId=uid("f"),
                       stockKind="STK", newQuantity=total, timestamp=START+day*DAY, **fields),
                       new=new, changes=changed)
        if created:
            extra = created
    assert extra is not None
    step("batch-adjustments", payload("adjust", batchId=extra, freezeState="FROZEN_BY_ME",
         freezeDate=START+16*DAY, dateKind="BEST_BEFORE", mhd="2026-05-01"),
         changes={extra: dict(freeze_state="FROZEN_BY_ME", stored_at=START+16*DAY,
                              date_kind="BEST_BEFORE", mhd="2026-05-01")})


def test_three_weeks(api_client_with_device):
    weeks(House(api_client_with_device))
