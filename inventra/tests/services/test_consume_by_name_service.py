from datetime import datetime

import pytest

from inventra_backend.db.models import Product
from inventra_backend.errors import AmbiguousProductNameError, ProductNameNotFoundError
from inventra_backend.services.consume_by_name_service import _resolve_product


@pytest.mark.parametrize("name,spoken", [
    ("Milch", "  MILCH  "),
    ("H-Milch 1,5%", "milch"),
    ("Bio Frische Milch", "milch bio"),
    ("Frische Tomaten", "Tomate"),
    ("Frische Tomate", "Tomaten"),
    ("Bio Kartoffeln", "Kartoffel"),
    ("Bio Mangos", "Mango"),
    ("Bio Birne", "Birnen"),
    ("Käse groß", "  KAESE   GROSS! "),
    ("Müsli mit Öl", "muesli mit oel"),
])
def test_resolve_product_tolerant_single_match(db_session, name, spoken):
    product = Product(id="match", name=name)
    db_session.add(product)
    db_session.flush()
    assert _resolve_product(db_session, spoken) is product


def test_exact_match_precedes_tolerant_candidates(db_session):
    exact = Product(id="exact", name="Milch")
    db_session.add_all([exact, Product(id="other", name="H-Milch")])
    db_session.flush()
    assert _resolve_product(db_session, " MILCH ") is exact


def test_normalized_match_precedes_token_subset(db_session):
    normalized = Product(id="normalized", name="H-Milch")
    db_session.add_all([normalized, Product(id="other", name="Bio H Milch")])
    db_session.flush()
    assert _resolve_product(db_session, "H Milch!") is normalized


@pytest.mark.parametrize("names,spoken", [
    (["Milch", " MILCH "], "milch"),
    (["Käse", "Kaese"], "kaese!"),
    (["H-Milch", "Bio Milch"], "milch"),
    (["Bio Tomaten", "Frische Tomate"], "Tomate"),
])
def test_multiple_candidates_are_never_guessed(db_session, names, spoken):
    products = [Product(id=str(index), name=name) for index, name in enumerate(names)]
    db_session.add_all(products)
    db_session.flush()
    with pytest.raises(AmbiguousProductNameError) as error:
        _resolve_product(db_session, spoken)
    assert error.value.product_name == spoken
    assert sorted(error.value.candidates, key=lambda item: item["id"]) == [
        {"id": product.id, "name": product.name} for product in products
    ]


@pytest.mark.parametrize("spoken", ["reis", "preis", "mil", "!!!", "", "Nichtvorhanden"])
def test_no_substring_prefix_or_empty_match(db_session, spoken):
    db_session.add(Product(id="other", name="Preisgekrönter Kaffee H-Milch"))
    db_session.flush()
    with pytest.raises(ProductNameNotFoundError) as error:
        _resolve_product(db_session, spoken)
    assert error.value.product_name == spoken


@pytest.mark.parametrize("spoken", ["Milch", "MILCH!", "bio"])
def test_deleted_products_are_ignored(db_session, spoken):
    db_session.add(Product(id="deleted", name="Milch" if spoken != "bio" else "Bio Milch",
                           deleted_at=datetime.utcnow()))
    db_session.flush()
    with pytest.raises(ProductNameNotFoundError):
        _resolve_product(db_session, spoken)


def test_deleted_tolerant_candidate_does_not_make_active_match_ambiguous(db_session):
    active = Product(id="active", name="H-Milch")
    db_session.add_all([active, Product(id="deleted", name="Bio Milch", deleted_at=datetime.utcnow())])
    db_session.flush()
    assert _resolve_product(db_session, "milch") is active
