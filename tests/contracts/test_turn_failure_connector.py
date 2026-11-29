"""A task that failed on a connected tool says which tool, and what to do.

Production, 28 Nov 2026: a task failed because the Slack connection's credential could
not be read, and its page said only "The agent could not complete this task turn."
Connector errors are user-safe by contract, so the summary now names the tool.
"""

from __future__ import annotations

import pytest

from modules.tasks.turn_failures import (
    GENERIC_FAILURE_CODE,
    is_expected_failure,
    turn_failure_summary,
)
from shared.errors import PluginGatewayError


def test_a_connector_failure_names_the_tool_and_the_next_step() -> None:
    summary = turn_failure_summary(
        PluginGatewayError(
            "plugin.credential_unavailable", "Slack credential could not be resolved"
        )
    )

    assert summary.code == "plugin.credential_unavailable"
    assert summary.summary == (
        "A connected tool failed: Slack credential could not be resolved. Check it in "
        "Connections and reconnect it if it needs attention, then retry."
    )
    assert summary.retryable is True  # reconnecting fixes it without a new task
    assert is_expected_failure(summary)
    assert summary.code != GENERIC_FAILURE_CODE


@pytest.mark.parametrize(
    "code",
    ["plugin.query_scope_denied", "plugin.capability_unknown", "plugin.input_invalid"],
)
def test_a_refused_request_is_not_offered_a_retry(code: str) -> None:
    summary = turn_failure_summary(
        PluginGatewayError(code, "Repository scope is controlled by the installation")
    )

    assert summary.retryable is False
