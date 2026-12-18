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
python3 "$(dirname "$0")/score.py" "$limit" "$threshold" "$seed" "$output_dir"

echo "GB_ARTIFACT_ID:results GB_ARTIFACT_PATH:$output_dir"
