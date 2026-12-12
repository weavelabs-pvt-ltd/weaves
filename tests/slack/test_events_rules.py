"""Org state and lifecycle events: what is stored, dropped or ends the install."""

from __future__ import annotations

import pytest

from tests.slack.support import (
    World,
    forbid_database,
    lifecycle_event,
    mention,
    running_world,
)


@pytest.fixture
def installed(world: World) -> World:
    world.install()
    world.api.calls.clear()
    return world


def _inbox(world: World) -> list:
    return world.runtime.slack_store.list_events()


def test_a_suspended_or_quarantined_organization_stores_no_text(
    installed: World,
) -> None:
    installed.runtime.organization_lifecycle_service.suspend(
        installed.alpha.org_id, "ops@weaves.test", "quarantine for test"
    )
    assert installed.deliver(mention()).status_code == 200
    (row,) = _inbox(installed)
    assert (row.state, row.drop_reason, row.text) == (
        "dropped",
        "org_unavailable",
        None,
    )
    assert installed.api.calls == []  # no acknowledgement either


def test_a_dropped_event_is_still_deduplicated(installed: World) -> None:
    installed.runtime.organization_lifecycle_service.suspend(
        installed.alpha.org_id, "ops@weaves.test", "pause"
    )
    installed.deliver(mention())
    installed.runtime.organization_lifecycle_service.resume(
        installed.alpha.org_id, "ops@weaves.test", "resume"
    )
    installed.deliver(mention(), extra={"x-slack-retry-num": "1"})
    assert [r.state for r in _inbox(installed)] == ["dropped"]  # not revived


def test_an_organization_resumed_later_accepts_new_events(installed: World) -> None:
    lifecycle = installed.runtime.organization_lifecycle_service
    lifecycle.suspend(installed.alpha.org_id, "ops@weaves.test", "pause")
    lifecycle.resume(installed.alpha.org_id, "ops@weaves.test", "resume")
    installed.deliver(mention())
    assert [r.state for r in _inbox(installed)] == ["pending"]


def test_paused_platform_admissions_drop_the_event(
    installed: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    controls = installed.runtime.platform_controls
    snapshot = controls.snapshot()
    monkeypatch.setattr(
        controls,
        "snapshot",
        lambda: type(snapshot)(**{**vars(snapshot), "admissions_paused": True}),
    )
    assert installed.deliver(mention()).status_code == 200
    (row,) = _inbox(installed)
    assert (row.state, row.drop_reason, row.text) == (
        "dropped",
        "platform_paused",
        None,
    )


def test_a_suspended_installation_drops_the_event(installed: World) -> None:
    store = installed.runtime.slack_store
    (view,) = installed.status()["installations"]
    from datetime import UTC, datetime

    from shared.request_context import reset_request_principal, set_request_identity

    token = set_request_identity(
        "p", installed.alpha.org_id, installed.alpha.workspace_id
    )
    try:
        store.set_status(view["installation_id"], "suspended", datetime.now(UTC))
    finally:
        reset_request_principal(token)
    installed.deliver(mention())
    (row,) = _inbox(installed)
    assert (row.state, row.drop_reason) == ("dropped", "installation_suspended")


def test_the_kill_switch_acks_and_drops_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with running_world(monkeypatch) as live:
        live.install()
    with running_world(monkeypatch, WEAVES_SLACK_ENABLED="false") as dark:
        forbid_database(dark, monkeypatch)  # not even a lookup
        response = dark.deliver(mention())
        assert response.status_code == 200
        assert _inbox(dark) == [] and dark.api.calls == []
        challenge = dark.deliver({"type": "url_verification", "challenge": "kept"})
        assert challenge.json() == {"challenge": "kept"}  # the URL still verifies


def test_app_uninstalled_ends_the_installation_and_deletes_the_token(
    installed: World,
) -> None:
    assert installed.deliver(lifecycle_event("app_uninstalled")).status_code == 200
    (view,) = installed.status()["installations"]
    assert view["status"] == "uninstalled"
    assert installed.runtime.slack_store.find_by_team("T0ACME001") is None
    actions = [
        e.action
        for e in installed.runtime.audit_events.list_scoped(installed.alpha.org_id)
        if e.action.startswith("slack.installation")
    ]
    assert actions[-1] == "slack.installation.uninstalled"
    # Dispatch has stopped, the repeat is harmless and nothing was sent to Slack.
    assert installed.deliver(lifecycle_event("app_uninstalled")).status_code == 200
    assert installed.deliver(mention()).status_code == 200
    assert _inbox(installed) == [] and installed.api.calls == []


def test_a_bot_token_revocation_marks_the_installation_revoked(
    installed: World,
) -> None:
    event = lifecycle_event(
        "tokens_revoked", tokens={"oauth": [], "bot": ["U0BOT0001"]}
    )
    assert installed.deliver(event).status_code == 200
    (view,) = installed.status()["installations"]
    assert (view["status"], view["needs_reinstall"]) == ("revoked", True)
    assert installed.api.calls == []


def _stamped(event: dict, seconds_from_install: int, world: World) -> dict:
    holder = world.runtime.slack_store.find_by_team("T0ACME001")
    assert holder is not None
    stamp = int(holder.installed_at.timestamp()) + seconds_from_install
    return {**event, "event_time": stamp}


@pytest.mark.parametrize("kind", ["tokens_revoked", "app_uninstalled"])
def test_a_lifecycle_event_from_before_the_install_is_ignored(
    installed: World, kind: str
) -> None:
    # Slack retried the notice of an earlier installation after the reinstall.
    event = _stamped(
        lifecycle_event(kind, tokens={"bot": ["U0BOT0001"]}), -60, installed
    )
    assert installed.deliver(event).status_code == 200
    (view,) = installed.status()["installations"]
    assert (view["status"], view["needs_reinstall"]) == ("active", False)


def test_a_lifecycle_event_after_the_install_still_ends_it(installed: World) -> None:
    event = _stamped(
        lifecycle_event("tokens_revoked", tokens={"bot": ["U0BOT0001"]}), 5, installed
    )
    assert installed.deliver(event).status_code == 200
    assert installed.status()["installations"][0]["status"] == "revoked"


def test_revoking_only_user_tokens_leaves_the_bot_alone(installed: World) -> None:
    event = lifecycle_event(
        "tokens_revoked", tokens={"oauth": ["U0ADMIN01"], "bot": []}
    )
    assert installed.deliver(event).status_code == 200
    assert installed.status()["installations"][0]["status"] == "active"


def test_a_revoked_workspace_can_be_reinstalled_in_place(installed: World) -> None:
    event = lifecycle_event("tokens_revoked", tokens={"bot": ["U0BOT0001"]})
    installed.deliver(event)
    before = installed.status()["installations"][0]["installation_id"]
    installed.install(code="code-9")
    (view,) = installed.status()["installations"]
    assert (view["installation_id"], view["status"]) == (before, "active")


def test_a_lifecycle_event_for_an_unknown_team_changes_nothing(
    installed: World,
) -> None:
    event = lifecycle_event("app_uninstalled", team="T0STRANGER")
    assert installed.deliver(event).status_code == 200
    assert installed.status()["installations"][0]["status"] == "active"


def _shared_channel_mention(**sender: str) -> dict:
    payload = mention(event_id="Ev0SHARED1")
    payload["event"].update(sender)
    return payload


@pytest.mark.parametrize(
    "sender",
    [
        {"user_team": "T0OTHERCO"},
        {"source_team": "T0OTHERCO"},
        {"user_team": "T0ACME001", "source_team": "T0OTHERCO"},
        {"user_team": "T0OTHERCO", "source_team": "T0ACME001"},
    ],
    ids=["user_team", "source_team", "source_elsewhere", "user_elsewhere"],
)
def test_a_user_from_another_company_is_not_answered(
    installed: World, sender: dict[str, str]
) -> None:
    """Slack Connect: an outside user in a shared channel must not reach the tools."""
    assert installed.deliver(_shared_channel_mention(**sender)).status_code == 200

    (row,) = _inbox(installed)
    assert (row.state, row.drop_reason, row.text) == ("dropped", "external_user", None)
    assert installed.api.calls == []


def test_the_installing_workspaces_own_users_in_a_shared_channel_are_answered(
    installed: World,
) -> None:
    installed.deliver(
        _shared_channel_mention(user_team="T0ACME001", source_team="T0ACME001")
    )

    assert [r.state for r in _inbox(installed)] == ["pending"]
