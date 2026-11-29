"""No AI model connected for task: and review: the same public sentence as Ask."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from contracts.v1 import ModelProviderType
from modules.slack import copy
from shared.errors import ModelGatewayError
from tests.support.slack_ask_world import AskWorld
from tests.support.slack_pipeline_world import ORG
from tests.support.slack_review_world import ReviewWorld
from tests.support.slack_task_world import TASK_TEXT, enable_tasks, task_rows, tasks

SECRET = "sk-provider-secret-text-must-never-leak"
TEXT = "No AI model is connected. Ask a Weaves admin to connect one."


def _break(w: AskWorld, **update: Any) -> None:
    (provider,) = w.runtime.providers.list()
    w.runtime.providers.put(provider.model_copy(update=update))


def _mock(w: AskWorld) -> None:
    _break(w, provider_type=ModelProviderType.LOCAL, auth_ref=None)


def _no_credential(w: AskWorld) -> None:
    _break(w, auth_ref=None)


def _public(w: AskWorld) -> list[dict[str, Any]]:
    return [m for m in w.slack.messages if not m.get("deleted")]


def _decisions(w: AskWorld) -> list[Any]:
    return [
        e
        for e in w.runtime.audit_events.list_scoped(ORG)
        if e.action == "slack.decision"
    ]


BREAKS: list[Callable[[AskWorld], None]] = [_mock, _no_credential]
LOST = [
    ModelGatewayError("model.upstream_error", f"HTTP 401 {SECRET}", http_status=401),
    ModelGatewayError("model.transport_error", SECRET, retryable=True),
    ModelGatewayError("model.timeout", SECRET, retryable=True),
    ModelGatewayError("model.credential_unavailable", SECRET),
]


def _raise_in_gateway(w: AskWorld, error: Exception) -> None:
    def explode(*_: Any, **__: Any) -> Any:
        raise error

    w.runtime.model_gateway.complete = explode  # type: ignore[method-assign]


# -- task: -------------------------------------------------------------------------


@pytest.mark.parametrize("break_it", BREAKS)
def test_task_without_a_model_says_so_publicly_and_creates_nothing(
    aworld: AskWorld, break_it: Callable[[AskWorld], None]
) -> None:
    enable_tasks(aworld)
    break_it(aworld)
    event = aworld.mention(f"task: {TASK_TEXT}")

    aworld.dispatch()
    aworld.reply()

    (message,) = _public(aworld)
    assert message["text"] == TEXT == copy.NO_MODEL
    assert message["thread_ts"] == event.message_ts
    assert aworld.slack.ephemerals == []
    assert tasks(aworld) == [] and task_rows(aworld) == []
    assert _decisions(aworld) == []  # nothing counted against the Execute limits
    assert {e.state for e in aworld.inbox()} == {"done"}


def test_task_that_may_not_run_is_refused_before_the_model_notice(
    aworld: AskWorld,
) -> None:
    enable_tasks(aworld, listed=False)
    _mock(aworld)
    aworld.mention(f"task: {TASK_TEXT}")
    aworld.dispatch()
    assert _public(aworld) == []
    assert len(aworld.slack.ephemerals) == 1


def test_connecting_a_model_restores_task_creation(aworld: AskWorld) -> None:
    enable_tasks(aworld)
    _mock(aworld)
    aworld.mention(f"task: {TASK_TEXT}")
    aworld.dispatch()
    assert tasks(aworld) == []
    _break(
        aworld, provider_type=ModelProviderType.OPENAI_COMPATIBLE, auth_ref="secret:k"
    )
    aworld.mention(f"task: {TASK_TEXT}")
    aworld.dispatch()
    assert len(tasks(aworld)) == 1


@pytest.mark.parametrize("error", LOST, ids=lambda e: e.code + str(e.http_status))
def test_task_that_loses_the_model_while_running_says_no_model(
    aworld: AskWorld, error: ModelGatewayError
) -> None:
    enable_tasks(aworld)
    aworld.mention(f"task: {TASK_TEXT}")
    aworld.dispatch()
    aworld.reply()
    _raise_in_gateway(aworld, error)

    turn = aworld.work()
    aworld.reply()

    assert turn.status.value == "failed"
    (only,) = aworld.slack.messages
    assert only["text"] == TEXT
    assert SECRET not in json.dumps(aworld.slack.messages)
    assert task_rows(aworld)[0].reply_state == "posted"


def test_task_with_another_model_error_keeps_the_generic_failure(
    aworld: AskWorld,
) -> None:
    enable_tasks(aworld)
    aworld.mention(f"task: {TASK_TEXT}")
    aworld.dispatch()
    aworld.reply()
    _raise_in_gateway(
        aworld, ModelGatewayError("model.upstream_error", SECRET, http_status=500)
    )
    aworld.work()
    aworld.reply()
    (only,) = aworld.slack.messages
    assert only["text"] != TEXT and "couldn't finish" in only["text"]
    assert SECRET not in only["text"]


# -- review ------------------------------------------------------------------------


@pytest.mark.parametrize("break_it", BREAKS)
def test_review_without_a_model_says_so_publicly_and_creates_nothing(
    rworld: ReviewWorld, break_it: Callable[[AskWorld], None]
) -> None:
    rworld.allow()
    break_it(rworld.aworld)
    event = rworld.review(7)

    rworld.aworld.dispatch()
    rworld.aworld.reply()

    (message,) = _public(rworld.aworld)
    assert message["text"] == TEXT
    assert message["thread_ts"] == event.message_ts
    assert rworld.aworld.slack.ephemerals == []
    assert rworld.tasks() == [] and rworld.aworld.threads() == []
    assert _decisions(rworld.aworld) == []
    assert rworld.review_calls == 0
    assert {e.state for e in rworld.aworld.inbox()} == {"done"}


@pytest.mark.parametrize("error", LOST, ids=lambda e: e.code + str(e.http_status))
def test_review_that_loses_the_model_while_running_says_no_model(
    rworld: ReviewWorld, error: ModelGatewayError
) -> None:
    rworld.allow()

    def reply(_: Any) -> str:
        raise error

    rworld.reply = reply
    rworld.review(7)
    rworld.run_all()

    assert rworld.aworld.slack.texts() == [TEXT]
    assert SECRET not in json.dumps(rworld.aworld.slack.messages)
