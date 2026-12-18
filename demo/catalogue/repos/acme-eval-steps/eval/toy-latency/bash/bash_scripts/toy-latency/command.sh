#!/bin/sh

# SPDX-License-Identifier: Apache-2.0

set -eu

# The launcher runs steps with a PATH-less environment and passes its own
# Python directory; put it first so python3 is the launcher's (>= 3.11).
export PATH="${LLMB_BASH_PYTHON_DIR:+$LLMB_BASH_PYTHON_DIR:}/usr/local/bin:/usr/bin:/bin"

requests=${GB_CONFIG_REQUESTS:-5}
output_dir=${GB_BASH_OUTPUT_DIR:-.}/results

mkdir -p "$output_dir"
python3 - "$requests" "$output_dir" <<'PY'
import json
import random
import sys
from pathlib import Path

requests = int(sys.argv[1])
output_dir = Path(sys.argv[2])

# A fixed seed keeps the demo output stable from run to run.
rng = random.Random(0)
latencies = sorted(rng.uniform(10.0, 100.0) for _ in range(requests))


def percentile(values, fraction):
    index = round(fraction * (len(values) - 1))
    return values[max(0, min(len(values) - 1, index))]


p50 = percentile(latencies, 0.50)
p95 = percentile(latencies, 0.95)

output_dir.mkdir(parents=True, exist_ok=True)
(output_dir / "results.json").write_text(
    json.dumps({"requests": requests, "p50_ms": p50, "p95_ms": p95}) + "\n",
    encoding="utf-8",
)
print(f"p50={p50:.1f}ms p95={p95:.1f}ms (requests={requests})")
PY

echo "GB_ARTIFACT_ID:results GB_ARTIFACT_PATH:$output_dir"
