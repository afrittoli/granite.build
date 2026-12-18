#!/bin/sh

# SPDX-License-Identifier: Apache-2.0

set -eu

limit=${GB_CONFIG_LIMIT:-10}
threshold=${GB_CONFIG_THRESHOLD:-0.5}
seed=${GB_CONFIG_SEED:-0}
output_dir=${GB_BASH_OUTPUT_DIR:-.}/results

mkdir -p "$output_dir"
python3 "$(dirname "$0")/score.py" "$limit" "$threshold" "$seed" "$output_dir"

echo "GB_ARTIFACT_ID:results GB_ARTIFACT_PATH:$output_dir"
