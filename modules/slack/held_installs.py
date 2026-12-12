"""Slack bot tokens that no organization will hold: revoke them at Slack.

A bot token Weaves received but will not keep (a refused or unconfirmed install,
one whose confirmation expired) is still live at Slack until revoked. It is
revoked unless an installation of the same workspace holds it: Slack issues an
app one bot token per workspace, so the "new" token of a refused reinstall is
the live token of the organization that holds the workspace.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from contracts.v1 import OAuthAuthorizationState
from shared.request_context import reset_request_principal, set_request_identity

logger = logging.getLogger("product.slack")


def release_unbound_token(api: Any, store: Any, team_id: str, token: str) -> None:
    """Revoke ``token`` unless an installation of ``team_id`` holds it."""
    if not held_by_installation(store, team_id):
        revoke_quietly(api, token)


def revoke_quietly(api: Any, token: str | None) -> None:
    """Revoke at Slack; a failure is logged by kind, never with the token."""
    if token is None:
        return
    try:
        api.auth_revoke(token)
    except Exception as error:
        logger.warning("slack_revoke_failed kind=%s", type(error).__name__)


def held_by_installation(store: Any, team_id: str) -> bool:
    """Whether an installation of ``team_id`` still holds the app's bot token.

    When the lookup itself fails, the answer is yes: leaving a token unrevoked
    costs nothing that the holder does not already have, while revoking a held
    token disconnects a working organization.
    """
    try:
        return store.find_by_team(team_id) is not None
    except Exception as error:
        logger.warning("slack_holder_lookup_failed kind=%s", type(error).__name__)
        return True


@contextmanager
def as_installer(record: OAuthAuthorizationState) -> Iterator[None]:
    """Act in the installer's organization, where the held token and binding live."""
    token = set_request_identity(
        record.principal_id, record.org_id, record.workspace_id
    )
    try:
        yield
    finally:
        reset_request_principal(token)


def expired_hold_releaser(
    *, secrets: Any, store: Any, api: Any
) -> Callable[[OAuthAuthorizationState], None]:
    """A hook for OAuthStateService: revoke a held install that expired unconfirmed."""

    def release(record: OAuthAuthorizationState) -> None:
        if (
            record.provider != "slack_bot"
            or record.step != "install_confirmation"
            or not record.secret_ref
        ):
            return
        team_id = record.configuration.get("team_id")
        try:
            with as_installer(record):
                token = secrets.get(record.secret_ref)
        except Exception as error:
            logger.warning("slack_held_token_unreadable kind=%s", type(error).__name__)
            return
        if isinstance(team_id, str):
            release_unbound_token(api, store, team_id, token)
        logger.info("slack_install_hold_expired")

    return release
