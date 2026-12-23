"""Suppliers can be hidden; the default keeps the address book as it was."""

from __future__ import annotations


def test_suppliers_are_shown_until_switched_off(shop, client):
    client.force_login(shop.user)
    assert "Neuer Lieferant" in client.get("/kunden/").content.decode()
    client.post("/einstellungen/oberflaeche/", {"ui_theme": "standard", "kontakte": "1"})
    page = client.get("/kunden/").content.decode()
    assert "<h1>Kunden</h1>" in page and "Neuer Lieferant" not in page
    client.post("/einstellungen/oberflaeche/", {"ui_theme": "standard"})  # form without the box: unchanged
    shop.company.refresh_from_db()
    assert shop.company.show_suppliers is False
