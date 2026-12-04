"""Deterministic, dependency-free NLP for the SaveIt enrichment pipeline.

This module has two jobs:

1. normalise whatever an LLM returns before it is persisted, and
2. provide an offline extractive summariser/keyword extractor for when the
   Gemini key is missing, the request fails, or the response is unusable.

Design constraints
------------------
* **Deterministic.** The same input must always produce the same output, which
  keeps tests meaningful and lets us cache/re-run enrichment safely.
* **No model downloads / no optional dependencies.** Workers must not need
  100 MB of embeddings or a GPU just to process a bookmark.
* **Bounded work.** Summarising is O(n^2) in the number of sentences; inputs
  are capped at ``MAX_GRAPH_SENTENCES`` to keep a Celery worker responsive.

Algorithms (see ``docs/nlp.md`` for the full write-up and evaluation):

* Summarisation: TF-IDF sentence vectors -> cosine similarity graph ->
  TextRank (PageRank) sentence centrality -> Maximal Marginal Relevance (MMR)
  selection to avoid repeating the same point.
* Keywords: within-document TF-IDF over sentence "documents", plus a boosted
  phrase (bigram) signal. Low-IDF boilerplate and generic words are dropped.

These are heuristics, not a learned summariser. They are used only as a
fallback and as a safety net; measured quality and known limitations are
documented rather than implied.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Iterable, Sequence
from urllib.parse import urlparse

# Words that carry no signal for keyword extraction. Kept as a frozenset so the
# membership checks in the hot loops stay O(1).
STOPWORDS = frozenset(
    """
a about above after again against all also am an and any are aren't as at be
because been before being below between both but by can can't cannot could
couldn't did didn't do does doesn't doing don't down during each few for from
further had hadn't has hasn't have haven't having he he'd he'll he's her here
here's hers herself him himself his how how's i i'd i'll i'm i've if in into is
isn't it it's its itself just let's me more most mustn't my myself no nor not
of off on once only or other ought our ours ourselves out over own same shan't
she she'd she'll she's should shouldn't so some such than that that's the their
theirs them themselves then there there's these they they'd they'll they're
they've this those through to too under until up very was wasn't we we'd we'll
we're we've were weren't what what's when when's where where's which while who
who's whom why why's will with won't would wouldn't you you'd you'll you're
you've your yours yourself yourselves
""".split()
)

# Common English words that make useless tags ("new", "get", "one", ...).
GENERIC_TAGS = frozenset(
    """
about after again all also article articles best blog blogs day does done
everything first get going good great here how into its just know last latest
like make many more most much need new news next now one only other our out
over post posts read really right say says see show still stuff take than that
the their them then there these thing things think this those time today very
want way week well what when where which while who why will with work world
would year you your
""".split()
)

MAX_TAG_LENGTH = 30
MAX_TAGS = 8
WORDS_PER_MINUTE = 220

# --- Extractive summarisation hyperparameters ------------------------------
# Standard TextRank damping factor (Brin & Page 1998); 0.85 converges fast and
# avoids over-weighting long feedback loops in the sentence graph.
TEXTRANK_DAMPING = 0.85
TEXTRANK_MAX_ITERATIONS = 100
TEXTRANK_TOLERANCE = 1e-6
# MMR trade-off: 1.0 = relevance only, 0.0 = diversity only. 0.7 is the value
# used in the original MMR paper's retrieval experiments and keeps the summary
# focused while removing near-duplicate sentences.
MMR_LAMBDA = 0.7
# Sentence relevance is mostly graph centrality; titles get a small prior
# because they state the document's subject, not because they are authoritative.
TITLE_RELEVANCE_WEIGHT = 0.1
# Hard cap on graph size: 200 sentences ~ a 20k character article. Beyond that
# the O(n^2) similarity matrix starts costing more than it adds.
MAX_GRAPH_SENTENCES = 200

_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’\-]*")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n{2,}")
_WHITESPACE_RE = re.compile(r"\s+")
_TAG_SEPARATOR_RE = re.compile(r"[^a-z0-9]+")

_VIDEO_DOMAINS = (
    "youtube.com",
    "youtu.be",
    "vimeo.com",
    "dailymotion.com",
    "twitch.tv",
    "tiktok.com",
)
_SOCIAL_DOMAINS = ("twitter.com", "x.com")
_AUDIO_DOMAINS = (
    "soundcloud.com",
    "open.spotify.com",
    "podcasts.apple.com",
    "anchor.fm",
)
_ARTICLE_EXTENSIONS = (".pdf", ".doc", ".docx")


# ---------------------------------------------------------------------------
# Text cleaning
# ---------------------------------------------------------------------------
def clean_text(text: str | None, max_chars: int | None = None) -> str:
    """Collapse whitespace, drop control characters and optionally truncate.

    Truncation happens on a word boundary so we never hand the model half a
    word (or an HTML entity) and the stored summary does not end mid-token.
    """
    if not text:
        return ""

    cleaned = _WHITESPACE_RE.sub(" ", str(text)).strip()
    if max_chars is not None and len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars + 1]
        cut = cleaned.rfind(" ")
        cleaned = cleaned[:cut] if cut > max_chars * 0.8 else cleaned[:max_chars]
        cleaned = cleaned.rstrip(" ,;:-")
    return cleaned


def word_count(text: str | None) -> int:
    """Number of whitespace separated tokens (cheap, no regex needed)."""
    return len(text.split()) if text else 0


def reading_time_minutes(text: str | None, words_per_minute: int = WORDS_PER_MINUTE) -> int:
    """Estimated reading time in whole minutes, 0 for empty text.

    Uses 220 wpm, the middle of the 200-250 wpm range commonly reported for
    adult silent reading of English prose. It is a rough display estimate, not
    a measured reading speed.
    """
    words = word_count(text)
    if words == 0:
        return 0
    return max(1, math.ceil(words / max(1, words_per_minute)))


# ---------------------------------------------------------------------------
# Sentences & tokens
# ---------------------------------------------------------------------------
def split_sentences(text: str) -> list[str]:
    """Split text into sentences/lines, dropping fragments with no content.

    Assumption: sentence-final punctuation followed by whitespace is a reliable
    boundary. This deliberately does **not** handle abbreviations
    ("Dr. Smith") or decimals; over-splitting costs a little summary quality
    but never corrupts the stored data.
    """
    if not text:
        return []
    parts = _SENTENCE_SPLIT_RE.split(text)
    return [part.strip() for part in parts if len(part.strip()) > 2]


def tokenise(text: str, *, keep_stopwords: bool = False, min_length: int = 3) -> list[str]:
    """Lowercase word tokens, optionally filtered by stopwords and length.

    Assumption: case folding is sufficient for English; we do **not** stem or
    lemmatise because that requires either a large model or error-prone rules.
    Consequences: "battery" and "batteries" are different terms, which slightly
    under-weights repeated concepts.
    """
    tokens: list[str] = []
    for match in _WORD_RE.finditer(text or ""):
        token = match.group(0).lower().strip("'-’")
        if len(token) < min_length or token.isdigit():
            continue
        if not keep_stopwords and token in STOPWORDS:
            continue
        tokens.append(token)
    return tokens


def trim_summary(summary: str, max_chars: int = 600) -> str:
    """Trim an overlong summary on a word boundary."""
    if len(summary) <= max_chars:
        return summary
    cut = summary.rfind(" ", 0, max_chars)
    trimmed = summary[:cut] if cut > 0 else summary[:max_chars]
    return trimmed.rstrip(" ,;:-") + "…"


# ---------------------------------------------------------------------------
# Vectorisation helpers (TF-IDF over sentences)
# ---------------------------------------------------------------------------
def _term_idf(token_lists: Sequence[Sequence[str]]) -> dict[str, float]:
    """Smoothed inverse document frequency, with each sentence as a document.

    ``idf(t) = ln((1 + N) / (1 + df(t))) + 1`` guarantees a positive weight
    even for terms that occur in every sentence, so a term that is everywhere
    is down-weighted relative to a rare, topical one rather than dropped.
    """
    total = len(token_lists)
    if total == 0:
        return {}
    document_frequency = Counter()
    for tokens in token_lists:
        document_frequency.update(set(tokens))
    return {
        term: math.log((1 + total) / (1 + frequency)) + 1.0
        for term, frequency in document_frequency.items()
    }


def _tfidf_vectors(token_lists: Sequence[Sequence[str]]) -> list[dict[str, float]]:
    """L2-normalised sublinear TF-IDF vectors for each sentence.

    Sublinear TF (``1 + log(tf)``) prevents one repeated word from dominating a
    long sentence; cosine similarity of normalised vectors is then a plain dot
    product. Sentences with no in-vocabulary terms become zero vectors and have
    similarity 0 to everything.
    """
    idf = _term_idf(token_lists)
    vectors: list[dict[str, float]] = []
    for tokens in token_lists:
        counts = Counter(tokens)
        vector = {
            term: (1 + math.log(count)) * idf.get(term, 0.0)
            for term, count in counts.items()
        }
        norm = math.sqrt(sum(weight * weight for weight in vector.values()))
        vectors.append(
            {term: weight / norm for term, weight in vector.items()} if norm else {}
        )
    return vectors


def _cosine(left: dict[str, float], right: dict[str, float]) -> float:
    """Cosine similarity of two L2-normalised sparse vectors."""
    if not left or not right:
        return 0.0
    if len(left) > len(right):
        left, right = right, left
    return sum(weight * right.get(term, 0.0) for term, weight in left.items())


def _similarity_matrix(vectors: Sequence[dict[str, float]]) -> list[list[float]]:
    """Symmetric sentence-similarity graph with a zero diagonal."""
    size = len(vectors)
    similarity = [[0.0] * size for _ in range(size)]
    for i in range(size):
        for j in range(i + 1, size):
            value = _cosine(vectors[i], vectors[j])
            similarity[i][j] = similarity[j][i] = value
    return similarity


def _textrank_scores(
    similarity: Sequence[Sequence[float]],
    *,
    damping: float = TEXTRANK_DAMPING,
    max_iterations: int = TEXTRANK_MAX_ITERATIONS,
    tolerance: float = TEXTRANK_TOLERANCE,
) -> list[float]:
    """Weighted PageRank centrality of sentences over the similarity graph.

    ``score(j) = (1 - d)/N + d * sum_i (w_ij / out_i) * score(i)``

    Isolated sentences (no shared vocabulary with anything) redistribute their
    mass uniformly instead of leaking it, which is what the dangling-node
    handling below does. Iteration stops when the L1 change falls below
    ``tolerance`` (or after ``max_iterations``), so results are deterministic.
    """
    size = len(similarity)
    if size == 0:
        return []
    if size == 1:
        return [1.0]

    out_strength = [sum(row) for row in similarity]
    scores = [1.0 / size] * size

    for _ in range(max_iterations):
        updated = [(1.0 - damping) / size] * size
        for i in range(size):
            if scores[i] == 0.0:
                continue
            if out_strength[i] > 0:
                share = damping * scores[i] / out_strength[i]
                for j, weight in enumerate(similarity[i]):
                    if weight:
                        updated[j] += share * weight
            else:
                share = damping * scores[i] / size
                for j in range(size):
                    updated[j] += share

        delta = sum(abs(updated[i] - scores[i]) for i in range(size))
        scores = updated
        if delta < tolerance:
            break

    return scores


def _mmr_select(
    relevance: Sequence[float],
    similarity: Sequence[Sequence[float]],
    count: int,
    *,
    lambda_: float = MMR_LAMBDA,
) -> list[int]:
    """Maximal Marginal Relevance selection.

    Greedy: pick the sentence with the best ``lambda * relevance -
    (1 - lambda) * max_similarity_to_selected``. Deterministic ties are broken
    by the lowest sentence index because candidates are visited in order with a
    strict improvement check.
    """
    size = len(relevance)
    count = max(0, min(count, size))
    selected: list[int] = []
    remaining = set(range(size))

    while remaining and len(selected) < count:
        best_index: int | None = None
        best_score = -math.inf
        for index in sorted(remaining):
            redundancy = max(
                (similarity[index][chosen] for chosen in selected), default=0.0
            )
            score = lambda_ * relevance[index] - (1.0 - lambda_) * redundancy
            if best_index is None or score > best_score + 1e-12:
                best_index, best_score = index, score
        selected.append(best_index)  # type: ignore[arg-type]
        remaining.discard(best_index)  # type: ignore[arg-type]

    return selected


# ---------------------------------------------------------------------------
# Extractive summarisation
# ---------------------------------------------------------------------------
def extractive_summary(
    text: str,
    *,
    title: str = "",
    max_sentences: int = 3,
    max_chars: int = 600,
    mmr_lambda: float = MMR_LAMBDA,
) -> str:
    """Return an extractive summary of ``text``.

    Pipeline: TF-IDF sentence vectors -> cosine graph -> TextRank centrality ->
    MMR selection -> original document order. Sentences are returned verbatim;
    no rewriting happens, so the summary cannot hallucinate facts.

    This assumes a single coherent document. Site boilerplate, comment threads
    or multi-topic pages will produce a summary of the dominant topic, which is
    why content extraction filters boilerplate before this runs.
    """
    body = clean_text(text)
    if not body or max_sentences <= 0:
        return ""

    sentences = split_sentences(body)
    if len(sentences) <= max_sentences:
        return trim_summary(body, max_chars)

    candidates = sentences[:MAX_GRAPH_SENTENCES]
    token_lists = [tokenise(sentence) for sentence in candidates]
    usable = [index for index, tokens in enumerate(token_lists) if tokens]
    if not usable:
        return trim_summary(candidates[0], max_chars)

    vectors = _tfidf_vectors([token_lists[index] for index in usable])
    similarity = _similarity_matrix(vectors)
    ranks = _textrank_scores(similarity)
    peak = max(ranks) if ranks else 0.0
    relevance = [rank / peak if peak > 0 else 0.0 for rank in ranks]

    # Small prior for sentences that share vocabulary with the title.
    title_terms = set(tokenise(title))
    if title_terms and TITLE_RELEVANCE_WEIGHT > 0:
        for position, index in enumerate(usable):
            sentence_terms = set(token_lists[index])
            coverage = len(title_terms & sentence_terms) / len(title_terms)
            relevance[position] = (
                (1 - TITLE_RELEVANCE_WEIGHT) * relevance[position]
                + TITLE_RELEVANCE_WEIGHT * coverage
            )

    selected = _mmr_select(
        relevance, similarity, max_sentences, lambda_=mmr_lambda
    )
    chosen = sorted(usable[position] for position in selected)
    summary = " ".join(candidates[index] for index in chosen)
    return trim_summary(summary, max_chars)


# ---------------------------------------------------------------------------
# Keyword extraction & tags
# ---------------------------------------------------------------------------
def extract_keywords(text: str, *, limit: int = MAX_TAGS) -> list[str]:
    """Rank unigrams and bigrams with within-document IDF.

    Each sentence acts as a "document" for document frequency, so words that
    appear in many sentences (boilerplate, generic verbs) are down-weighted,
    while topical, concentrated terms rise. Bigrams that occur more than once
    get a 1.2x boost because phrases make better tags than isolated words.

    Assumptions: English stopword list; exact-match terms (no stemming);
    frequency/IDF is a proxy for topicality, not semantic importance.
    """
    body = clean_text(text)
    if not body:
        return []

    sentences = split_sentences(body) or [body]
    token_lists = [tokenise(sentence) for sentence in sentences]
    non_empty = [tokens for tokens in token_lists if tokens]
    if not non_empty:
        return []

    idf = _term_idf(non_empty)
    unigram_counts: Counter[str] = Counter()
    bigram_counts: Counter[str] = Counter()
    for tokens in non_empty:
        unigram_counts.update(tokens)
        for left, right in zip(tokens, tokens[1:]):
            if left != right:
                bigram_counts[f"{left} {right}"] += 1

    scores: dict[str, float] = {
        term: (1 + math.log(count)) * idf.get(term, 0.0)
        for term, count in unigram_counts.items()
    }
    for phrase, count in bigram_counts.items():
        words = phrase.split()
        mean_idf = sum(idf.get(word, 0.0) for word in words) / len(words)
        scores[phrase] = 1.2 * mean_idf * (1 + math.log(count))

    ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))

    keywords: list[str] = []
    for keyword, _ in ranked:
        if keyword in GENERIC_TAGS:
            continue
        parts = set(keyword.split())
        # Skip a tag already covered by a selected phrase ("learning" after
        # "machine learning") and vice versa.
        if any(parts <= set(existing.split()) for existing in keywords):
            continue
        keywords.append(keyword)
        if len(keywords) >= limit:
            break
    return keywords


def normalise_tag(tag: str) -> str:
    """Normalise one tag to a lowercase, hyphen-separated slug."""
    cleaned = _TAG_SEPARATOR_RE.sub("-", str(tag or "").strip().lower())
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    if len(cleaned) > MAX_TAG_LENGTH:
        cleaned = cleaned[:MAX_TAG_LENGTH].strip("-")
    if len(cleaned) < 2 or cleaned.isdigit() or cleaned in STOPWORDS:
        return ""
    return cleaned


def normalise_tags(tags: Iterable[str] | str | None, *, limit: int = MAX_TAGS) -> list[str]:
    """Normalise, deduplicate and cap a collection of tags, preserving order."""
    if not tags:
        return []
    if isinstance(tags, str):
        tags = [tags]

    normalised: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        cleaned = normalise_tag(tag)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            normalised.append(cleaned)
        if len(normalised) >= limit:
            break
    return normalised


# ---------------------------------------------------------------------------
# Content type detection
# ---------------------------------------------------------------------------
def domain_of(url: str | None) -> str:
    """Return the lowercased hostname for a URL, or an empty string."""
    if not url:
        return ""
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def site_label(url: str | None) -> str:
    """Short human friendly site name used as the first tag ("youtube").

    Assumption: the left-most label is the recognisable site name. This is
    deliberately simple and wrong for hosts like ``news.example.com``; the tag
    is cosmetic and user-editable.
    """
    host = domain_of(url)
    if not host:
        return ""
    labels = host.removeprefix("www.").split(".")
    return labels[0] if labels and labels[0] else ""


def _matches_domain(host: str, domains: Sequence[str]) -> bool:
    return any(host == domain or host.endswith(f".{domain}") for domain in domains)


def detect_content_type(
    url: str = "",
    *,
    save_type: str = "",
    content_type: str = "",
    text: str = "",
) -> str:
    """Classify a saved item as note/article/video/tweet/audio/document.

    An explicit ``note`` always wins because notes are created in the app and
    have no URL. Everything unknown falls back to ``article`` so the UI always
    has a renderable type. Classification is domain/path based, not learned, so
    a YouTube link to a podcast is still a "video".
    """
    explicit = (content_type or "").strip().lower()
    if explicit == "note" or save_type == "note":
        return "note"
    if explicit in {"article", "video", "tweet", "audio", "document"}:
        return explicit

    host = domain_of(url)
    path = urlparse(url).path.lower() if url else ""

    if host and _matches_domain(host, _VIDEO_DOMAINS):
        return "video"
    if host and _matches_domain(host, _SOCIAL_DOMAINS):
        return "tweet"
    if host and _matches_domain(host, _AUDIO_DOMAINS):
        return "audio"
    if path.endswith(_ARTICLE_EXTENSIONS):
        return "document"
    return "article"


def summarise_locally(
    text: str,
    *,
    title: str = "",
    max_sentences: int = 3,
) -> str:
    """Convenience wrapper used by the summarisation fallback."""
    return extractive_summary(text, title=title, max_sentences=max_sentences)
