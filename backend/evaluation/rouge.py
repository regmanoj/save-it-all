"""Minimal ROUGE implementation used by the offline evaluation harness.

Why hand-rolled instead of ``rouge-score``?
  * no extra dependency in the service image,
  * a transparent, auditable definition of exactly what is measured,
  * deterministic output for tests.

Definitions used (stated explicitly because ROUGE variants differ):
  * Tokens are lowercased alphanumeric runs; punctuation is dropped and
    stopwords are **kept** (standard ROUGE behaviour).
  * ROUGE-N is the n-gram F1 with clipped counts.
  * ROUGE-L is the LCS-based F1 with beta = 1, i.e. the harmonic mean of
    LCS precision and recall.
  * Multiple references are handled by taking the maximum score against any
    single reference, following the common ROUGE convention.

These are lexical overlap metrics. They reward copying words from the source
and penalise paraphrase, so they measure "does the summary cover the reference
content", not readability or factual nuance.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Iterable, Sequence

_WORD_RE = re.compile(r"[a-z0-9]+")


def tokenize(text: str) -> list[str]:
    return _WORD_RE.findall((text or "").lower())


def _f1(overlap: int, candidate_length: int, reference_length: int) -> float:
    if candidate_length == 0 or reference_length == 0 or overlap == 0:
        return 0.0
    precision = overlap / candidate_length
    recall = overlap / reference_length
    return 2 * precision * recall / (precision + recall)


def rouge_n(candidate: str, reference: str, n: int = 1) -> float:
    """Clip-counted n-gram F1 between two texts."""
    candidate_tokens = tokenize(candidate)
    reference_tokens = tokenize(reference)
    if n <= 0:
        raise ValueError("n must be positive")

    candidate_ngrams = Counter(
        tuple(candidate_tokens[i : i + n])
        for i in range(len(candidate_tokens) - n + 1)
    )
    reference_ngrams = Counter(
        tuple(reference_tokens[i : i + n])
        for i in range(len(reference_tokens) - n + 1)
    )
    overlap = sum((candidate_ngrams & reference_ngrams).values())
    return _f1(overlap, sum(candidate_ngrams.values()), sum(reference_ngrams.values()))


def _lcs_length(left: Sequence[str], right: Sequence[str]) -> int:
    """Longest common subsequence length using O(min(n, m)) memory."""
    if len(left) < len(right):
        left, right = right, left
    previous = [0] * (len(right) + 1)
    for left_token in left:
        current = [0] * (len(right) + 1)
        for j, right_token in enumerate(right, start=1):
            if left_token == right_token:
                current[j] = previous[j - 1] + 1
            else:
                current[j] = max(previous[j], current[j - 1])
        previous = current
    return previous[-1]


def rouge_l(candidate: str, reference: str) -> float:
    """LCS-based ROUGE-L F1 (beta = 1)."""
    candidate_tokens = tokenize(candidate)
    reference_tokens = tokenize(reference)
    if not candidate_tokens or not reference_tokens:
        return 0.0
    lcs = _lcs_length(candidate_tokens, reference_tokens)
    precision = lcs / len(candidate_tokens)
    recall = lcs / len(reference_tokens)
    if precision + recall == 0:
        return 0.0
    return 2 * precision * recall / (precision + recall)


def score(candidate: str, references: Iterable[str]) -> dict[str, float]:
    """ROUGE-1/2/L F1, taking the best reference for each metric."""
    references = [reference for reference in references if reference]
    if not references:
        return {"rouge1": 0.0, "rouge2": 0.0, "rougeL": 0.0}

    return {
        "rouge1": max(rouge_n(candidate, reference, 1) for reference in references),
        "rouge2": max(rouge_n(candidate, reference, 2) for reference in references),
        "rougeL": max(rouge_l(candidate, reference) for reference in references),
    }
