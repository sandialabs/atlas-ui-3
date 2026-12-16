"""Ranking for memory search, computed inside one partition.

Search is summary-first: the summary is the one field the policy forces to be
written carefully, so it is weighted highest, then topic names, then (only for
``scope="full"``) the body. Each token is prefix-matched against the words of a
field, and quoted phrases are matched as substrings.

Scoring runs over rows already filtered to a single ``(user, classification)``
partition. It uses no corpus-wide statistics, so one partition's contents can
never influence another partition's ranking (unlike a shared BM25 index, whose
IDF would leak across partitions).
"""

from __future__ import annotations

import re
from typing import Iterable, List, Optional, Sequence

from .memory_policy import query_terms, stem

SUMMARY_WEIGHT = 10.0
TOPIC_WEIGHT = 6.0
BODY_WEIGHT = 1.0

_WORD_RE = re.compile(r"[a-z0-9_]+")


def candidate_terms(query: str) -> Optional[List[str]]:
    """Substrings a memory must contain somewhere to score above zero.

    A memory scores only if some field contains one of these, so a database
    filter on them (summary, topic name, body) is a safe pre-filter:

    * a token scores by prefixing a word, and its stem is a prefix of the
      token, so the stem is a substring of that field;
    * a quoted phrase scores as a substring, so each of its ASCII word runs is
      a substring too -- and it lies inside one topic name, since names have no
      spaces and their hyphens are what the phrase's spaces matched.

    Returns ``[]`` when nothing in the query can score (only stopwords), and
    ``None`` when a phrase has no ASCII word run to filter on.
    """
    phrases, tokens = query_terms(query)
    terms: List[str] = []
    for phrase in phrases:
        runs = _WORD_RE.findall(phrase)
        if not runs:
            return None
        terms.append(max(runs, key=len))
    terms.extend(stem(token) for token in tokens)
    return list(dict.fromkeys(terms))


def _words(text: str) -> List[str]:
    return _WORD_RE.findall((text or "").lower())


def _token_hits(token: str, words: Sequence[str]) -> bool:
    stemmed = stem(token)
    for word in words:
        if word.startswith(token) or (stemmed != token and word.startswith(stemmed)):
            return True
    return False


def score_memory(
    query: str,
    summary: str,
    topics: Iterable[str],
    body: str = "",
    scope: str = "summary",
) -> float:
    """Relevance of one memory to ``query``; 0 means no match."""
    phrases, tokens = query_terms(query)
    if not phrases and not tokens:
        return 0.0
    summary_l = (summary or "").lower()
    topic_text = " ".join(t.replace("-", " ") for t in topics or [])
    topic_l = topic_text.lower()
    body_l = (body or "").lower() if scope == "full" else ""
    summary_words = _words(summary_l)
    topic_words = _words(topic_l)
    body_words = _words(body_l) if body_l else []
    score = 0.0
    for phrase in phrases:
        if phrase in summary_l:
            score += SUMMARY_WEIGHT
        if phrase in topic_l:
            score += TOPIC_WEIGHT
        if body_l and phrase in body_l:
            score += BODY_WEIGHT
    for token in tokens:
        if _token_hits(token, summary_words):
            score += SUMMARY_WEIGHT
        if _token_hits(token, topic_words):
            score += TOPIC_WEIGHT
        if body_words and _token_hits(token, body_words):
            score += BODY_WEIGHT
    return score
