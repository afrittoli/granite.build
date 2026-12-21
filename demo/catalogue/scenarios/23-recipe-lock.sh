#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Scenario 23: a recipe with channel steps and its lock file.
#
# acme-recipes carries eval-channel: a recipe whose steps: requirement names
# the acme channel's eval/toy-accuracy@1 and the range its resolution must
# satisfy. The scenario syncs the recipe into the seeded working clone, then
# gb recipe lock resolves the reference through the space's subscription and
# writes eval-channel.lock.yaml next to the recipe; --check passes afterwards.
# A build of the recipe runs the locked release, and gb build lineage records
# the channel, the version and the lock.
#
# Needs scenarios 21 and 22 (the channel the recipe resolves through).
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

ORG=acme STEP=eval/toy-accuracy
SPACE=public
recipes="$WORK/acme/recipes"
token=$(<"$STATE_DIR/public-git.token")
[[ -d "$recipes/.git" ]] || die "missing $recipes (run bin/seed-repos first)"
ensure_server
publish_channel acme "$ORG"
subscribe_channels acme

say "The space's subscription moves to the channel's freshly cached index."
expect_ok "the space's channel index is current" \
  gb space channels update "$SPACE" acme

say "acme-recipes carries the eval-channel recipe: a build whose step comes from the acme channel, with the version range its resolution must satisfy."
git_with_token "$recipes" "$token" pull -q --ff-only origin main
rsync -a --delete --exclude .git --exclude '*.lock.yaml' \
  "$DEMO_DIR/repos/acme-recipes/eval-channel/" "$recipes/eval-channel/"
if [[ -n "$(git -C "$recipes" status --porcelain)" ]]; then
  git -C "$recipes" add -A
  git_commit_as "$recipes" "Acme Maintainer" "maintainer@acme.example" \
    "add the eval-channel recipe"
  git_with_token "$recipes" "$token" push -q origin main
fi
show "cat eval-channel/recipe.yaml"
cat "$recipes/eval-channel/recipe.yaml"

say "gb recipe lock resolves the recipe's channel steps through the space's subscription and writes the lock file next to the recipe."
expect_ok "the recipe locked its channel steps" \
  gb recipe lock "$recipes/eval-channel" --space "$SPACE"
show "cat eval-channel/eval-channel.lock.yaml"
sed "s|$STATE_DIR|.state|g" "$recipes/eval-channel/eval-channel.lock.yaml"
check "the lock pins acme:eval/toy-accuracy@1" \
  grep -q "acme:eval/toy-accuracy@1:" "$recipes/eval-channel/eval-channel.lock.yaml"
check "the lock pins version 1.0.0" \
  grep -q "version: 1.0.0" "$recipes/eval-channel/eval-channel.lock.yaml"

say "With the lock written, gb recipe lock --check passes: nothing would change."
expect_ok "the lock is up to date" \
  gb recipe lock "$recipes/eval-channel" --space "$SPACE" --check

say "A build of the recipe carries its recipe.yaml and lock file in the build archive; the locked release runs."
show "cat eval-channel/build.yaml"
cat "$recipes/eval-channel/build.yaml"
id=$(start_build "$recipes/eval-channel/build.yaml") \
  || fail "the build was not submitted"
st=$(wait_build "$id")
[[ "$st" == success ]] || fail "the build finished as $st"
ok "the build ran the recipe's locked step"

say "The step wrote the configured values into its report."
show "cat results.json"
results_json "$id" || fail "no results.json for build $id"
check "the step received limit 20 and threshold 0.7" \
  gb_python -c 'import json,sys; r=json.loads(sys.argv[1]); sys.exit(0 if (r["limit"], r["threshold"]) == (20, 0.7) else 1)' "$(results_json "$id")"

say "The build's lineage records the channel, the version and the lock: the step resolved through the acme channel at the locked release. (gb build lineage is not available in standalone mode; the record comes from the REST API.)"
show "step lineage of build <id>"
step_catalogue_json "$id" | shorten
check "lineage names the channel resolution" test "$(lineage_field "$id" resolution)" = channel
check "lineage names channel acme" test "$(lineage_field "$id" channel)" = acme
check "lineage names version 1.0.0" test "$(lineage_field "$id" version)" = 1.0.0
check "lineage says the lock pinned the release" test "$(lineage_field "$id" locked)" = True
