"""The bot's own agents follow the organization to a usable model.

Production, 28 Nov 2026: the Slack Q&A agent was created on the built-in test
model. When the organization connected its own Anthropic key (customer-managed
mode), the agent kept the test model, because only a deleted or disabled model
counted as unusable, and every update of it failed the access-mode check. The bot
answered "No AI model is connected" although a real default model existed.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from contracts.v1 import (
    ModelAccessMode,
    ModelProviderType,
    OrganizationModelConfiguration,
)
from modules.slack.model_status import ModelConnectivity, ModelReadiness
from tests.support.slack_ask_world import AskWorld
from tests.support.slack_pipeline_world import ORG

SEEDED_PROFILE = "local-model-profile"
REAL_PROFILE = "a-real-profile"  # sorts first, so it becomes the default


def _connectivity(w: AskWorld) -> ModelConnectivity:
    runtime = w.runtime
    return ModelConnectivity(
        model_profiles=runtime.model_profiles,
        providers=runtime.providers,
        model_configurations=runtime.model_configurations,
    )


def _seeded_provider(w: AskWorld) -> Any:
    profile = w.runtime.model_profiles.get(SEEDED_PROFILE)
    return w.runtime.providers.get(profile.provider_id)


def _make_seeded_a_test_model(w: AskWorld) -> None:
    provider = _seeded_provider(w)
    w.runtime.providers.put(
        provider.model_copy(
            update={"provider_type": ModelProviderType.LOCAL, "auth_ref": None}
        )
    )


def _add_real_default(w: AskWorld, *, auth_ref: str = "secret:org-owned-key") -> None:
    seeded = _seeded_provider(w)
    provider = seeded.model_copy(
        update={
            "id": "a-real-provider",
            "provider_type": ModelProviderType.OPENAI_COMPATIBLE,
            "auth_ref": auth_ref,
        }
    )
    w.runtime.providers.put(provider)
    profile = w.runtime.model_profiles.get(SEEDED_PROFILE)
    w.runtime.model_profiles.put(
        profile.model_copy(update={"id": REAL_PROFILE, "provider_id": provider.id})
    )


def _bring_your_own_keys(w: AskWorld) -> None:
    now = datetime.now(UTC)
    w.runtime.model_configurations.put(
        OrganizationModelConfiguration(
            org_id=ORG,
            mode=ModelAccessMode.CUSTOMER_MANAGED,
            default_model_profile_id=REAL_PROFILE,
            created_at=now,
            updated_at=now,
        )
    )


def _agent_profile_of_newest_task(w: AskWorld) -> str:
    newest = max(w.runtime.tasks.list(), key=lambda t: t.created_at)
    return w.runtime.agent_versions.get(newest.agent_version_id).model_profile_id


def test_the_qa_agent_leaves_the_test_model_for_a_real_default(
    aworld: AskWorld,
) -> None:
    aworld.mention("first")
    aworld.dispatch()
    assert _agent_profile_of_newest_task(aworld) == SEEDED_PROFILE

    _make_seeded_a_test_model(aworld)
    _add_real_default(aworld)
    _bring_your_own_keys(aworld)
    aworld.mention("second")
    aworld.dispatch()

    assert _agent_profile_of_newest_task(aworld) == REAL_PROFILE


def test_a_working_model_the_admin_chose_is_kept(aworld: AskWorld) -> None:
    aworld.mention("first")
    aworld.dispatch()

    _add_real_default(aworld)  # a different default, but the current one works
    aworld.mention("second")
    aworld.dispatch()

    assert _agent_profile_of_newest_task(aworld) == SEEDED_PROFILE


def test_a_key_the_access_mode_refuses_is_not_allowed(aworld: AskWorld) -> None:
    provider = _seeded_provider(aworld)
    aworld.runtime.providers.put(
        provider.model_copy(update={"auth_ref": "env:PLATFORM_KEY"})
    )
    model = _connectivity(aworld)
    assert model.profile_readiness(SEEDED_PROFILE, ORG) is ModelReadiness.CONNECTED

    _add_real_default(aworld)
    _bring_your_own_keys(aworld)

    assert model.profile_readiness(SEEDED_PROFILE, ORG) is ModelReadiness.NOT_ALLOWED
    assert model.profile_readiness(REAL_PROFILE, ORG) is ModelReadiness.CONNECTED


@pytest.mark.parametrize(
    ("break_current", "default_usable", "moves"),
    [
        ("test_model", True, True),
        ("test_model", False, False),  # nothing better to move to
        ("deleted", False, True),  # a deleted model is replaced in any case
        ("none", True, False),  # a working model stays
    ],
)
def test_when_a_managed_agent_moves_to_the_default(
    aworld: AskWorld, break_current: str, default_usable: bool, moves: bool
) -> None:
    _add_real_default(aworld)
    if not default_usable:
        real = aworld.runtime.providers.get("a-real-provider")
        aworld.runtime.providers.put(real.model_copy(update={"auth_ref": None}))
    if break_current == "test_model":
        _make_seeded_a_test_model(aworld)
    elif break_current == "deleted":
        aworld.runtime.model_profiles.delete(SEEDED_PROFILE)
    default = aworld.runtime.model_profiles.get(REAL_PROFILE)

    model = _connectivity(aworld)

    assert model.should_move_to_default(SEEDED_PROFILE, default, ORG) is moves
    assert model.should_move_to_default(REAL_PROFILE, default, ORG) is False
