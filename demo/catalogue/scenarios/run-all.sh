#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# run-all.sh -- run every scenario in order and print a summary.
# Scenario 3 releases a new version on each run; the others use the latest.
set -uo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
order=(03-release 01-contracts 02-dev-pins 04-pin-and-run 05-refused 06-restricted 11-shared-code 21-step-release 22-accept-and-gate 23-recipe-lock)
results=()
status=0
for name in "${order[@]}"; do
  printf '\n===== %s =====\n' "$name"
  if bash "$here/$name.sh"; then
    results+=("PASS $name")
  else
    results+=("FAIL $name")
    status=1
  fi
done
printf '\n===== summary =====\n'
printf '%s\n' "${results[@]}"
exit "$status"
