"""Search terms from a natural-language request, for keyword search APIs.

Context capabilities receive the task or the Slack question as their query, for
example "which GitHub issues or pull requests mention Slack in our repositories?".
GitHub requires every word to match, and Slack and Jira were searching for the whole
sentence as one exact phrase, so a request almost never matched anything. These
helpers keep the request's distinctive words ("slack") and drop question words,
filler verbs and the source's own name.

Terms are letters, digits and ``_ . -`` only, so a term can never carry a search
operator (``repo:``, ``in:``, ``OR``, quotes): the connectors' installation scope
cannot be widened through the text. Deterministic and model-free, so it costs
nothing and behaves the same for every organization.
"""

from __future__ import annotations

import re

MAX_SEARCH_TERMS = 3

_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.-]*")

# Question words, pronouns, connectives and the verbs people use to ask for
# something ("show me", "find", "what was discussed"): never what is being searched for.
_STOP_WORDS_TEXT = """
a about above after again against all also am an and any anything are as ask at be
been before being below between both bot but by can could currently did discuss
discussed discussion discussions do does doing done down during each else ever every
everything few find for from get give going had happen happened happening has have
having he hello her here hers hey hi him his how i if in into is it its just know last
latest let like list look looking many may me mention mentioned mentions more most
much my need no nor not now of off ok okay on once only or other our ours out over
please recent recently regarding related said say says search see shall she should
show so some something stuff talk talked tell than thank thanks that the their them
then there these they thing things this those through to today too under until up us
very want was we weaver weaves were what when where which while who whom whose why
will with would yes yesterday you your yours
"""
_STOP_WORDS = frozenset(_STOP_WORDS_TEXT.split())

# Words that name the source itself: in "GitHub issues that mention Slack", only
# "slack" is the subject for a GitHub search.
_GITHUB_WORDS = """github gh issue issues pr prs pull pulls request requests repo repos
repository repositories code codebase commit commits file files"""
_SLACK_WORDS = """slack message messages channel channels thread threads chat chats
conversation conversations"""
_JIRA_WORDS = (
    "jira ticket tickets issue issues story stories epic epics project projects"
)
GITHUB_SOURCE_WORDS = frozenset(_GITHUB_WORDS.split())
SLACK_SOURCE_WORDS = frozenset(_SLACK_WORDS.split())
JIRA_SOURCE_WORDS = frozenset(_JIRA_WORDS.split())


def search_terms(
    text: str,
    *,
    source_words: frozenset[str] = frozenset(),
    limit: int = MAX_SEARCH_TERMS,
) -> tuple[str, ...]:
    """The request's distinctive words, in the order they appear, at most ``limit``.

    Returns an empty tuple when the request holds nothing worth searching for
    ("hi", "what's up"); callers then search nothing rather than everything.
    """
    terms: list[str] = []
    for token in _TOKEN.findall(text.lower()):
        word = token.strip("._-")
        if len(word) < 2 or word in _STOP_WORDS or word in source_words:
            continue
        if word not in terms:
            terms.append(word)
    return tuple(terms[:limit])
