#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Scenario 1: the step's contract catches bad config before anything launches.
#
# eval/toy-accuracy's definition.yaml gives its config a JSON Schema: limit is
# an integer of at least 1, and no other fields are allowed. A build that sets
# limit: -1 and a misspelt field fails validation with the field and the step
# named, and no job runs.
#
# Needs a released acme/eval-steps (scenario 3 has run at least once).
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

ORG=acme REPO=eval-steps
ensure_server
sync_mirror "$ORG" "$REPO"
sync_mirror "$ORG" "$REPO-releases"
version=$(latest_version "$ORG" "$REPO")
pin acme-eval "$ORG" "$REPO" "$version" "$(record_field "$ORG" "$REPO" "$version" commit)"

say "The step's contract: config fields, their types and limits, from definition.yaml in the catalogue."
show "sed -n '/^config:/,/^shared_files:/p' eval/toy-accuracy/definition.yaml"
sed -n '/^config:/,/^shared_files:/p' "$WORK/$ORG/$REPO/eval/toy-accuracy/definition.yaml" | sed '$d'

say "A build sets limit: -1 and misspells threshold as treshold."
build=$(build_file contracts '{limit: -1, treshold: 0.7}')
show "cat contracts.yaml   # the step:"
sed -n '/step_uri/,$p' "$build"

say "Validation rejects it before launch, naming the step and each bad field."
expect_fail "validation names limit and its minimum" 'config\.limit.*minimum of 1' \
  gb build validate -f "$build"
check "validation names the unknown field" grep -q "unknown field .treshold." <<<"$(gb build validate -f "$build" 2>&1 || true)"

say "Submitting it anyway gives the same errors; the build never starts a job."
before=$(find "$STATE_DIR/server/home/workdir" -maxdepth 1 -name 'llm-build-*' 2>/dev/null | wc -l)
out=$(gb build start -f "$build" 2>&1 || true)
show "gb build start -f contracts.yaml"
printf '%s\n' "$out" | shorten | grep -Ei 'limit|treshold|invalid|error' | head -6 || true
id=$(build_id_from "$out")
if [[ -n "$id" ]]; then
  st=$(wait_build "$id" 60)
  [[ "$st" == invalid || "$st" == failed ]] || fail "the build finished as $st"
fi
sleep 2
after=$(find "$STATE_DIR/server/home/workdir" -maxdepth 1 -name 'llm-build-*' 2>/dev/null | wc -l)
check "no job ran" test "$before" -eq "$after"
