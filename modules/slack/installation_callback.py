"""The Slack bot install callback: exchange the code, store the token, bind the team.

Every failure is a stable reason code on the redirect back into the app; no
Slack text, token or code is ever logged or echoed. A token Slack issued for an
install we then refuse is revoked on the spot (best effort), unless an
installation of the same workspace still holds it: Slack issues an app one bot
token per workspace (token rotation is off), so the "new" token of a refused
reinstall is the live token of the organization that holds the workspace, and
revoking it would cut that organization's bot off.

The callback lands on the API host, where the browser that started the install
holds no Weaves session, so it does not bind the workspace itself. It holds the
token under a one-time confirmation and sends the browser back to the app, which
confirms from its signed-in session. Only the admin who started the install can
confirm it; an install link sent to someone else ends with its token revoked.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from typing import Any
from urllib.parse import urlencode

from application.ports.slack import SlackInstallation
from clients.slack.errors import SlackApiError
from contracts.v1 import OAuthAuthorizationState, Permission
from modules.slack.installation_payload import (
    BotInstall,
    InstallRefused,
    parse_install,
    token_of,
)
from modules.slack.installation_service import SECRET_PURPOSE, SlackInstallationService
from shared.clock import new_id
from shared.request_context import (
    effective_org_id,
    effective_principal_id,
    reset_request_principal,
    set_request_identity,
    system_scope,
)

logger = logging.getLogger("product.slack")
PENDING_SECRET_PURPOSE = "slack_bot_token_pending"


def _outcome(ok: bool, reason: str | None) -> dict[str, str]:
    outcome = {"slack_install": "ok" if ok else "failed"}
    if reason:
        outcome["slack_error"] = reason
    return outcome


def _redirect(service: SlackInstallationService, outcome: dict[str, str]) -> str:
    return f"{service.settings.frontend}/?{urlencode(outcome)}#connections"


def _consume(service: SlackInstallationService, state: str) -> OAuthAuthorizationState:
    with system_scope("oauth"):
        return service.state_service.consume_state(state, "slack_bot")


def complete_install(
    service: SlackInstallationService, code: str | None, state: str, error: str | None
) -> str:
    """Finish an install; returns the redirect URL (success or a reason code)."""
    try:
        record = _consume(service, state)
    except ValueError:
        return _redirect(service, _outcome(False, "invalid_state"))
    if error or not code or not service.settings.install_available:
        return _redirect(service, _outcome(False, "authorization_denied"))
    try:
        service.state_service.authorize_state_principal(record)
        service.credentials.authorize_organization(
            record.principal_id, Permission.ORGANIZATIONS_ADMIN
        )
    except PermissionError:
        return _redirect(service, _outcome(False, "not_permitted"))
    try:
        payload = _exchange(service, code)
    except SlackApiError:
        return _redirect(service, _outcome(False, "token_exchange"))
    try:
        install = parse_install(payload)
    except InstallRefused as refused:
        _revoke_quietly(service, token_of(payload))
        return _redirect(service, _outcome(False, refused.reason))
    return _redirect(service, _hold_for_confirmation(service, install))


def _hold_for_confirmation(
    service: SlackInstallationService, install: BotInstall
) -> dict[str, str]:
    """Keep the token for ten minutes, until the installer confirms in the app."""
    ref: str | None = None
    try:
        ref = service.secrets.put(
            install.access_token,
            purpose=PENDING_SECRET_PURPOSE,
            owner_ref=install.team_id,
        )
        pending = service.state_service.create_state(
            "slack_bot",
            _install_fields(install),
            step="install_confirmation",
            secret_ref=ref,
        )
    except Exception as error:
        logger.error("slack_install_hold_failed kind=%s", type(error).__name__)
        if ref is not None:
            service.secrets.delete(ref)
        _release_unbound_token(service, install)
        return _outcome(False, "storage_failed")
    return {"slack_install": "confirm", "slack_setup": pending.oauth_state_id}


def confirm_install(service: SlackInstallationService, setup_id: str) -> dict[str, str]:
    """Bind a held install for its own installer; anyone else ends it."""
    principal = service.credentials.authenticate_principal(
        effective_principal_id("local-developer")
    )
    org_id = effective_org_id()
    try:
        with system_scope("oauth"):
            record = service.state_service.consume_state(
                setup_id, "slack_bot", "install_confirmation"
            )
    except ValueError:
        return _outcome(False, "invalid_state")
    with _as_installer(record):
        install = _take_held_install(service, record)
        if install is None:
            return _outcome(False, "storage_failed")
        if record.principal_id != principal or record.org_id != org_id:
            logger.warning(
                "slack_install_confirmation_refused reason=started_elsewhere"
            )
            _release_unbound_token(service, install)
            return _outcome(False, "started_elsewhere")
        try:
            service.credentials.authorize_organization(
                principal, Permission.ORGANIZATIONS_ADMIN
            )
        except PermissionError:
            _release_unbound_token(service, install)
            return _outcome(False, "not_permitted")
        reason = _bind(service, record, install)
    return _outcome(reason is None, reason)


@contextmanager
def _as_installer(record: OAuthAuthorizationState) -> Iterator[None]:
    """Act in the installer's organization, where the held token and binding live."""
    token = set_request_identity(
        record.principal_id, record.org_id, record.workspace_id
    )
    try:
        yield
    finally:
        reset_request_principal(token)


def _install_fields(install: BotInstall) -> dict[str, Any]:
    fields = asdict(install)
    del fields["access_token"]
    fields["scopes"] = list(install.scopes)
    return fields


def _take_held_install(
    service: SlackInstallationService, record: OAuthAuthorizationState
) -> BotInstall | None:
    """Read the held token once and forget it; the binding stores its own copy."""
    if not record.secret_ref:
        return None
    try:
        token = service.secrets.get(record.secret_ref)
    except Exception as error:
        logger.error("slack_install_held_token_missing kind=%s", type(error).__name__)
        return None
    finally:
        service.secrets.delete(record.secret_ref)
    fields = dict(record.configuration)
    return BotInstall(
        access_token=token,
        team_id=str(fields["team_id"]),
        bot_user_id=str(fields["bot_user_id"]),
        team_name=_optional(fields.get("team_name")),
        enterprise_id=_optional(fields.get("enterprise_id")),
        app_id=_optional(fields.get("app_id")),
        scopes=_scopes(fields.get("scopes")),
        slack_user=_optional(fields.get("slack_user")),
    )


def _scopes(value: Any) -> tuple[str, ...]:
    return tuple(str(scope) for scope in value) if isinstance(value, list) else ()


def _optional(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _release_unbound_token(
    service: SlackInstallationService, install: BotInstall
) -> None:
    """Revoke a token no organization will hold, unless the workspace holder has it."""
    if not _token_held_by_installation(service, install.team_id):
        _revoke_quietly(service, install.access_token)


def _exchange(service: SlackInstallationService, code: str) -> dict[str, Any]:
    settings = service.settings
    return service.api.oauth_v2_access(
        client_id=settings.client_id,
        client_secret=settings.client_secret,
        code=code,
        redirect_uri=settings.redirect_uri,
    )


def _revoke_quietly(service: SlackInstallationService, token: str | None) -> None:
    if token is None:
        return
    try:
        service.api.auth_revoke(token)
    except Exception as error:
        logger.warning("slack_revoke_failed kind=%s", type(error).__name__)


def _token_held_by_installation(
    service: SlackInstallationService, team_id: str
) -> bool:
    """Whether an installation of ``team_id`` still holds the app's bot token.

    When the lookup itself fails, the answer is yes: leaving a token unrevoked
    costs nothing that the holder does not already have, while revoking a held
    token disconnects a working organization.
    """
    try:
        return service.store.find_by_team(team_id) is not None
    except Exception as error:
        logger.warning("slack_holder_lookup_failed kind=%s", type(error).__name__)
        return True


def _bind(
    service: SlackInstallationService,
    record: OAuthAuthorizationState,
    install: BotInstall,
) -> str | None:
    """Store the token and bind the team; returns a refusal reason or ``None``."""
    try:
        ref = service.secrets.put(
            install.access_token, purpose=SECRET_PURPOSE, owner_ref=install.team_id
        )
    except Exception as error:
        logger.error("slack_secret_store_failed kind=%s", type(error).__name__)
        _revoke_quietly(service, install.access_token)
        return "secret_store_unavailable"
    now = service.clock()
    candidate = SlackInstallation(
        installation_id=new_id(),
        team_id=install.team_id,
        org_id=record.org_id,
        workspace_id=record.workspace_id,
        bot_user_id=install.bot_user_id,
        installed_by_principal_id=record.principal_id,
        installed_at=now,
        updated_at=now,
        status="active",
        team_name=install.team_name,
        enterprise_id=install.enterprise_id,
        app_id=install.app_id,
        bot_secret_ref=ref,
        scopes=install.scopes,
        installed_by_name=service.display_name(record.principal_id),
        installed_by_slack_user=install.slack_user,
    )
    try:
        result = service.store.claim(candidate)
    except Exception as error:
        logger.error("slack_claim_failed kind=%s", type(error).__name__)
        result = None
    if result is None or result.outcome == "conflict" or result.installation is None:
        service.secrets.delete(ref)
        _release_unbound_token(service, install)
        return "storage_failed" if result is None else "workspace_already_connected"
    if result.previous_secret_ref:
        # Reinstall by the same organization rotates the token: the old one goes.
        old = replace(result.installation, bot_secret_ref=result.previous_secret_ref)
        service.retire_token(old, revoke=False)
    service.audit(
        record.org_id,
        record.principal_id,
        f"slack.installation.{result.outcome}",
        result.installation,
        {"scopes": list(install.scopes), "enterprise": install.enterprise_id},
    )
    return None
