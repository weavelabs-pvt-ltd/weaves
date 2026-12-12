"""A delegated administrator cannot grant permissions it does not hold.

``roles.manage`` and ``users.manage`` used to be enough to hand out any
permission, so a "people admin" could make itself an organization admin by
creating a role with ``organizations.admin`` and binding it to itself, or by
minting a service account or provisioning a user with it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from fastapi.testclient import TestClient

from apps.api.app import create_app
from modules.auth import permission_delegation
from tests.support.organizations import onboard
from tests.support.runtime import LocalPlatformRuntime

PEOPLE_ADMIN = ["users.manage", "roles.manage", "tasks.view"]


@pytest.fixture
def world() -> Iterator[dict[str, Any]]:
    """An owner, and a service account the owner made an org-wide people admin."""
    runtime = LocalPlatformRuntime()
    with TestClient(create_app(runtime)) as client:
        body = onboard(
            client,
            name="Delegation Org",
            owner_email="owner@delegation.test",
            owner_display_name="Owner",
        )
        workspace_id = body["workspace"]["id"]
        owner = {
            "Authorization": f"Bearer {body['access_token']}",
            "X-Workspace-ID": workspace_id,
        }
        account = client.post(
            "/api/v0/service-accounts",
            headers=owner,
            json={"name": "people admin", "permissions": ["tasks.view"]},
        )
        assert account.status_code == 201, account.text
        role = client.post(
            "/api/v0/roles",
            headers=owner,
            json={"name": "People admin", "permissions": PEOPLE_ADMIN},
        )
        assert role.status_code == 201, role.text
        bound = client.post(
            "/api/v0/role-bindings",
            headers=owner,
            json={
                "principal_id": account.json()["principal"]["id"],
                "role_id": role.json()["id"],
            },
        )
        assert bound.status_code == 201, bound.text
        yield {
            "client": client,
            "owner": owner,
            "delegate": {
                "Authorization": f"Bearer {account.json()['token']}",
                "X-Workspace-ID": workspace_id,
            },
            "delegate_principal_id": account.json()["principal"]["id"],
            "workspace_id": workspace_id,
            "guard": runtime.organization_administration_service.guard,
        }


def _admin_role_id(world: dict[str, Any]) -> str:
    roles = world["client"].get("/api/v0/roles", headers=world["owner"]).json()
    return next(role["id"] for role in roles if role["system_role_key"] == "admin")


def test_delegate_cannot_create_a_role_with_permissions_it_lacks(world) -> None:
    response = world["client"].post(
        "/api/v0/roles",
        headers=world["delegate"],
        json={"name": "Escalate", "permissions": ["organizations.admin"]},
    )

    assert response.status_code == 403
    assert "organizations.admin" in response.json()["detail"]


def test_delegate_can_create_a_role_within_what_it_holds(world) -> None:
    response = world["client"].post(
        "/api/v0/roles",
        headers=world["delegate"],
        json={"name": "Readers", "permissions": ["tasks.view"]},
    )

    assert response.status_code == 201, response.text


def test_delegate_cannot_bind_the_admin_role_to_itself(world) -> None:
    response = world["client"].post(
        "/api/v0/role-bindings",
        headers=world["delegate"],
        json={
            "principal_id": world["delegate_principal_id"],
            "role_id": _admin_role_id(world),
        },
    )

    assert response.status_code == 403
    assert "organizations.admin" in response.json()["detail"]


def test_delegate_cannot_bind_a_stronger_custom_role_in_its_workspace(world) -> None:
    stronger = world["client"].post(
        "/api/v0/roles",
        headers=world["owner"],
        json={"name": "Stronger", "permissions": ["organizations.admin"]},
    )
    assert stronger.status_code == 201, stronger.text

    response = world["client"].post(
        "/api/v0/role-bindings",
        headers=world["delegate"],
        json={
            "principal_id": world["delegate_principal_id"],
            "role_id": stronger.json()["id"],
            "workspace_id": world["workspace_id"],
        },
    )

    assert response.status_code == 403


def test_delegate_cannot_replace_a_binding_with_the_admin_role(world) -> None:
    response = world["client"].put(
        "/api/v0/role-bindings",
        headers=world["delegate"],
        json={
            "principal_id": world["delegate_principal_id"],
            "role_id": _admin_role_id(world),
        },
    )

    assert response.status_code == 403


def test_delegate_cannot_mint_a_more_powerful_service_account(world) -> None:
    response = world["client"].post(
        "/api/v0/service-accounts",
        headers=world["delegate"],
        json={"name": "backdoor", "permissions": ["organizations.admin"]},
    )

    assert response.status_code == 403


def test_delegate_cannot_provision_a_more_powerful_user(world) -> None:
    response = world["client"].post(
        "/api/v0/users",
        headers=world["delegate"],
        json={
            "email": "accomplice@delegation.test",
            "display_name": "Accomplice",
            "permissions": ["organizations.admin"],
        },
    )

    assert response.status_code == 403


def test_owner_can_still_grant_anything_it_holds(world) -> None:
    response = world["client"].post(
        "/api/v0/roles",
        headers=world["owner"],
        json={"name": "Second admin", "permissions": ["organizations.admin"]},
    )

    assert response.status_code == 201, response.text


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/v0/roles", {"name": "Readers", "permissions": ["tasks.view"]}),
        (
            "/api/v0/service-accounts",
            {"name": "reader bot", "permissions": ["tasks.view"]},
        ),
        (
            "/api/v0/users",
            {
                "email": "reader@delegation.test",
                "display_name": "Reader",
                "permissions": ["tasks.view"],
            },
        ),
    ],
    ids=["role", "service_account", "user"],
)
def test_the_grant_check_holds_the_organization_administration_lock(
    world, monkeypatch, path: str, body: dict[str, Any]
) -> None:
    """Otherwise a revocation can commit between the check and the grant."""
    guard = world["guard"]
    held = {"depth": 0, "checked_while_held": []}
    original_mutation = guard.mutation

    @contextmanager
    def tracked_mutation() -> Iterator[None]:
        with original_mutation():
            held["depth"] += 1
            try:
                yield
            finally:
                held["depth"] -= 1

    original_check = permission_delegation.require_grantable

    def tracked_check(**kwargs: Any) -> None:
        held["checked_while_held"].append(held["depth"] > 0)
        original_check(**kwargs)

    monkeypatch.setattr(guard, "mutation", tracked_mutation)
    for module in ("runtime_memberships", "runtime_credentials", "runtime_users"):
        monkeypatch.setattr(f"modules.auth.{module}.require_grantable", tracked_check)

    response = world["client"].post(path, headers=world["delegate"], json=body)

    assert response.status_code == 201, response.text
    assert held["checked_while_held"] == [True]
