#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Scenario 4: pin a release in a space and run a build from it.
#
# The space pins the latest acme/eval-steps release by version and commit. The
# build names the step in the qualified form
# space://steps/acme-eval:eval/toy-accuracy@1, with the catalogue's record name.
# The server fetches the pinned commit, verifies the signed record, validates
# the config against the step's contract and runs the step. The build's lineage
# records which release ran and who signed it.
#
# Run scenario 3 first: it releases the content this scenario runs.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

ORG=acme REPO=eval-steps
ensure_server
sync_mirror "$ORG" "$REPO"
sync_mirror "$ORG" "$REPO-releases"
version=$(latest_version "$ORG" "$REPO")
commit=$(record_field "$ORG" "$REPO" "$version" commit)

say "The space pins acme-eval $version at its released commit. (gb catalogue add comes later; here the pin is written into space.yaml.)"
pin acme-eval "$ORG" "$REPO" "$version" "$commit"
show_pin

say "The build names the catalogue and the step, with a major version: acme-eval:eval/toy-accuracy@1."
build=$(build_file pin-and-run '{limit: 20, threshold: 0.7}')
show "cat pin-and-run.yaml"
sed "s|$STATE_DIR|.state|g" "$build"

id=$(start_build "$build") || fail "the build was not submitted"
st=$(wait_build "$id")
[[ "$st" == success ]] || fail "the build finished as $st"
ok "the build ran"

say "The step wrote the configured values into its report."
show "cat results.json"
results_json "$id" || fail "no results.json for build $id"
check "the step received limit 20 and threshold 0.7" \
  gb_python -c 'import json,sys; r=json.loads(sys.argv[1]); sys.exit(0 if (r["limit"], r["threshold"]) == (20, 0.7) else 1)' "$(results_json "$id")"

say "The build's lineage records the release that ran: catalogue, version, commit, step major, content hash, signer, verification and access. (The CLI does not print step metadata yet; it comes from the REST API.)"
show "curl .../api/v1/builds/$id/status2   # step metadata: catalogue"
step_catalogue_json "$id"
check "lineage names acme-eval $version" test "$(lineage_field "$id" version)" = "$version"
check "lineage names the pinned commit" test "$(lineage_field "$id" commit)" = "$commit"
check "lineage names the signer acme-ci" test "$(lineage_field "$id" signer)" = acme-ci
check "lineage says the release was verified" test "$(lineage_field "$id" verification)" = verified
check "lineage says the catalogue is public" test "$(lineage_field "$id" access)" = public
check "lineage has the step's content hash" \
  test "$(lineage_field "$id" content_hash)" = \
       "$(gb_python -c 'import json,sys; print([s["content_hash"] for s in json.load(open(sys.argv[1]))["steps"] if s["name"]=="eval/toy-accuracy"][0])' "$WORK/$ORG/$REPO-releases/$version.json")"
