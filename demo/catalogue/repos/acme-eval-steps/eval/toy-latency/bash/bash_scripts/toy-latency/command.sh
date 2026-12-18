#!/bin/sh

# SPDX-License-Identifier: Apache-2.0

set -eu

# The launcher runs steps with a PATH-less environment and passes its own
# Python directory; put it first so python3 is the launcher's (>= 3.11).
export PATH="${LLMB_BASH_PYTHON_DIR:+$LLMB_BASH_PYTHON_DIR:}/usr/local/bin:/usr/bin:/bin"

requests=${GB_CONFIG_REQUESTS:-5}
output_dir=${GB_BASH_OUTPUT_DIR:-.}/results

# Shared code: next to bash_scripts/ when the server launches the step (it
# copies the definition's shared_files there), or at the catalogue root when
# the script runs from a checkout of the catalogue.
here=$(cd "$(dirname "$0")" && pwd)
for candidate in "$here/../../shared" "$here/../../../../../shared"; do
  if [ -d "$candidate/acme_eval" ]; then
    PYTHONPATH="$(cd "$candidate" && pwd)${PYTHONPATH:+:$PYTHONPATH}"
    export PYTHONPATH
    break
  fi
done

mkdir -p "$output_dir"
python3 - "$requests" "$output_dir" <<'PY2'
import random
import sys
from pathlib import Path

from acme_eval.report import percentile, write_report

requests = int(sys.argv[1])
output_dir = Path(sys.argv[2])

# A fixed seed keeps the demo output stable from run to run.
rng = random.Random(0)
latencies = sorted(rng.uniform(10.0, 100.0) for _ in range(requests))
p50 = percentile(latencies, 0.50)
p95 = percentile(latencies, 0.95)
write_report(output_dir, "eval/toy-latency", {"requests": requests, "p50_ms": p50, "p95_ms": p95})
print(f"p50={p50:.1f}ms p95={p95:.1f}ms (requests={requests})")
PY2

echo "GB_ARTIFACT_ID:results GB_ARTIFACT_PATH:$output_dir"
