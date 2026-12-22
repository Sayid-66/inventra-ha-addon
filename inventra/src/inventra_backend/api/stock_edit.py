from __future__ import annotations

import hmac
import json
import secrets
import time
from urllib.parse import parse_qs

from fastapi import BackgroundTasks, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from ..auth.ingress_identity import require_ingress_identity
from ..db.base import get_db
from ..db.models import Source
from ..revision.change_log import change_set
from ..schemas.events import MAX_QUANTITY
from ..services import bring_service
from ..services.ids import new_id
from ..services.inventory_service import correct_stock
from ..services.stock_query_service import build_summary_for_product
from ..web_templates import ingress_url, templates

_KEY = secrets.token_bytes(32)


def edit_ticket(user, product, stock, kind):
    data = json.dumps([user, product["productId"], stock["locationId"], kind,
                       stock["quantity"], int(time.time())]).encode()
    return data.hex() + "." + hmac.digest(_KEY, data, "sha256").hex()


async def edit_stock(
    request: Request, background_tasks: BackgroundTasks,
    db: Session = Depends(get_db), user: str = Depends(require_ingress_identity),
) -> Response:
    def error(status, message):
        return templates.TemplateResponse(request=request, name="stock_error.html",
                                          context={"message": message}, status_code=status)

    try:
        form = parse_qs((await request.body()).decode(), max_num_fields=4)
        raw, sig = form["ticket"][0].split(".")
        data = bytes.fromhex(raw)
        if not hmac.compare_digest(sig, hmac.digest(_KEY, data, "sha256").hex()):
            raise ValueError
        owner, pid, lid, kind, expected, issued = json.loads(data)
        if owner != user or time.time() - issued > 1800:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return error(403, "Formular ungültig oder abgelaufen. Bitte öffne den Bestand erneut.")

    action = form.get("action", [""])[0]
    value = form.get("quantity", [""])[0]
    if action == "delete":
        quantity = 0
    elif (action == "save" and value.isascii() and value.isdigit()
          and len(value) <= 9 and 1 <= int(value) <= MAX_QUANTITY):
        quantity = int(value)
    else:
        return error(400, "Bitte eine positive ganze Zahl eingeben oder Löschen bestätigen.")

    # BEGIN IMMEDIATE serializes this recheck and the following correction.
    product = build_summary_for_product(db, pid)
    group = "stkByLocation" if kind == "STK" else "contentByLocation"
    current = next((row["quantity"] for row in (product or {}).get(group, [])
                    if row["locationId"] == lid), None)
    if current != expected:
        return error(409, "Der Bestand hat sich inzwischen geändert. Bitte prüfe die aktuelle Menge.")
    if quantity != current:
        with change_set(db) as cs:
            correct_stock(db, cs, new_id(), new_id(), pid, lid, kind,
                          product["contentUnitLabel"] if kind == "CONTENT" else None,
                          quantity, None, int(time.time() * 1000), user, None, Source.WEB_UI.value)
        db.commit()
        background_tasks.add_task(bring_service.schedule_stock_change, pid, quantity > current)
    return RedirectResponse(ingress_url(request, "bestand") + "#p-" + pid, status_code=303)
