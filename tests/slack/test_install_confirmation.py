"""A Slack install binds only when its own installer confirms it from the app.

The callback lands on the API host, where the browser holds no Weaves session.
It used to bind the workspace on the spot, so an admin of one organization could
send their install link to another workspace's admin and capture that workspace
when they approved it. The callback now holds the install; only the admin who
started it can confirm it, from their signed-in session.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx

from tests.slack.support import CALLBACK, CONFIRM, START, World


def _held(world: World, code: str = "code-1") -> str:
    """Start as alpha's admin, let Slack call back, and return the held setup id."""
    started = world.client.get(START, headers=world.alpha.headers)
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    callback = world.client.get(
        CALLBACK, params={"code": code, "state": state}, follow_redirects=False
    )
    query = parse_qs(urlsplit(callback.headers["location"]).query)
    assert query["slack_install"] == ["confirm"]
    return query["slack_setup"][0]


def _confirm(world: World, setup_id: str, headers: dict[str, str]) -> httpx.Response:
    return world.client.post(CONFIRM, json={"setup_id": setup_id}, headers=headers)


def test_the_callback_alone_binds_nothing(world: World) -> None:
    _held(world)

    assert world.runtime.slack_store.find_by_team("T0ACME001") is None
    assert world.status()["installations"] == []


def test_another_organizations_admin_cannot_capture_the_install(world: World) -> None:
    setup_id = _held(world)

    refused = _confirm(world, setup_id, world.beta.headers)

    assert refused.json() == {
        "slack_install": "failed",
        "slack_error": "started_elsewhere",
    }
    assert world.runtime.slack_store.find_by_team("T0ACME001") is None
    assert world.status(world.beta)["installations"] == []
    assert world.api.methods() == ["oauth.v2.access", "auth.revoke"]


def test_a_refused_confirmation_spends_the_setup(world: World) -> None:
    setup_id = _held(world)
    _confirm(world, setup_id, world.beta.headers)

    late = _confirm(world, setup_id, world.alpha.headers)

    assert late.json() == {"slack_install": "failed", "slack_error": "invalid_state"}
    assert world.status()["installations"] == []


def test_the_installer_confirms_once(world: World) -> None:
    setup_id = _held(world)

    first = _confirm(world, setup_id, world.alpha.headers)
    replay = _confirm(world, setup_id, world.alpha.headers)

    assert first.json() == {"slack_install": "ok"}
    assert replay.json() == {"slack_install": "failed", "slack_error": "invalid_state"}
    holder = world.runtime.slack_store.find_by_team("T0ACME001")
    assert holder is not None and holder.org_id == world.alpha.org_id
    assert world.api.methods() == ["oauth.v2.access"]


def test_confirming_needs_a_signed_in_session(world: World) -> None:
    setup_id = _held(world)

    anonymous = world.client.post(CONFIRM, json={"setup_id": setup_id})

    assert anonymous.status_code in {401, 403}
    assert world.runtime.slack_store.find_by_team("T0ACME001") is None
