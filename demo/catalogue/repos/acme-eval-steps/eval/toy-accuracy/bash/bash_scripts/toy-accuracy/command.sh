#!/bin/sh

# SPDX-License-Identifier: Apache-2.0

set -eu

# The launcher runs steps with a PATH-less environment and passes its own
# Python directory; put it first so python3 is the launcher's (>= 3.11).
export PATH="${LLMB_BASH_PYTHON_DIR:+$LLMB_BASH_PYTHON_DIR:}/usr/local/bin:/usr/bin:/bin"

limit=${GB_CONFIG_LIMIT:-10}
threshold=${GB_CONFIG_THRESHOLD:-0.5}
seed=${GB_CONFIG_SEED:-0}
output_dir=${GB_BASH_OUTPUT_DIR:-.}/results

mkdir -p "$output_dir"
python3 "$(dirname "$0")/score.py" "$limit" "$threshold" "$seed" "$output_dir"

echo "GB_ARTIFACT_ID:results GB_ARTIFACT_PATH:$output_dir"
