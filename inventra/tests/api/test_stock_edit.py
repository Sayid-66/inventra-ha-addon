import re
from sqlalchemy.orm import Session
from inventra_backend.db.base import get_engine
from inventra_backend.db.models import CorrectionEvent, ChangeLog
from tests.api.test_web_ui import INGRESS_HEADERS, _seed_stock_via_api

URL = "/bestand/korrektur"

def forms(client):
    page = client.get("/bestand", headers={**INGRESS_HEADERS, "X-Ingress-Path": "/ha"})
    assert 'action="/ha/bestand/korrektur"' in page.text
    return re.findall(r'name="ticket" value="([^"]+)"', page.text)

def test_stock_edit(ingress_client):
    _seed_stock_via_api()
    piece, content = forms(ingress_client)
    def submit(ticket, quantity, action="save"):
        return ingress_client.post(URL, headers=INGRESS_HEADERS, data=dict(ticket=ticket, quantity=quantity, action=action), follow_redirects=False)
    assert submit(piece, 0).status_code == 400
    assert submit(piece, -2).status_code == 400
    assert submit(piece+"a", 3).status_code == 403
    assert submit(piece, 3).status_code == 303
    assert submit(piece, 4).status_code == 409
    assert submit(content, 0, "delete").status_code == 303
    page = ingress_client.get("/bestand", headers=INGRESS_HEADERS).text
    assert "Keller: 3 STK" in page and "750 ml" not in page
    assert submit(forms(ingress_client)[0], 0, "delete").status_code == 303
    assert "Kein Produkt auf Lager" in ingress_client.get("/bestand", headers=INGRESS_HEADERS).text
    assert "Hafermilch" in ingress_client.get("/historie", headers=INGRESS_HEADERS).text
    with Session(get_engine()) as db:
        assert db.query(CorrectionEvent).count() == 3
        assert db.query(ChangeLog).filter_by(entity_type="CorrectionEvent").count() == 3

def test_stock_identity(ingress_client):
    assert ingress_client.post(URL).status_code == 401

def test_stock_private(api_client):
    assert api_client.post(URL, headers=INGRESS_HEADERS).status_code == 404
