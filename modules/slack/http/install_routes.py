"""Install, status and disconnect routes for the Weaves Slack bot.

The start, confirm, status and disconnect routes need a signed-in organization
admin. The callback is the only unauthenticated one: it is reached from Slack and
trusts nothing but a single-use state row bound to the organization and principal
that started the install. It only holds the install; the app then confirms it from
the installer's own session.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from modules.slack.installation_callback import complete_install, confirm_install
from modules.slack.installation_service import (
    InstallationNotFound,
    SlackInstallationService,
)
from modules.slack.installation_service import SlackUnavailable as _Unavailable

START_PATH = "/api/v0/oauth/slack/install"
CALLBACK_PATH = "/api/v0/oauth/slack/install/callback"
CONFIRM_PATH = "/api/v0/oauth/slack/install/confirm"
STATUS_PATH = "/api/v0/organization/slack"


class InstallConfirmation(BaseModel):
    """The one-time id the callback handed back to the installer's browser."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    setup_id: str = Field(min_length=1, max_length=256)


def register_install_routes(app: FastAPI, service: SlackInstallationService) -> None:
    """Register the five install routes."""

    def start() -> dict[str, str]:
        try:
            return service.start()
        except _Unavailable as error:
            raise HTTPException(status_code=503, detail=str(error)) from None

    def callback(
        state: str = Query(..., max_length=256),
        code: str | None = Query(None, max_length=512),
        error: str | None = Query(None, max_length=128),
    ) -> RedirectResponse:
        return RedirectResponse(complete_install(service, code, state, error), 303)

    def confirm(request: InstallConfirmation) -> dict[str, str]:
        return confirm_install(service, request.setup_id)

    def status() -> dict[str, Any]:
        return service.status()

    def disconnect(installation_id: str) -> dict[str, Any]:
        try:
            return service.disconnect(installation_id)
        except InstallationNotFound:
            raise HTTPException(
                status_code=404, detail="Slack installation not found"
            ) from None

    app.get(START_PATH)(start)
    app.get(CALLBACK_PATH, include_in_schema=False)(callback)
    app.post(CONFIRM_PATH)(confirm)
    app.get(STATUS_PATH)(status)
    app.delete(f"{STATUS_PATH}/{{installation_id}}")(disconnect)
