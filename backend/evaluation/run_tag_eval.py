#!/usr/bin/env python3
"""Evaluate keyword/tag extraction quality against reference tags."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import nlp


def load_samples() -> list[dict]:
    path = Path(__file__).parent / "data" / "summarisation_samples.json"
    with path.open() as f:
        return json.load(f)


def jaccard(set_a: set[str], set_b: set[str]) -> float:
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def evaluate() -> None:
    samples = load_samples()
    results = []

    for sample in samples:
        text = sample["text"]
        title = sample["title"]
        reference_tags = set(sample["tags"])

        # Extract keywords using our pipeline
        extracted = nlp.extract_keywords(f"{title}\n{text}", limit=10)
        extracted_set = set(extracted)

        j = jaccard(reference_tags, extracted_set)

        results.append(
            {
                "id": sample["id"],
                "reference_tags": sorted(reference_tags),
                "extracted_tags": extracted,
                "jaccard": round(j, 4),
                "precision": round(len(reference_tags & extracted_set) / len(extracted_set) if extracted_set else 0, 4),
                "recall": round(len(reference_tags & extracted_set) / len(reference_tags) if reference_tags else 0, 4),
            }
        )

    print(f"{'ID':<30} {'Jaccard':>7} {'Precision':>9} {'Recall':>7}")
    print("-" * 60)
    for r in results:
        print(f"{r['id']:<30} {r['jaccard']:>7.4f} {r['precision']:>9.4f} {r['recall']:>7.4f}")
        print(f"  Ref: {r['reference_tags']}")
        print(f"  Ext: {r['extracted_tags']}")

    n = len(results)
    avg_j = sum(r["jaccard"] for r in results) / n
    avg_p = sum(r["precision"] for r in results) / n
    avg_r = sum(r["recall"] for r in results) / n
    print("-" * 60)
    print(f"{'AVERAGE':<30} {avg_j:>7.4f} {avg_p:>9.4f} {avg_r:>7.4f}")

    output_path = Path(__file__).parent / "tag_results.json"
    with output_path.open("w") as f:
        json.dump(results, f, indent=2)
    print(f"\nDetailed results saved to {output_path}")


if __name__ == "__main__":
    evaluate()