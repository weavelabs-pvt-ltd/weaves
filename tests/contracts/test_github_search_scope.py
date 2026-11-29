"""GitHub search ranks across all of an installation's repositories, and only those.

Production, 29 Nov 2026: with two repositories connected, the first one filled the
five-result limit and the second was never searched. One query now covers every
allowed repository (``repo:`` qualifiers are OR-ed), GitHub ranks across them, and a
result from any other repository is dropped.
"""

from __future__ import annotations

from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import httpx

from clients.integrations.github import GitHubReadPlugin
from clients.integrations.github_search import repository_batches
from contracts.v1 import PluginInstallation, PluginInstallationStatus

NOW = datetime(2026, 11, 29, tzinfo=UTC)


class _Tokens:
    def installation_token(
        self, installation_id: str, repositories: tuple[str, ...]
    ) -> str:
        return "ghs_fixture"


def _installation(repositories: list[str]) -> PluginInstallation:
    return PluginInstallation(
        plugin_installation_id="gh-1",
        org_id="org-1",
        workspace_id="ws-1",
        plugin_id="github",
        display_name="GitHub",
        configuration={
            "auth_method": "github_app",
            "github_installation_id": "1",
            "repositories": repositories,
        },
        auth_ref="fixture-only",
        enabled_capability_ids=("github.issues.search",),
        status=PluginInstallationStatus.ACTIVE,
        created_at=NOW,
        updated_at=NOW,
    )


def _issue(repository: str, number: int) -> dict:
    return {
        "number": number,
        "title": f"Slack change {number}",
        "html_url": f"https://github.com/{repository}/pull/{number}",
        "repository_url": f"https://api.github.com/repos/{repository}",
        "body": "",
        "state": "closed",
    }


def _search(repositories: list[str], items: list[dict]) -> tuple[list[str], list[dict]]:
    queries: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        queries.append(parse_qs(urlsplit(str(request.url)).query)["q"][0])
        return httpx.Response(200, json={"items": items})

    plugin = GitHubReadPlugin(
        httpx.Client(transport=httpx.MockTransport(respond)),
        installation_token_provider=_Tokens(),
    )
    result = plugin.invoke_for_installation(
        "github.issues.search",
        {"query": "pull requests about slack"},
        _installation(repositories),
    )
    return queries, result["documents"]


def test_one_query_covers_every_repository_so_none_is_crowded_out() -> None:
    queries, documents = _search(
        ["acme/api", "acme/web"],
        [_issue("acme/api", 1), _issue("acme/web", 2), _issue("acme/api", 3)],
    )

    assert queries == ["repo:acme/api repo:acme/web slack"]
    assert [doc["source_id"] for doc in documents] == [
        "github:acme/api#1",
        "github:acme/web#2",
        "github:acme/api#3",
    ]


def test_a_result_from_another_repository_is_dropped() -> None:
    _, documents = _search(
        ["acme/api"], [_issue("other/secret", 9), _issue("acme/api", 1)]
    )

    assert [doc["source_id"] for doc in documents] == ["github:acme/api#1"]


def test_long_repository_lists_are_split_within_github_s_limits() -> None:
    repositories = [f"acme/repository-with-a-long-name-{index}" for index in range(15)]

    batches = repository_batches(repositories, "slack")

    assert [repo for batch in batches for repo in batch] == repositories
    for batch in batches:
        assert len(batch) <= 6
        assert len(" ".join(f"repo:{repo}" for repo in batch) + " slack") <= 256
