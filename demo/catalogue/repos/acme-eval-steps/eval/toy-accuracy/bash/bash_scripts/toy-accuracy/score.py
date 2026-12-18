#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Toy accuracy scorer for the acme-eval demo catalogue."""

import json
import random
import sys
from pathlib import Path


def main() -> None:
    """Generate synthetic scores and write the accuracy report."""
    limit = int(sys.argv[1])
    threshold = float(sys.argv[2])
    seed = int(sys.argv[3])
    output_dir = Path(sys.argv[4])

    rng = random.Random(seed)
    scores = [rng.random() for _ in range(limit)]
    correct = sum(1 for score in scores if score > threshold)
    accuracy = correct / limit

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "results.json").write_text(
        json.dumps(
            {
                "accuracy": accuracy,
                "limit": limit,
                "threshold": threshold,
                "seed": seed,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"accuracy={accuracy:.2f} ({correct}/{limit})")


if __name__ == "__main__":
    main()
