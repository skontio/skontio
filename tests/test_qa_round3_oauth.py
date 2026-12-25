"""Third QA round: the whole OAuth flow for MCP – client registration, PKCE, redirects, audience, refresh, revocation.

Each test is an attack that must stay fended off.
"""

from __future__ import annotations

import datetime as dt
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import Client
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, Grant

from tests.test_mcp_consent import REDIRECT, claude  # noqa: F401
from tests.test_mcp_oauth import pkce_pair

RESOURCE = f"{settings.PUBLIC_URL}/mcp"


class Flow:
    """A client that walks through the flow; every parameter can be tampered with."""

    def __init__(self, app, user):
        self.app, self.user = app, user
        self.browser, self.api = Client(raise_request_exception=False), Client(raise_request_exception=False)
        self.browser.force_login(user)
        self.verifier, self.challenge = pkce_pair()

    def params(self, **changes):
        base = {
            "response_type": "code", "client_id": self.app.client_id, "redirect_uri": REDIRECT, "state": "s1",
            "scope": "catalog:read", "code_challenge": self.challenge, "code_challenge_method": "S256",
            "resource": RESOURCE,
        }  # fmt: skip
        return {k: v for k, v in (base | changes).items() if v is not None}

    def consent(self, **changes):
        return self.browser.post("/oauth/authorize/", self.params(**changes) | {"allow": "Authorize"})

    def code(self, **changes) -> str:
        return parse_qs(urlparse(self.consent(**changes)["Location"]).query)["code"][0]

    def redeem(self, code, **changes):
        base = {"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
                "client_id": self.app.client_id, "code_verifier": self.verifier, "resource": RESOURCE}  # fmt: skip
        return self.api.post("/oauth/token/", {k: v for k, v in (base | changes).items() if v is not None})

    def tokens(self, **changes) -> dict:
        response = self.redeem(self.code(**changes))
        assert response.status_code == 200, response.content
        return response.json()

    def refresh(self, token, **changes):
        base = {"grant_type": "refresh_token", "refresh_token": token, "client_id": self.app.client_id}
        return self.api.post("/oauth/token/", base | changes)

    def mcp(self, token, method="ping", **params) -> int:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return self.api.post("/mcp", body, content_type="application/json",
                             HTTP_AUTHORIZATION=f"Bearer {token}").status_code  # fmt: skip


@pytest.fixture
def flow(shop, claude):  # noqa: F811
    return Flow(claude, shop.user)


def other_app(user):
    return Application.objects.create(name="Fremd", user=user, client_type="public", redirect_uris=REDIRECT,
                                      authorization_grant_type="authorization-code")  # fmt: skip


class TestAuthorize:
    def test_the_normal_way_works(self, flow):
        assert flow.mcp(flow.tokens()["access_token"]) == 200

    @pytest.mark.parametrize(
        "uri",
        [
            "https://evil.example/cb",
            REDIRECT + "/../evil",
            REDIRECT + "?x=1",
            "https://claude.ai.evil.example/api/mcp/auth_callback",
            "https://claude.ai@evil.example/api/mcp/auth_callback",
            "http://claude.ai/api/mcp/auth_callback",
            "javascript:alert(1)",
        ],
    )
    def test_foreign_redirects_are_never_followed(self, flow, uri):
        response = flow.consent(redirect_uri=uri)
        assert response.status_code == 400 and "Location" not in response.headers

    def test_consent_needs_the_csrf_token(self, flow):
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(flow.user)
        assert strict.post("/oauth/authorize/", flow.params() | {"allow": "Authorize"}).status_code == 403

    def test_consent_page_cannot_be_framed(self, flow):
        response = flow.browser.get("/oauth/authorize/", flow.params())
        assert response["X-Frame-Options"] == "DENY"

    def test_refusal_issues_no_code(self, flow):
        response = flow.browser.post("/oauth/authorize/", flow.params())
        assert "error=access_denied" in response["Location"] and not Grant.objects.exists()

    def test_missing_challenge_is_refused(self, flow):
        flow.consent(code_challenge=None, code_challenge_method=None)
        assert not Grant.objects.exists()

    def test_plain_challenge_is_refused(self, flow):
        """OAuth 2.1 and the MCP spec want S256; with ``plain`` whoever reads the request owns the code."""
        flow.consent(code_challenge=flow.verifier, code_challenge_method="plain")
        assert not Grant.objects.exists()

    def test_implicit_and_password_grants_are_off(self, flow):
        assert "access_token" not in flow.consent(response_type="token").get("Location", "")
        response = flow.api.post("/oauth/token/", {"grant_type": "password", "username": "inhaber", "password": "x",
                                                   "client_id": flow.app.client_id})  # fmt: skip
        assert response.status_code in (400, 401)

    def test_unknown_scope_is_refused(self, flow):
        flow.consent(scope="catalog:read admin:all")
        assert not Grant.objects.exists()

    def test_client_cannot_skip_the_consent_page(self, flow):
        """The client itself writes this URL; a later request must still be shown to the person."""
        flow.tokens()
        response = flow.browser.get("/oauth/authorize/", flow.params(approval_prompt="auto"))
        assert response.status_code == 200 and "code=" not in response.get("Location", "")


class TestCode:
    def test_a_code_works_once(self, flow):
        code = flow.code()
        assert flow.redeem(code).status_code == 200
        assert flow.redeem(code).status_code == 400

    @pytest.mark.parametrize("changes", [
        {"code_verifier": "x" * 60}, {"code_verifier": None}, {"code_verifier": ""},
        {"redirect_uri": "https://evil.example/cb"}, {"client_id": "unbekannt"},
    ])  # fmt: skip
    def test_wrong_proof_gives_no_token(self, flow, changes):
        assert flow.redeem(flow.code(), **changes).status_code in (400, 401)
        assert not AccessToken.objects.exists()

    def test_code_of_another_client(self, flow):
        code = flow.code()
        assert flow.redeem(code, client_id=other_app(flow.user).client_id).status_code in (400, 401)

    def test_expired_code(self, flow):
        code = flow.code()
        Grant.objects.update(expires=timezone.now() - dt.timedelta(seconds=1))
        assert flow.redeem(code).status_code == 400

    def test_revoking_the_access_also_kills_a_pending_code(self, flow):
        code = flow.code()
        flow.browser.post(f"/einstellungen/ki-zugriff/{flow.app.pk}/widerrufen/")
        assert flow.redeem(code).status_code == 400


class TestAudience:
    @pytest.mark.parametrize("resource", [None, "https://evil.example/mcp", settings.PUBLIC_URL, f"{RESOURCE}/x"])
    def test_tokens_for_something_else_are_useless(self, flow, resource):
        response = flow.consent(resource=resource)
        code = parse_qs(urlparse(response.get("Location", "")).query).get("code")
        if code:
            answer = flow.redeem(code[0], resource=resource)
            if answer.status_code == 200:
                assert flow.mcp(answer.json()["access_token"]) == 401

    def test_audience_cannot_be_added_when_redeeming(self, flow):
        code = flow.code(resource="https://evil.example/mcp")
        answer = flow.redeem(code)
        assert answer.status_code == 400 or flow.mcp(answer.json()["access_token"]) == 401

    def test_audience_cannot_be_changed_when_refreshing(self, flow):
        code = flow.code(resource="https://evil.example/mcp")
        first = flow.redeem(code, resource="https://evil.example/mcp").json()
        answer = flow.refresh(first["refresh_token"], resource=RESOURCE)
        assert answer.status_code == 400 or flow.mcp(answer.json()["access_token"]) == 401


class TestRefreshAndRevocation:
    def test_rotation_ends_the_old_access(self, flow):
        first = flow.tokens()
        second = flow.refresh(first["refresh_token"]).json()
        assert flow.mcp(second["access_token"]) == 200
        assert flow.mcp(first["access_token"]) == 401

    def test_used_refresh_token_is_refused(self, flow):
        first = flow.tokens()
        flow.refresh(first["refresh_token"])
        assert flow.refresh(first["refresh_token"]).status_code == 400

    def test_reuse_of_a_refresh_token_ends_the_whole_family(self, flow):
        """A thief and the owner hold the same token: once it is used twice nobody may go on (OAuth 2.1, 4.3.1)."""
        stolen = flow.tokens()["refresh_token"]
        thief = flow.refresh(stolen).json()
        flow.refresh(stolen)  # the real client notices nothing but an error
        assert flow.mcp(thief["access_token"]) == 401
        assert flow.refresh(thief["refresh_token"]).status_code == 400

    def test_scope_cannot_grow(self, flow):
        first = flow.tokens()
        answer = flow.refresh(first["refresh_token"], scope="catalog:read drafts:write")
        assert answer.status_code == 400 or "drafts:write" not in answer.json()["scope"]

    def test_refresh_by_another_client(self, flow):
        first = flow.tokens()
        assert flow.refresh(first["refresh_token"], client_id=other_app(flow.user).client_id).status_code in (400, 401)

    def test_revocation_endpoint(self, flow):
        tokens = flow.tokens()
        data = {"token": tokens["refresh_token"], "client_id": flow.app.client_id}
        assert flow.api.post("/oauth/revoke_token/", data).status_code == 200
        assert flow.refresh(tokens["refresh_token"]).status_code == 400
        assert flow.mcp(tokens["access_token"]) == 401

    def test_other_client_cannot_revoke(self, flow):
        tokens = flow.tokens()
        flow.api.post(
            "/oauth/revoke_token/", {"token": tokens["access_token"], "client_id": other_app(flow.user).client_id}
        )
        assert flow.mcp(tokens["access_token"]) == 200

    def test_revoking_in_the_settings_ends_everything(self, flow):
        tokens = flow.tokens()
        flow.browser.post(f"/einstellungen/ki-zugriff/{flow.app.pk}/widerrufen/")
        assert flow.mcp(tokens["access_token"]) == 401
        assert flow.refresh(tokens["refresh_token"]).status_code == 400

    @pytest.mark.parametrize("change", [{"is_active": False}, {"is_staff": False}])
    def test_blocked_user_loses_access(self, flow, change):
        tokens = flow.tokens()
        type(flow.user).objects.filter(pk=flow.user.pk).update(**change)
        assert flow.mcp(tokens["access_token"]) != 200
        renewed = flow.refresh(tokens["refresh_token"])
        assert renewed.status_code != 200 or flow.mcp(renewed.json()["access_token"]) != 200

    def test_rate_limit_is_not_reset_by_refreshing(self, flow, settings):
        settings.MCP_RATE_LIMIT_PER_MINUTE = 3
        tokens = flow.tokens()
        assert [flow.mcp(tokens["access_token"]) for _ in range(4)][-1] == 429
        assert flow.mcp(flow.refresh(tokens["refresh_token"]).json()["access_token"]) == 429

    def test_scopes_limit_the_tools(self, flow):
        token = flow.tokens()["access_token"]
        arguments = {"customer_number": "K-00001", "name": "Gekapert"}
        assert flow.mcp(token, "tools/call", name="customer_update", arguments=arguments) == 403


class TestRegistration:
    def test_no_dynamic_registration(self, flow):
        body = {"redirect_uris": ["https://evil.example/cb"], "client_name": "Claude"}
        for path in ("/oauth/register/", "/oauth/register", "/register"):
            assert flow.api.post(path, body, content_type="application/json").status_code in (403, 404, 405)
        assert Application.objects.count() == 1

    @pytest.mark.parametrize("client_id", [
        "https://evil.example/client.json", "https://claude.ai.evil.example/c.json", "http://claude.ai/c.json",
        "https://claude.ai@evil.example/c.json", "https://127.0.0.1/c.json", "https://evil.example/#claude.ai",
    ])  # fmt: skip
    def test_metadata_documents_only_from_allowed_hosts(self, flow, client_id, monkeypatch):
        import socket

        def no_network(*args, **kwargs):
            raise AssertionError("tried to reach the network")

        monkeypatch.setattr(socket, "create_connection", no_network)
        monkeypatch.setattr(socket, "getaddrinfo", no_network)
        response = flow.browser.get("/oauth/authorize/", flow.params(client_id=client_id))
        assert response.status_code == 400 and Application.objects.count() == 1

    @pytest.mark.parametrize("uri", ["http://127.0.0.1.evil.example/cb", "http://localhost.evil.example/cb",
                                     "http://localhost@evil.example/cb"])  # fmt: skip
    def test_command_refuses_hosts_that_only_look_local(self, shop, uri):
        with pytest.raises(CommandError):
            call_command("mcp_client", "--name", "X", "--redirect-uri", uri)

    @pytest.mark.parametrize("header", ["", "Bearer", "Bearer  ", "Basic eDp5", "Bearer skt_x", "Bearer " + "ä" * 9])
    def test_garbage_in_the_header(self, flow, header):
        response = flow.api.post("/mcp", {}, content_type="application/json", HTTP_AUTHORIZATION=header)
        assert response.status_code == 401

    def test_session_cookie_is_not_enough(self, flow):
        assert flow.browser.post("/mcp", {}, content_type="application/json").status_code == 401

    def test_token_in_the_url_is_not_accepted(self, flow):
        token = flow.tokens()["access_token"]
        assert flow.api.post(f"/mcp?access_token={token}", {}, content_type="application/json").status_code == 401

    def test_unknown_token(self, flow):
        assert flow.mcp(secrets.token_urlsafe()) == 401
