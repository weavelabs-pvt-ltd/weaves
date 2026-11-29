"""The model is told how many records each context tool returned.

Stored invocation summaries are frozen read-only mappings. The summary helper only
accepted a dict, so every run told the model "result count unavailable", even when a
search had returned records (production, 29 Nov 2026: a GitHub search from Slack).
"""

from __future__ import annotations

from datetime import UTC, datetime

from contracts.v1 import InvocationStatus, RiskLevel, ToolInvocation
from modules.agents.runtime_run_targets import _context_invocation_summary

NOW = datetime(2026, 11, 29, tzinfo=UTC)


def _invocation(output_summary: dict | None) -> ToolInvocation:
    return ToolInvocation(
        invocation_id="inv-1",
        run_id="run-1",
        org_id="org-1",
        workspace_id="ws-1",
        plugin_installation_id="inst-1",
        capability_id="github.issues.search",
        status=InvocationStatus.SUCCEEDED,
        risk_level=RiskLevel.LOW,
        output_summary=output_summary,
        created_at=NOW,
        updated_at=NOW,
        started_at=NOW,
        finished_at=NOW,
        duration_ms=120,
    )


def test_a_stored_result_count_reaches_the_model() -> None:
    summary = _context_invocation_summary(_invocation({"result_count": 3}))

    assert (
        summary
        == "github.issues.search completed with status succeeded; 3 matching records."
    )


def test_no_results_is_reported_as_zero_not_unavailable() -> None:
    summary = _context_invocation_summary(_invocation({"result_count": 0}))

    assert summary is not None and "0 matching records" in summary


def test_a_missing_count_is_still_called_unavailable() -> None:
    summary = _context_invocation_summary(_invocation(None))

    assert summary is not None and "result count unavailable" in summary
