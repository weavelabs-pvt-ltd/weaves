"""Connecting GitHub offers only the repositories the connecting person can read.

GitHub lists an installation under ``/user/installations`` for anyone who can
read even one of its repositories. Weaves used to list the installation's
repositories with the app's own token, so an outside collaborator on one public
repository of Company X could connect X's installation to their own Weaves
organization and pick every private repository in it.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from apps.api.app import create_app
from apps.runtime_wiring import compose_platform_runtime
from tests.support.organizations import onboard

INSTALLATION_ID = "4242"
USER_TOKEN = "user-to-server-token"


class FakeGitHub:
    """Answer the GitHub calls of the connect flow; refuse anything else."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.repositories_status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": USER_TOKEN})
        assert request.headers["Authorization"] == f"Bearer {USER_TOKEN}", path
        if path == "/user/installations":
            return httpx.Response(
                200,
                json={
                    "installations": [
                        {"id": int(INSTALLATION_ID), "account": {"login": "company-x"}}
                    ]
                },
            )
        if path == f"/user/installations/{INSTALLATION_ID}/repositories":
            return httpx.Response(
                self.repositories_status,
                json={"repositories": [{"full_name": "company-x/public-docs"}]},
            )
        return httpx.Response(
            599, json={"unexpected": path}
        )  # the app's own view must never be asked for


@pytest.fixture
def flow(monkeypatch) -> Iterator[tuple[TestClient, dict[str, str], FakeGitHub]]:
    for name, value in {
        "WEAVES_GITHUB_APP_ID": "123",
        "WEAVES_GITHUB_APP_SLUG": "weaves-test",
        "WEAVES_GITHUB_APP_CLIENT_ID": "client-id",
        "WEAVES_GITHUB_APP_CLIENT_SECRET": "client-secret",
        "WEAVES_GITHUB_APP_PRIVATE_KEY": "test-key",
        "WEAVES_PUBLIC_API_BASE_URL": "https://api.example.test",
    }.items():
        monkeypatch.setenv(name, value)
    github = FakeGitHub()
    runtime = compose_platform_runtime(
        http_client=httpx.Client(transport=httpx.MockTransport(github)),
        store=None,
        seed_local_defaults=False,
    )
    try:
        with TestClient(create_app(runtime)) as client:
            body = onboard(
                client,
                name="Mallory Org",
                owner_email="mallory@mallory.test",
                owner_display_name="Mallory",
            )
            headers = {
                "Authorization": f"Bearer {body['access_token']}",
                "X-Workspace-ID": body["workspace"]["id"],
            }
            yield client, headers, github
    finally:
        runtime.close()


def _query(url: str, name: str) -> str:
    return parse_qs(urlparse(url).query)[name][0]


def _connect(client: TestClient, headers: dict[str, str]) -> tuple[str, dict[str, Any]]:
    """Run the connect flow; return the setup id and the repositories offered."""
    started = client.post(
        "/api/v0/oauth/github/start",
        headers=headers,
        json={"display_name": "Company X"},
    )
    assert started.status_code == 200, started.text
    state = _query(started.json()["authorization_url"], "state")
    authorized = client.get(
        "/api/v0/oauth/github/callback",
        params={"code": "code", "state": state},
        follow_redirects=False,
    )
    install_state = _query(authorized.headers["location"], "state")
    installed = client.get(
        "/api/v0/oauth/github/installation",
        params={"installation_id": INSTALLATION_ID, "state": install_state},
        follow_redirects=False,
    )
    location = installed.headers["location"]
    assert "connector_setup=" in location, location
    setup_id = _query(location, "connector_setup")
    setup = client.get(f"/api/v0/oauth/setup/{setup_id}", headers=headers)
    assert setup.status_code == 200, setup.text
    return setup_id, dict(setup.json())


def test_only_repositories_the_user_can_read_are_offered(flow) -> None:
    client, headers, _github = flow

    _setup_id, setup = _connect(client, headers)

    assert [item["full_name"] for item in setup["resources"]] == [
        "company-x/public-docs"
    ]


def test_the_app_installation_token_is_never_minted_for_discovery(flow) -> None:
    client, headers, github = flow

    _connect(client, headers)

    paths = [request.url.path for request in github.requests]
    assert not any("access_tokens" in path for path in paths), paths
    assert "/installation/repositories" not in paths


def test_a_repository_outside_the_offer_cannot_be_saved(flow) -> None:
    client, headers, _github = flow
    setup_id, _setup = _connect(client, headers)

    saved = client.post(
        f"/api/v0/oauth/setup/{setup_id}/complete",
        headers=headers,
        content=json.dumps({"resources": ["company-x/private-payroll"]}),
    )

    assert saved.status_code == 422


def test_a_refused_repository_listing_logs_githubs_status(flow, caplog) -> None:
    """The new user-token request must be diagnosable when GitHub refuses it."""
    client, headers, github = flow
    github.repositories_status = 403
    started = client.post(
        "/api/v0/oauth/github/start",
        headers=headers,
        json={"display_name": "Company X"},
    )
    authorized = client.get(
        "/api/v0/oauth/github/callback",
        params={
            "code": "code",
            "state": _query(started.json()["authorization_url"], "state"),
        },
        follow_redirects=False,
    )

    with caplog.at_level(
        logging.WARNING, logger="modules.integrations.http.oauth_github"
    ):
        installed = client.get(
            "/api/v0/oauth/github/installation",
            params={
                "installation_id": INSTALLATION_ID,
                "state": _query(authorized.headers["location"], "state"),
            },
            follow_redirects=False,
        )

    assert "connector_error=resource_discovery" in installed.headers["location"]
    assert any("status=403" in record.getMessage() for record in caplog.records)
