#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Scenario 22: accept a channel, gate its versions, subscribe a space.
#
# The demo server's settings accept the acme channel: its gate auto-admits
# the 1.x releases and holds every new major for an approval. The admin
# refreshes the server's cache of the channel (the signed index scenario
# 21's release job left, published as a git repository), reads its status,
# and approves the new major that release cut. The space subscribes to the
# channel and moves to its index; a build names the step through the channel
# (space://steps/acme:eval/toy-accuracy@1) and runs. A recipe locks the new
# major; the admin withdraws it, and the recipe's build is refused with the
# withdrawal named.
#
# Needs scenario 21 (the release the gate holds back): a version withdrawn
# once never comes back, so each run of this scenario consumes the release
# the last run of scenario 21 cut.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

ORG=acme REPO=eval-steps STEP=eval/toy-accuracy
SPACE=public
work="$WORK/$ORG/$REPO"
[[ -d "$work/.git" ]] || die "missing $work (run bin/seed-repos first)"
ensure_server

# The version scenario 21 released last: the step's highest release tag.
new_version=$(git -C "$work" tag --list "$STEP/v*" \
  | sed "s|^$STEP/v||" | sort -t. -k1,1n -k2,2n -k3,3n | tail -1)
[[ -n "$new_version" ]] || fail "no release of $STEP was found (run scenario 21 first)"
new_major=${new_version%%.*}
escaped_version=${new_version//./\\.}

say "The signed channel index the release job left in .state is published as the git repository the server fetches, carrying the channel's public key."
publish_channel acme "$ORG"

say "The admin refreshes the server's cache of the channel. The gate auto-admits the 1.x releases; the new major $new_version is outside the auto-admit range and waits for an approval."
expect_ok "the channel refreshed" gb channel refresh acme

say "gb channel status shows every step version with its admission state."
show "gb channel status acme"
out=$(gb channel status acme 2>&1) || fail "the channel status failed"
printf '%s\n' "$out" | shorten
check "the 1.x releases are admitted" grep -Eq "^  1\.0\.0 admitted$" <<<"$out"
check "the new major $new_version is pending" grep -Eq "^  $escaped_version pending$" <<<"$out"

say "The admin approves the pending major; it becomes admitted."
expect_ok "gb channel approve admitted $new_version" \
  gb channel approve acme "$STEP" "$new_version"

say "The space subscribes to the channel in its space.yaml and moves to the freshly cached index."
subscribe_channels acme
show_channels
expect_ok "the space moved to the channel's index" \
  gb space channels update "$SPACE" acme

say "A build names the step through the channel -- space://steps/acme:eval/toy-accuracy@1 -- and the server resolves it to the admitted 1.x release."
build=$(build_file accept-and-gate '{limit: 20, threshold: 0.7}' \
  space://steps/acme:eval/toy-accuracy@1)
show "cat accept-and-gate.yaml"
sed "s|$STATE_DIR|.state|g" "$build"

id=$(start_build "$build") || fail "the build was not submitted"
st=$(wait_build "$id")
[[ "$st" == success ]] || fail "the build finished as $st"
ok "the build ran the channel's step"

say "The step wrote the configured values into its report."
show "cat results.json"
results_json "$id" || fail "no results.json for build $id"
check "the step received limit 20 and threshold 0.7" \
  gb_python -c 'import json,sys; r=json.loads(sys.argv[1]); sys.exit(0 if (r["limit"], r["threshold"]) == (20, 0.7) else 1)' "$(results_json "$id")"

say "A recipe pins the new major by reference; gb recipe lock resolves it through the space's subscription and writes the lock file next to the recipe."
recipe="$SCRATCH/eval-gate"
rm -rf "$recipe"
mkdir -p "$recipe"
cat >"$recipe/recipe.yaml" <<EOF
name: eval-gate
steps:
  acme:$STEP@$new_major: ">=$new_major,<$((new_major + 1))"
EOF
cat >"$recipe/build.yaml" <<EOF
granite.build:
  name: eval-gate
  targets:
    accuracy:
      environment_uri: space://environments/bash
      outputs:
        results:
          uri: "env:///tmp/gb-demo-eval-gate"
          type: fileset
      steps:
        - step_uri: space://steps/acme:$STEP@$new_major
          config: {limit: 20, threshold: 0.7}
EOF
show "cat eval-gate/recipe.yaml"
sed "s|$STATE_DIR|.state|g" "$recipe/recipe.yaml"
expect_ok "the recipe locked $new_version" gb recipe lock "$recipe" --space "$SPACE"
show "cat eval-gate/eval-gate.lock.yaml"
sed "s|$STATE_DIR|.state|g" "$recipe/eval-gate.lock.yaml"
check "the lock pins $new_version" \
  grep -q "version: $new_version" "$recipe/eval-gate.lock.yaml"

say "The admin withdraws the new major -- a security hold, say. A withdrawn version never comes back."
expect_ok "gb channel withdraw withdrew $new_version" \
  gb channel withdraw acme "$STEP" "$new_version" \
    --reason "demo withdrawal: scenario 22 holds the major back"
show "gb channel status acme"
out=$(gb channel status acme 2>&1) || fail "the channel status failed"
printf '%s\n' "$out" | shorten
check "the withdrawn major shows withdrawn" grep -Eq "^  $escaped_version withdrawn$" <<<"$out"

say "The recipe's build is refused: its lock pins the withdrawn version, and the refusal names the withdrawal."
expect_fail "a build needing the withdrawn version is refused, the withdrawal named" \
  "the locked $STEP $escaped_version is withdrawn" \
  gb build validate -f "$recipe/build.yaml"
