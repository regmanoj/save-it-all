"""Baselines used to judge the production extractive summariser.

``frequency_summary`` and ``frequency_keywords`` are the *previous*
implementation that shipped before the TextRank/MMR rewrite. They are kept
here verbatim so the evaluation can quantify the change instead of asserting
that the new algorithm is better.
"""

from __future__ import annotations

import math
from collections import Counter

import nlp


def lead_summary(text: str, title: str = "", max_sentences: int = 3, max_chars: int = 600) -> str:
    """Lead-k baseline: the first k sentences. A strong, hard-to-beat baseline."""
    sentences = nlp.split_sentences(nlp.clean_text(text))
    return nlp.trim_summary(" ".join(sentences[:max_sentences]), max_chars)


def frequency_summary(
    text: str,
    title: str = "",
    max_sentences: int = 3,
    max_chars: int = 600,
) -> str:
    """The legacy frequency-scored summariser, retained as a baseline."""
    body = nlp.clean_text(text)
    if not body:
        return ""

    sentences = nlp.split_sentences(body)
    if len(sentences) <= max_sentences:
        return nlp.trim_summary(body, max_chars)

    tokens = nlp.tokenise(body)
    if not tokens:
        return nlp.trim_summary(sentences[0], max_chars)

    counts = Counter(tokens)
    peak = max(counts.values())
    weights = {word: count / peak for word, count in counts.items()}
    title_words = set(nlp.tokenise(title))

    scored: list[tuple[float, int]] = []
    for index, sentence in enumerate(sentences):
        words = nlp.tokenise(sentence)
        if not words:
            continue
        score = sum(weights.get(word, 0.0) for word in words) / math.sqrt(len(words))
        if title_words:
            score += 0.15 * len(title_words.intersection(words))
        score += max(0.0, 0.1 - index * 0.005)
        scored.append((score, index))

    chosen = sorted(index for _, index in sorted(scored, reverse=True)[:max_sentences])
    return nlp.trim_summary(" ".join(sentences[index] for index in chosen), max_chars)


def frequency_keywords(text: str, limit: int = 8) -> list[str]:
    """The legacy raw-frequency keyword extractor, retained as a baseline."""
    tokens = nlp.tokenise(text)
    if not tokens:
        return []

    unigrams = Counter(tokens)
    bigrams: Counter[str] = Counter()
    for left, right in zip(tokens, tokens[1:]):
        if left == right:
            continue
        bigrams[f"{left} {right}"] += 1

    scores: dict[str, float] = {word: count for word, count in unigrams.items()}
    for phrase, count in bigrams.items():
        if count > 1:
            scores[phrase] = count * 1.6

    ranked = sorted(
        scores.items(),
        key=lambda item: (item[1], len(item[0].split())),
        reverse=True,
    )

    keywords: list[str] = []
    for keyword, _ in ranked:
        if keyword in nlp.GENERIC_TAGS:
            continue
        parts = set(keyword.split())
        if any(parts <= set(existing.split()) for existing in keywords):
            continue
        keywords.append(keyword)
        if len(keywords) >= limit:
            break
    return keywords
