"""No one grants a permission they do not hold themselves.

Creating a role, binding one, minting a service account and provisioning a user
all hand out permissions. ``roles.manage`` or ``users.manage`` alone used to be
enough to hand out any of them, so a delegated people administrator could give
themselves (or a service account) ``organizations.admin``. Every grant path asks
:func:`require_grantable` first.
"""

from __future__ import annotations

from collections.abc import Iterable

from application.ports.repository import Repository
from contracts.v1 import Permission, Role, RoleBinding
from shared.request_context import effective_org_id


class PermissionNotDelegable(PermissionError):
    """The caller tried to grant permissions it does not hold at that scope."""

    def __init__(self, missing: Iterable[Permission]) -> None:
        """Name the missing permissions so the administrator knows what to drop."""
        self.missing = tuple(sorted(missing, key=lambda item: item.value))
        names = ", ".join(item.value for item in self.missing)
        super().__init__(
            f"you can only grant permissions you hold yourself; missing: {names}"
        )


def require_grantable(
    *,
    roles: Repository[Role],
    role_bindings: Repository[RoleBinding],
    actor_principal_id: str,
    permissions: Iterable[Permission],
    workspace_id: str | None,
) -> None:
    """Raise ``PermissionNotDelegable`` unless the actor holds every permission.

    ``workspace_id`` is the scope of the grant: ``None`` for organization-wide,
    where only the actor's organization-wide roles count, otherwise a workspace,
    where its organization-wide roles and its roles in that workspace count.
    """
    held = permissions_held(
        roles=roles,
        role_bindings=role_bindings,
        principal_id=actor_principal_id,
        workspace_id=workspace_id,
    )
    missing = set(permissions) - held
    if missing:
        raise PermissionNotDelegable(missing)


def permissions_held(
    *,
    roles: Repository[Role],
    role_bindings: Repository[RoleBinding],
    principal_id: str,
    workspace_id: str | None,
) -> set[Permission]:
    """Return what the principal holds at one scope of the current organization."""
    org_id = effective_org_id()
    held: set[Permission] = set()
    for binding in role_bindings.list_scoped(org_id):
        if binding.principal_id == principal_id and binding.workspace_id in {
            None,
            workspace_id,
        }:
            held.update(roles.get_scoped(binding.role_id, org_id).permissions)
    return held
