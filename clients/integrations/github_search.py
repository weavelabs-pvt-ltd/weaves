"""What a GitHub search sends and how its results become context documents.

Pure functions, no network: the query batches across an installation's repositories,
the repository a result belongs to, and the bounded, citable documents built from
issues and repository files. ``github.py`` does the calls.
"""

from __future__ import annotations

from typing import Any

MAX_DOCUMENTS = 5  # results per search, across all of the installation's repositories
_MAX_REPOSITORIES_PER_QUERY = 6
_MAX_QUERY_CHARS = 256  # GitHub refuses longer search queries


def repository_batches(repositories: list[str], terms: str) -> list[list[str]]:
    """Group repositories so each search stays within GitHub's query limits."""
    batches: list[list[str]] = []
    current: list[str] = []
    for repository in repositories:
        candidate = [*current, repository]
        query = " ".join(f"repo:{item}" for item in candidate) + f" {terms}"
        if current and (
            len(candidate) > _MAX_REPOSITORIES_PER_QUERY
            or len(query) > _MAX_QUERY_CHARS
        ):
            batches.append(current)
            candidate = [repository]
        current = candidate
    if current:
        batches.append(current)
    return batches


def item_repository(item: Any, search_code: bool) -> str:
    """The ``owner/name`` a search result belongs to, or "" when it cannot be told."""
    if not isinstance(item, dict):
        return ""
    if search_code:
        repository = item.get("repository")
        name = repository.get("full_name") if isinstance(repository, dict) else None
        return name if isinstance(name, str) else ""
    url = item.get("repository_url")
    if not isinstance(url, str) or "/repos/" not in url:
        return ""
    return url.split("/repos/", 1)[1].strip("/")


def issue_document(repository: str, item: Any) -> dict[str, Any] | None:
    """Convert one GitHub issue record into a bounded context document."""
    if not isinstance(item, dict):
        return None
    number = item.get("number")
    title = item.get("title")
    if not isinstance(number, int) or not isinstance(title, str):
        return None
    body = item.get("body") or ""
    if not isinstance(body, str):
        body = ""
    state = item.get("state", "unknown")
    text = (
        f"Issue or pull request state: {state}. "
        f"URL: {item.get('html_url') or 'unavailable'}.\n{body[:1500]}"
    )[:2000]
    return {
        "source_id": f"github:{repository}#{number}",
        "title": f"{repository} #{number}: {title}"[:160],
        "text": text,
    }


_CODE_FILE_SUFFIXES = {
    ".css",
    ".go",
    ".html",
    ".java",
    ".js",
    ".jsx",
    ".json",
    ".kt",
    ".md",
    ".py",
    ".rs",
    ".sql",
    ".swift",
    ".ts",
    ".tsx",
    ".txt",
    ".yaml",
    ".yml",
}
_SENSITIVE_PATH_MARKERS = {
    ".env",
    "credential",
    "private_key",
    "private-key",
    "secret",
    "token",
}


def rank_repository_files(
    entries: list[Any], terms: tuple[str, ...]
) -> list[tuple[str, str]]:
    """Rank safe, bounded source paths against terms from the user task."""
    candidates: list[tuple[int, str, str]] = []
    readmes: list[tuple[int, str, str]] = []
    allowed_extensions = {suffix.removeprefix(".") for suffix in _CODE_FILE_SUFFIXES}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "blob":
            continue
        path = entry.get("path")
        size = entry.get("size")
        if not isinstance(path, str) or not isinstance(size, int) or size > 150_000:
            continue
        lowered = path.lower()
        if any(marker in lowered for marker in _SENSITIVE_PATH_MARKERS):
            continue
        if "." not in path or path.rsplit(".", 1)[-1].lower() not in allowed_extensions:
            continue
        url = entry.get("url")
        if not isinstance(url, str):
            continue
        score = sum(term in lowered for term in terms)
        record = (score, path, url)
        if score:
            candidates.append(record)
        elif path.rsplit("/", 1)[-1].lower().startswith("readme."):
            readmes.append(record)
    if candidates:
        candidates.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    else:
        candidates = sorted(readmes, key=lambda item: item[1])
    return [(path, url) for _, path, url in candidates]


def repository_file_excerpt(source: str, terms: tuple[str, ...]) -> str:
    """Extract a bounded excerpt around the first matching query term."""
    lowered = source.lower()
    positions = [lowered.find(term) for term in terms if lowered.find(term) >= 0]
    start = max(0, min(positions) - 400) if positions else 0
    excerpt = source[start : start + 1600]
    if start:
        excerpt = "…" + excerpt
    if start + len(excerpt) < len(source):
        excerpt += "…"
    return excerpt
