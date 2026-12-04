# Architecture Decision Record: ML/NLP Pipeline for Content Enrichment

**Status**: Accepted
**Date**: 2026-12-04
**Deciders**: ML Engineering Team

---

## Context

SaveIt needs to automatically enrich saved links (articles, videos, notes) with:
1. **Summaries** — 2-3 sentence overview of content
2. **Tags** — 3-5 descriptive keywords for organization
3. **Metadata** — Reading time, word count, content type classification

Constraints:
- Must work offline (no API key) as a fallback
- Must be deterministic for testing/reproducibility
- No model downloads or GPU dependencies in workers
- Celery workers must stay responsive (bounded compute)
- Privacy-friendly: no content sent to third parties unless user configures LLM

---

## Decision

### Primary Pipeline (Fallback — Always Available)

**Extractive Summarization** via TextRank + MMR:
- TF-IDF sentence vectors → cosine similarity graph → PageRank centrality → Maximal Marginal Relevance selection
- Returns verbatim sentences from source (no hallucination)
- Hyperparameters: damping=0.85, λ=0.7, max 200 sentences graph cap

**Keyword Extraction**:
- Within-document TF-IDF over sentence "documents"
- Unigrams + bigrams (1.2× boost for repeated bigrams)
- Stopword/generic-tag filtering, deduplication by subset containment

**Content Type Detection**:
- Domain-based rules (YouTube→video, X/Twitter→tweet, PDF→document, etc.)
- Explicit `save_type=note` always wins

### Optional Enhancement (When Configured)

**LLM Summarization** (Gemini 2.0 Flash):
- System instruction enforces JSON output: `{summary, tags}`
- Temperature 0.2, max 512 tokens, response_mime_type=application/json
- Retries once on transient failure, then falls back to extractive
- Only invoked when `GEMINI_API_KEY` set AND content ≥ 80 chars

### Orchestration

- Celery task `enrich_link_task` runs async per link
- Status flow: `pending → processing → completed|failed`
- Idempotent: re-running refreshes enrichment
- 5-minute stale-processing detection for crashed workers

---

## Consequences

### Positive
- **Zero external deps** for core pipeline — works in air-gapped deployments
- **Deterministic** — same input → same output, enabling caching and regression tests
- **No hallucination** — extractive summaries only reuse source sentences
- **Fast** — O(n²) capped at 200 sentences (~20k chars), typically <500ms
- **Auditable** — ROUGE evaluation harness (`evaluation/run_eval.py`) quantifies quality

### Negative
- **Extractive quality ceiling** — ROUGE-1 ~0.31 vs human references (typical for extractive)
- **No paraphrasing** — summaries preserve original phrasing, may be verbose
- **English-centric** — stopword list, tokenization, heuristics tuned for English
- **LLM cost/latency** — when enabled, adds ~2s latency and API cost per link

### Risks & Mitigations
| Risk | Mitigation |
|------|------------|
| LLM prompt injection | System instruction + output validation + content treated as data |
| Quota exhaustion | Fallback to extractive on any error; retry once only |
| Worker OOM on long pages | 3MB HTML cap, 100k char text cap, 200 sentence graph cap |
| Stale "processing" links | 5-minute timeout check in API before re-queueing |

---

## Evaluation Baseline

Current extractive scores (6 diverse samples):
| Metric | Score |
|--------|-------|
| ROUGE-1 | 0.306 |
| ROUGE-2 | 0.099 |
| ROUGE-L | 0.225 |
| Tag Jaccard | 0.107 |

Run evaluation:
```bash
cd backend && python evaluation/run_eval.py
cd backend && python evaluation/run_tag_eval.py
```

---

## Alternatives Considered

| Approach | Rejected Because |
|----------|------------------|
| `transformers` + `facebook/bart-large-cnn` | 400MB model, GPU preferred, non-deterministic |
| `sumy` (Luhn/LSA/LexRank) | Unmaintained, less control over MMR diversity |
| OpenAI GPT-4o-mini | Cost, latency, requires API key, no offline mode |
| Pure LLM (no fallback) | Fragile — quota, network, auth failures break enrichment |

---

## Follow-up

- [ ] Add multilingual stopword lists if international usage grows
- [ ] Consider `rouge-score` pkg for official ROUGE-L (current impl is LCS β=1)
- [ ] Profile worker latency on 10k+ char articles; tune `MAX_GRAPH_SENTENCES` if needed