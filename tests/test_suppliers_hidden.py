"""Suppliers can be hidden; the default keeps the address book as it was."""

from __future__ import annotations

from django.contrib.auth import get_user_model


def test_suppliers_are_shown_until_switched_off(shop, client):
    client.force_login(shop.user)
    assert "Neuer Lieferant" in client.get("/kunden/").content.decode()
    client.post("/einstellungen/oberflaeche/", {"ui_theme": "standard", "kontakte": "1"})
    page = client.get("/kunden/").content.decode()
    assert "<h1>Kunden</h1>" in page and "Neuer Lieferant" not in page
    client.post("/einstellungen/oberflaeche/", {"ui_theme": "standard"})  # form without the box: unchanged
    shop.company.refresh_from_db()
    assert shop.company.show_suppliers is False


def test_only_admins_change_it_and_unknown_looks_are_refused(shop, client):
    client.force_login(get_user_model().objects.create_user("mitarbeit"))
    assert client.post("/einstellungen/oberflaeche/", {"ui_theme": "standard", "kontakte": "1"}).status_code == 403
    client.force_login(shop.user)
    client.post("/einstellungen/oberflaeche/", {"ui_theme": "bunt", "kontakte": "1"})
    shop.company.refresh_from_db()
    assert shop.company.show_suppliers is True and shop.company.ui_theme == "standard"
