#!/usr/bin/env python3
"""Run ROUGE evaluation of the summarisation pipeline against reference samples."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from evaluation.rouge import score
from tasks import summarization


def load_samples() -> list[dict]:
    path = Path(__file__).parent / "data" / "summarisation_samples.json"
    with path.open() as f:
        return json.load(f)


def evaluate() -> None:
    samples = load_samples()
    results = []

    for sample in samples:
        text = sample["text"]
        title = sample["title"]
        references = sample["references"]

        # Run through our summarisation pipeline (extractive fallback since no API key)
        result = summarization.summarise(text, title=title, max_sentences=3)

        rouge = score(result["summary"], references)

        results.append(
            {
                "id": sample["id"],
                "title": title,
                "method": result["method"],
                "summary": result["summary"],
                "tags": result["tags"],
                "rouge1": round(rouge["rouge1"], 4),
                "rouge2": round(rouge["rouge2"], 4),
                "rougeL": round(rouge["rougeL"], 4),
            }
        )

    # Print results
    print(f"{'ID':<30} {'Method':<12} {'R-1':>6} {'R-2':>6} {'R-L':>6}")
    print("-" * 70)
    for r in results:
        print(f"{r['id']:<30} {r['method']:<12} {r['rouge1']:>6.4f} {r['rouge2']:>6.4f} {r['rougeL']:>6.4f}")

    # Averages
    n = len(results)
    avg_r1 = sum(r["rouge1"] for r in results) / n
    avg_r2 = sum(r["rouge2"] for r in results) / n
    avg_rl = sum(r["rougeL"] for r in results) / n
    print("-" * 70)
    print(f"{'AVERAGE':<30} {'':<12} {avg_r1:>6.4f} {avg_r2:>6.4f} {avg_rl:>6.4f}")

    # Save detailed results
    output_path = Path(__file__).parent / "results.json"
    with output_path.open("w") as f:
        json.dump(results, f, indent=2)
    print(f"\nDetailed results saved to {output_path}")


if __name__ == "__main__":
    evaluate()