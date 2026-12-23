"""Without suppliers the address book shows customers only."""

from __future__ import annotations

from skontio.crm.models import Customer


def test_supplier_controls_appear_with_the_first_supplier(shop, client):
    client.force_login(shop.user)
    page = client.get("/kunden/").content.decode()
    assert "<h1>Kunden</h1>" in page and "Neuer Lieferant" not in page
    shop.org.role = Customer.Role.BOTH
    shop.org.save()
    page = client.get("/kunden/").content.decode()
    assert "<h1>Kontakte</h1>" in page and "Neuer Lieferant" in page
