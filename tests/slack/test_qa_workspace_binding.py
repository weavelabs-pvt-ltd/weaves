"""The Slack Q&A principal follows the installation's workspace.

The principal, its role and the Q&A agent are provisioned on the first Ask and
remembered per organization. The role binding and the agent belong to one
workspace, while an installation can be bound to another workspace of the same
organization (disconnect and reinstall from a different workspace, or the
harness resolving a different workspace for a reused organization). Before the
fix the next Ask kept the remembered principal, so creating the task failed with
``PermissionError`` on every retry until the mention was dropped
(``dispatch_error``) and the answer was never posted.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from contracts.v1 import Workspace, WorkspaceStatus
from tests.support.slack_ask_world import AskWorld
from tests.support.slack_pipeline_world import ORG, TEAM, WORKSPACE

SECOND = "second-workspace"


def _move_installation(w: AskWorld, workspace_id: str) -> None:
    w.runtime.workspaces.put(
        Workspace(
            id=workspace_id,
            org_id=ORG,
            name="Second",
            status=WorkspaceStatus.ACTIVE,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
    )
    store = w.runtime.slack_store
    current = store.find_by_team(TEAM)
    assert current is not None
    moved = replace(current, workspace_id=workspace_id, updated_at=datetime.now(UTC))
    assert store.claim(moved).outcome == "updated"
    assert store.find_by_team(TEAM).workspace_id == workspace_id  # type: ignore[union-attr]


def _bindings(w: AskWorld, principal_id: str) -> list[Any]:
    return [b for b in w.runtime.role_bindings.list() if b.principal_id == principal_id]


def test_an_installation_moved_to_another_workspace_still_answers(
    aworld: AskWorld,
) -> None:
    aworld.open_audience()
    aworld.ask("what is going on?")  # provisions the Q&A principal in the first one
    principal_id, version_id = aworld.runtime.slack_access_service.qa_ids()
    assert principal_id and version_id
    first_agent = aworld.runtime.agents.get(
        aworld.runtime.agent_versions.get(version_id).agent_id
    )
    assert first_agent.workspace_id == WORKSPACE

    _move_installation(aworld, SECOND)
    event = aworld.mention("and now?")
    aworld.dispatch()

    assert aworld.inbox("dropped") == [], "dispatch must not poison the mention"
    assert {e.event_id for e in aworld.inbox("done")} >= {event.event_id}
    same_principal, new_version = aworld.runtime.slack_access_service.qa_ids()
    assert same_principal == principal_id  # one service principal per organization
    new_agent = aworld.runtime.agents.get(
        aworld.runtime.agent_versions.get(new_version or "").agent_id
    )
    assert new_agent.workspace_id == SECOND
    assert {b.workspace_id for b in _bindings(aworld, principal_id)} == {
        WORKSPACE,
        SECOND,
    }
    aworld.work()
    aworld.reply()
    assert any("general knowledge" in t for t in aworld.slack.texts())


def test_a_removed_workspace_binding_is_restored_not_retried_forever(
    aworld: AskWorld,
) -> None:
    aworld.open_audience()
    aworld.ask("what is going on?")
    principal_id, _ = aworld.runtime.slack_access_service.qa_ids()
    assert principal_id
    for binding in _bindings(aworld, principal_id):
        aworld.runtime.role_bindings.delete(binding.id)

    aworld.mention("again?")
    aworld.dispatch()

    assert aworld.inbox("dropped") == []
    assert [b.workspace_id for b in _bindings(aworld, principal_id)] == [WORKSPACE]


def test_the_same_workspace_keeps_one_agent_and_one_binding(aworld: AskWorld) -> None:
    aworld.open_audience()
    aworld.ask("one?")
    principal_id, version_id = aworld.runtime.slack_access_service.qa_ids()
    assert principal_id
    aworld.ask("two?")
    assert aworld.runtime.slack_access_service.qa_ids() == (principal_id, version_id)
    assert len(_bindings(aworld, principal_id)) == 1
