#!/bin/sh

# SPDX-License-Identifier: Apache-2.0

set -eu

# The launcher runs steps with a PATH-less environment and passes its own
# Python directory; put it first so python3 is the launcher's (>= 3.11).
export PATH="${LLMB_BASH_PYTHON_DIR:+$LLMB_BASH_PYTHON_DIR:}/usr/local/bin:/usr/bin:/bin"

rows=${GB_CONFIG_ROWS:-3}
output_dir=${GB_BASH_OUTPUT_DIR:-.}/data

mkdir -p "$output_dir"
python3 - "$rows" "$output_dir" <<'PY'
import csv
import random
import sys
from pathlib import Path

rows = int(sys.argv[1])
output_dir = Path(sys.argv[2])

rng = random.Random(0)
path = output_dir / "data.csv"
with path.open("w", encoding="utf-8", newline="") as handle:
    writer = csv.writer(handle)
    writer.writerow(["id", "value", "label"])
    for row_id in range(1, rows + 1):
        writer.writerow(
            [row_id, f"{rng.uniform(0.0, 1.0):.4f}", rng.choice(["cat", "dog"])]
        )
print(f"wrote {rows} rows to {path}")
PY

echo "GB_ARTIFACT_ID:data GB_ARTIFACT_PATH:$output_dir"
