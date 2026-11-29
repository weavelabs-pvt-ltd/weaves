"""OAuth tokens expire only when the provider says so.

Production, 29 Nov 2026: a Slack search connection stopped working an hour after it
was connected. Slack returned a user token with no ``expires_in`` and no refresh token
(no token rotation: the token does not expire); Weaves stored an invented one-hour
expiry, then refused the token as expired with nothing to refresh it. Every task using
that connection failed with "Slack credential could not be resolved".
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from clients.integrations.oauth import OAuthTokenResolver, token_expires_at

NOW = datetime(2026, 11, 29, 9, 0, tzinfo=UTC)


class _Store:
    def __init__(self, secret: str) -> None:
        self.secret = secret

    def get(self, secret_ref: str) -> str:
        return self.secret

    def replace(self, secret_ref: str, secret: str) -> None:
        self.secret = secret


def _no_network() -> httpx.Client:
    def respond(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request {request.url}")

    return httpx.Client(transport=httpx.MockTransport(respond))


@pytest.mark.parametrize("expires_in", [None, "3600", True, 0, -5])
def test_no_usable_expires_in_means_no_expiry(expires_in) -> None:
    assert token_expires_at(expires_in, now=NOW) is None


def test_a_provider_lifetime_is_kept() -> None:
    assert token_expires_at(43200, now=NOW) == (NOW + timedelta(hours=12)).isoformat()


def test_a_saved_token_with_an_invented_expiry_and_nothing_to_refresh_still_works() -> (
    None
):
    """Connections saved before the fix repair themselves: no data migration needed."""
    past = (datetime.now(UTC) - timedelta(hours=10)).isoformat()
    bundle = {
        "weaves_oauth": True,
        "provider": "slack",
        "access_token": "xoxp-fixture",
        "expires_at": past,
    }
    resolver = OAuthTokenResolver(_Store(json.dumps(bundle)), _no_network())

    assert resolver.resolve_for_plugin("secret:1", "slack") == "xoxp-fixture"


def test_an_expired_rotating_token_is_still_refreshed() -> None:
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    bundle = {
        "weaves_oauth": True,
        "provider": "slack",
        "access_token": "xoxe.old",
        "refresh_token": "xoxe-1-r",
        "expires_at": past,
    }
    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "ok": True,
                "access_token": "xoxe.new",
                "refresh_token": "xoxe-1-r2",
                "expires_in": 43200,
            },
        )

    store = _Store(json.dumps(bundle))
    resolver = OAuthTokenResolver(
        store, httpx.Client(transport=httpx.MockTransport(respond))
    )

    assert resolver.resolve_for_plugin("secret:1", "slack") == "xoxe.new"
    assert calls == ["https://slack.com/api/oauth.v2.access"]
    saved = json.loads(store.secret)
    assert saved["refresh_token"] == "xoxe-1-r2"
    assert datetime.fromisoformat(saved["expires_at"]) > datetime.now(UTC) + timedelta(
        hours=11
    )


def test_a_refresh_without_a_lifetime_stores_no_expiry() -> None:
    past = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    bundle = {
        "weaves_oauth": True,
        "provider": "slack",
        "access_token": "old",
        "refresh_token": "r",
        "expires_at": past,
    }

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "access_token": "new"})

    store = _Store(json.dumps(bundle))
    OAuthTokenResolver(
        store, httpx.Client(transport=httpx.MockTransport(respond))
    ).resolve_for_plugin("secret:1", "slack")

    assert "expires_at" not in json.loads(store.secret)
