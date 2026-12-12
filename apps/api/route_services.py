"""Compose the capability services required by API route registration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from application.ports.limits import LimitPolicy
from apps.api.slack_wiring import (
    SlackRouteServices,
    build_slack_route_services,
    slack_hold_releaser,
)
from apps.platform_runtime import LocalPlatformRuntime
from modules.agents.runtime_lifecycle import AgentService
from modules.auth.account_organizations import AccountOrganizationService
from modules.auth.account_sign_in import AccountSignInService
from modules.auth.authentication_service import AuthenticationService
from modules.auth.credential_service import CredentialService
from modules.auth.google_oidc import GoogleConfig, GoogleOidcProvider
from modules.auth.google_sign_in import GoogleSignIn
from modules.auth.organization_administration import OrganizationAdministrationService
from modules.auth.organization_export import OrganizationExportService
from modules.auth.organization_lifecycle import OrganizationLifecycleService
from modules.auth.organization_service import OrganizationService
from modules.auth.user_administration_service import UserAdministrationService
from modules.auth.workspace_access_service import WorkspaceAccessService
from modules.evaluations.service import EvaluationService
from modules.governance.service import GovernanceService
from modules.integrations.admin_service import IntegrationAdminService
from modules.integrations.connection_service import IntegrationConnectionService
from modules.integrations.http.oauth_context import OAuthRouteDependencies
from modules.integrations.oauth_state_service import OAuthStateService
from modules.limits.view import OrganizationLimitsView
from modules.models.runtime import ModelService
from modules.overview.service import OverviewService
from modules.platform_controls.controls import PlatformControls
from modules.skills.service import SkillsService
from modules.slack.access.service import SlackAccessService
from modules.tasks.service import TaskService
from modules.usage.queries import UsageQueries
from modules.waitlist.service import WaitlistService
from modules.workflows.automation_service import WorkflowAutomationService
from modules.workflows.definition_service import WorkflowDefinitionService
from modules.workflows.studio_service import WorkflowStudioService


@dataclass(frozen=True)
class ApiRouteServices:
    """Hold explicit capability dependencies used when registering API routes."""

    storage_mode: str
    check_storage: Callable[[], None]
    organization_administration: OrganizationAdministrationService
    organization_lifecycle: OrganizationLifecycleService
    organization_export: OrganizationExportService
    organization: OrganizationService
    workspace_access: WorkspaceAccessService
    user_administration: UserAdministrationService
    authentication: AuthenticationService
    accounts: AccountSignInService
    google_sign_in: GoogleSignIn | None
    account_organizations: AccountOrganizationService
    credential: CredentialService
    models: ModelService
    integration_admin: IntegrationAdminService
    integration_connection: IntegrationConnectionService
    oauth: OAuthRouteDependencies
    agents: AgentService
    evaluations: EvaluationService
    workflow_studio: WorkflowStudioService
    workflow_definition: WorkflowDefinitionService
    workflow_automation: WorkflowAutomationService
    governance: GovernanceService
    tasks: TaskService
    overview: OverviewService
    skills: SkillsService
    waitlist: WaitlistService
    limits: OrganizationLimitsView
    limit_policy: LimitPolicy
    usage: UsageQueries
    platform_controls: PlatformControls
    slack_access: SlackAccessService
    slack: SlackRouteServices


def _google_sign_in(runtime: LocalPlatformRuntime) -> GoogleSignIn | None:
    """Build Google sign-in from the environment once, or None when unset."""
    config = GoogleConfig.from_env()
    if config is None:
        return None
    provider = GoogleOidcProvider(config, runtime.http_client)
    return GoogleSignIn(
        config,
        provider,
        runtime.account_sign_in_service,
        signups_open=runtime.platform_controls.signups_open,
    )


def build_api_route_services(runtime: LocalPlatformRuntime) -> ApiRouteServices:
    """Resolve API route dependencies from process composition once at startup."""
    oauth = OAuthRouteDependencies(
        http_client=runtime.http_client,
        state_service=OAuthStateService(
            states=runtime.oauth_authorization_states,
            credential_service=runtime.credential_service,
            secret_store=runtime.secret_store,
            # Expired states are swept here too, including held Slack installs.
            release_expired=slack_hold_releaser(runtime),
        ),
        secret_store=runtime.secret_store,
        connection_service=runtime.integration_connection_service,
    )
    return ApiRouteServices(
        storage_mode=runtime.storage_mode,
        check_storage=runtime.check_storage,
        organization_administration=runtime.organization_administration_service,
        organization_lifecycle=runtime.organization_lifecycle_service,
        organization_export=runtime.organization_export_service,
        organization=runtime.organization_service,
        workspace_access=runtime.workspace_access_service,
        user_administration=runtime.user_administration_service,
        authentication=runtime.authentication_service,
        accounts=runtime.account_sign_in_service,
        google_sign_in=_google_sign_in(runtime),
        account_organizations=runtime.account_organization_service,
        credential=runtime.credential_service,
        models=runtime.model_service,
        integration_admin=runtime.integration_admin_service,
        integration_connection=runtime.integration_connection_service,
        oauth=oauth,
        agents=runtime.agent_service,
        evaluations=runtime.evaluation_service,
        workflow_studio=runtime.workflow_studio_service,
        workflow_definition=runtime.workflow_definition_service,
        workflow_automation=runtime.workflow_automation_service,
        governance=runtime.governance_service,
        tasks=runtime.task_service,
        overview=runtime.overview_service,
        skills=runtime.skills_service,
        waitlist=runtime.waitlist_service,
        limits=OrganizationLimitsView(runtime.admission, runtime.authorize),
        limit_policy=runtime.admission.policy,
        usage=runtime.usage_queries,
        platform_controls=runtime.platform_controls,
        slack_access=runtime.slack_access_service,
        slack=build_slack_route_services(runtime),
    )
