"""Fourth QA round, login limiter and OAuth: gaps and regressions of the fixes in 736521f..bdd5062.

Each test must stay green.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError

from tests.test_mcp_consent import claude  # noqa: F401
from tests.test_qa_round3_oauth import flow  # noqa: F401

LOGIN = "/auth/local/"


@pytest.fixture
def owner(db, django_user_model, settings):
    settings.LOCAL_LOGIN_REQUIRE_2FA = False
    return django_user_model.objects.create_user("inhaber", password="richtig-1234")


def attempt(client, username="inhaber", password="falsch", ip="192.168.1.50"):
    return client.post(LOGIN, {"username": username, "password": password}, REMOTE_ADDR=ip)


class TestLimiter:
    def test_ten_wrong_ones_then_locked(self, client, owner):
        assert [attempt(client).status_code for _ in range(11)] == [200] * 10 + [429]
        assert attempt(client, password="richtig-1234").status_code == 429

    def test_nine_wrong_ones_then_right(self, client, owner):
        for _ in range(9):
            attempt(client)
        assert attempt(client, password="richtig-1234").status_code == 302

    def test_many_successful_logins_never_lock(self, client, owner):
        assert {attempt(client, password="richtig-1234").status_code for _ in range(15)} == {302}

    def test_waiting_owner_does_not_lock_the_own_address(self, client, owner, django_user_model):
        django_user_model.objects.create_user("zweite", password="richtig-5678")
        for _ in range(10):
            attempt(client, ip="192.168.1.66")  # somebody else locks the name
        for _ in range(10):
            attempt(client, password="richtig-1234")  # the owner, right password, own address
        assert attempt(client, "zweite", "richtig-5678").status_code == 302

    def test_locked_address_does_not_fill_the_cache(self, client, owner, settings):
        for _ in range(11):
            attempt(client)
        folder = Path(settings.CACHES["default"]["LOCATION"])
        before = len(list(folder.glob("*.djcache")))
        for number in range(20):
            assert attempt(client, f"x{number}").status_code == 429
        assert len(list(folder.glob("*.djcache"))) == before

    def test_locked_address_cannot_free_itself(self, client, owner, settings):
        location = settings.CACHES["default"]["LOCATION"]
        settings.CACHES = {"default": {"BACKEND": "skontio.core.cache.CounterFileCache", "LOCATION": location,
                                       "OPTIONS": {"MAX_ENTRIES": 30}}}  # fmt: skip
        for _ in range(11):
            attempt(client)
        assert {attempt(client, f"x{number}").status_code for number in range(400)} == {429}

    def test_other_spelling_of_the_name_shares_the_counter(self, client, owner):
        for number in range(10):
            attempt(client, ip=f"192.168.1.{number}")
        assert attempt(client, "ｉnhaber", "richtig-1234").status_code == 429

    def test_expired_counter_starts_again(self):
        cache.set("k", 5, timeout=-1)
        with pytest.raises(ValueError):
            cache.incr("k")
        assert cache.add("k", 0, timeout=60) and cache.incr("k") == 1


class TestOAuth:
    def test_long_chain_of_refreshes(self, flow):  # noqa: F811
        tokens = flow.tokens()
        for _ in range(5):
            tokens = flow.refresh(tokens["refresh_token"]).json()
        assert flow.mcp(tokens["access_token"]) == 200

    def test_redirect_without_a_host(self, shop):
        with pytest.raises(CommandError):
            call_command("mcp_client", "--name", "X", "--redirect-uri", "https:evil")
