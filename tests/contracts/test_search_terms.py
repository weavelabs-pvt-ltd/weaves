"""Search connectors look for the request's words, not for the whole sentence.

Production, 29 Nov 2026: "which GitHub issues or pull requests mention Slack in our
repositories?" reached GitHub as that whole sentence (every word must match), and
Slack and Jira searched for whole questions as one exact phrase, so nothing matched
and the bot answered "from general knowledge". The connectors now send the request's
distinctive terms, still unable to carry a search operator.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from clients.integrations.github import GitHubReadPlugin
from clients.integrations.search_terms import (
    GITHUB_SOURCE_WORDS,
    JIRA_SOURCE_WORDS,
    SLACK_SOURCE_WORDS,
    search_terms,
)
from contracts.v1 import PluginInstallation, PluginInstallationStatus
from tests.support.runtime import LocalPlatformRuntime

NOW = datetime(2026, 11, 29, tzinfo=UTC)
QUESTION = "which GitHub issues or pull requests mention Slack in our repositories?"

# -- the extractor ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "source_words", "terms"),
    [
        (QUESTION, GITHUB_SOURCE_WORDS, ("slack",)),
        (
            "What's the status of the checkout outage?",
            frozenset(),
            ("status", "checkout", "outage"),
        ),
        (
            "what was discussed about the release checklist in slack",
            SLACK_SOURCE_WORDS,
            ("release", "checklist"),
        ),
        (
            "any Jira tickets about payout reconciliation?",
            JIRA_SOURCE_WORDS,
            ("payout", "reconciliation"),
        ),
        ("Payout payout PAYOUT failures", frozenset(), ("payout", "failures")),
        ("one two three four five", frozenset(), ("one", "two", "three")),
        ("hi there, thanks!", frozenset(), ()),
    ],
)
def test_the_request_s_distinctive_words_are_kept(text, source_words, terms) -> None:
    assert search_terms(text, source_words=source_words) == terms


def test_no_term_can_carry_a_search_operator() -> None:
    hostile = 'release" OR in:#secrets repo:other/repo -label:x (deploy) "'

    terms = search_terms(hostile, limit=20)

    assert terms  # the words survive …
    for term in terms:  # … but never an operator or a quote
        assert not set(term) & set(':"()#'), term
    assert "or" not in terms


# -- GitHub --------------------------------------------------------------------------


class _Tokens:
    def installation_token(
        self, installation_id: str, repositories: tuple[str, ...]
    ) -> str:
        return "ghs_fixture"


def _github_installation() -> PluginInstallation:
    return PluginInstallation(
        plugin_installation_id="gh-1",
        org_id="org-1",
        workspace_id="ws-1",
        plugin_id="github",
        display_name="GitHub",
        configuration={
            "auth_method": "github_app",
            "github_installation_id": "1",
            "repositories": ["acme/api"],
        },
        auth_ref="fixture-only",
        enabled_capability_ids=("github.issues.search",),
        status=PluginInstallationStatus.ACTIVE,
        created_at=NOW,
        updated_at=NOW,
    )


def test_github_searches_the_terms_inside_the_installation_s_repository() -> None:
    queries: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        queries.append(parse_qs(urlsplit(str(request.url)).query)["q"][0])
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "number": 81,
                        "title": "Slack: keep the live token",
                        "html_url": "https://github.com/acme/api/pull/81",
                        "repository_url": "https://api.github.com/repos/acme/api",
                        "body": "Refused installs.",
                        "state": "closed",
                    }
                ]
            },
        )

    plugin = GitHubReadPlugin(
        httpx.Client(transport=httpx.MockTransport(respond)),
        installation_token_provider=_Tokens(),
    )

    result = plugin.invoke_for_installation(
        "github.issues.search", {"query": QUESTION}, _github_installation()
    )

    assert queries == ["repo:acme/api slack"]
    assert len(result["documents"]) == 1


def test_a_request_with_nothing_to_search_calls_nobody() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request {request.url}")

    plugin = GitHubReadPlugin(
        httpx.Client(transport=httpx.MockTransport(respond)),
        installation_token_provider=_Tokens(),
    )

    result = plugin.invoke_for_installation(
        "github.issues.search", {"query": "hi, thanks!"}, _github_installation()
    )

    assert result == {"documents": []}


# -- Slack and Jira, through the runtime's own connectors -----------------------


def test_slack_quotes_each_term_inside_the_configured_channel() -> None:
    queries: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        queries.append(parse_qs(urlsplit(str(request.url)).query)["query"][0])
        return httpx.Response(200, json={"ok": True, "messages": {"matches": []}})

    runtime = LocalPlatformRuntime()
    client = httpx.Client(transport=httpx.MockTransport(respond))
    runtime.slack_plugin._client = client
    try:
        runtime.bootstrap()
        installation = (
            runtime.integration_connection_service.create_slack_oauth_installation(
                display_name="Engineering Slack",
                token_bundle=json.dumps(
                    {
                        "weaves_oauth": True,
                        "provider": "slack",
                        "access_token": "xoxp-test-token",
                    }
                ),
                channels=("engineering",),
            )
        )
        runtime.slack_plugin.invoke_for_installation(
            "slack.messages.search",
            {"query": "what was discussed about the release checklist in slack?"},
            installation,
        )
    finally:
        client.close()
        runtime.close()

    assert queries == ['in:engineering "release" "checklist"']


def test_jira_runs_a_word_search_inside_the_configured_projects() -> None:
    jql: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/project/WEAVES"):
            return httpx.Response(200, json={"key": "WEAVES"})
        jql.append(json.loads(request.content)["jql"])
        return httpx.Response(200, json={"issues": []})

    runtime = LocalPlatformRuntime()
    client = httpx.Client(transport=httpx.MockTransport(respond))
    runtime.jira_plugin._client = client
    try:
        runtime.bootstrap()
        installation = (
            runtime.integration_connection_service.create_jira_oauth_installation(
                display_name="Jira",
                token_bundle=json.dumps(
                    {
                        "weaves_oauth": True,
                        "provider": "jira",
                        "access_token": "fixture",
                    }
                ),
                site_url="https://example.atlassian.net",
                cloud_id="cloud-weaves",
                project_keys=("WEAVES",),
            )
        )
        runtime.jira_plugin.invoke_for_installation(
            "jira.issues.search",
            {"query": "any Jira tickets about payout reconciliation?"},
            installation,
        )
    finally:
        client.close()
        runtime.close()

    assert jql == ['project in (WEAVES) AND text ~ "payout reconciliation"']
