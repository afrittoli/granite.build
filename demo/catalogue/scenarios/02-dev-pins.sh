#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Scenario 2: development pins serve steps nobody released.
#
# A development server (development_server: true) accepts two pins that no
# release covers: a catalogue pinned to a branch, and a per-build --with-step
# override from a local working tree. Each build records what it served: the
# branch commit and the signer unreleased; the override is marked
# override: true. A production server refuses both: a space with a branch pin
# fails to load, and a build carrying --with-step is refused at validation.
# The space then pins the same catalogue under a second local name: a qualified
# reference needs a mapping to choose between the two entries, which --catalogue
# supplies for one build and gb catalogue map saves as the space's default.
#
# Needs the demo mirrors; scenario 3 has run at least once so branch main has
# the runnable toy content.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

ORG=acme REPO=eval-steps
ensure_server
sync_mirror "$ORG" "$REPO"
branch_commit=$(git -C "$GIT_MIRRORS/$ORG/$REPO.git" rev-parse main)

# clear_catalogues PATH -- empty the catalogues: list and catalogue_mappings: of
# a space.yaml.
clear_catalogues() {
  gb_python - "$1" <<'PY'
import sys
import yaml

path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    space = yaml.safe_load(handle) or {}
space["catalogues"] = []
space.pop("catalogue_mappings", None)
with open(path, "w", encoding="utf-8") as handle:
    handle.write(yaml.safe_dump(space, sort_keys=False))
PY
}

space=$(bash "$DEMO_BIN/demo-server" space-dir)/space.yaml
# The scenarios share one space: start from no pin so this scenario also runs
# after the release scenarios, which leave acme-eval on a release pin.
clear_catalogues "$space"

say "A developer pins acme-eval to branch main instead of a release. The server reads the branch head once per build, so every step of a build comes from the same commit."
show "gb catalogue add space.yaml acme-eval --uri $(catalogue_uri "$ORG" "$REPO") --branch main"
gb catalogue add "$space" acme-eval --uri "$(catalogue_uri "$ORG" "$REPO")" --branch main
show_pin
check "the space follows branch main" \
  gb_python -c 'import sys, yaml; s = yaml.safe_load(open(sys.argv[1])); e = s["catalogues"][0]; sys.exit(0 if e.get("branch") == "main" and not e.get("version") else 1)' "$space"

say "The build names the catalogue and the step, with a major version: acme-eval:eval/toy-accuracy@1."
build=$(build_file dev-branch '{limit: 20, threshold: 0.7}')
show "cat dev-branch.yaml"
sed "s|$STATE_DIR|.state|g" "$build"

id=$(start_build "$build") || fail "the branch-pinned build was not submitted"
st=$(wait_build "$id")
[[ "$st" == success ]] || fail "the build finished as $st"
ok "the build ran from branch main"

say "The step wrote the configured values into its report."
show "cat results.json"
results_json "$id" || fail "no results.json for build $id"
check "the step received limit 20 and threshold 0.7" \
  gb_python -c 'import json,sys; r=json.loads(sys.argv[1]); sys.exit(0 if (r["limit"], r["threshold"]) == (20, 0.7) else 1)' "$(results_json "$id")"

say "The lineage names the branch, the commit the server served, and the signer unreleased: no release record was read and no signature was checked. (The CLI does not print step metadata yet; it comes from the REST API.)"
show "curl .../api/v1/builds/$id/status2   # step metadata: catalogue"
step_catalogue_json "$id"
check "lineage says the signer is unreleased" test "$(lineage_field "$id" signer)" = unreleased
check "lineage names branch main" test "$(lineage_field "$id" branch)" = main
check "lineage names the branch commit" test "$(lineage_field "$id" commit)" = "$branch_commit"
check "lineage has no release version" test -z "$(lineage_field "$id" version)"

say "The developer edits the step in a local working tree: score.py now records that the report came from the edit."
tree="$SCRATCH/dev-pins/tree"
rm -rf "$SCRATCH/dev-pins"
mkdir -p "$tree"
git -C "$GIT_MIRRORS/$ORG/$REPO.git" archive --format=tar "$branch_commit" | tar -x -C "$tree"
score="$tree/eval/toy-accuracy/bash/bash_scripts/toy-accuracy/score.py"
sed -i.bak 's/"seed": seed}/"seed": seed, "local_edit": True}/' "$score"
rm -f "$score.bak"
show "diff eval/toy-accuracy/bash/bash_scripts/toy-accuracy/score.py"
git -C "$GIT_MIRRORS/$ORG/$REPO.git" show "$branch_commit:eval/toy-accuracy/bash/bash_scripts/toy-accuracy/score.py" \
  | diff - "$score" || true
check "the local tree records the edit" grep -q 'local_edit' "$score"

say "One build points the step at the working tree with --with-step. The override serves the unqualified name, so this build names the step without a catalogue. The space's pin is unchanged, and the override travels in the build archive."
build_override=$(build_file dev-override '{limit: 5}' 'space://steps/eval/toy-accuracy@1')
show "gb build start -f $(basename "$build_override") --with-step eval/toy-accuracy=file://$tree"
out=$(gb build start -f "$build_override" --with-step "eval/toy-accuracy=file://$tree" 2>&1) \
  || { printf '%s\n' "$out" | shorten | tail -20 >&2; fail "the override build was not submitted"; }
id_override=$(build_id_from "$out")
[[ -n "$id_override" ]] \
  || { printf '%s\n' "$out" | shorten | tail -20 >&2; fail "the override build was not submitted"; }
st=$(wait_build "$id_override")
[[ "$st" == success ]] || fail "the override build finished as $st"
ok "the build ran from the local working tree"

check "the edited step wrote its marker" \
  gb_python -c 'import json,sys; r=json.loads(sys.argv[1]); sys.exit(0 if r.get("local_edit") is True else 1)' "$(results_json "$id_override")"

say "Its lineage marks the step an override and names the working tree, with no commit and the signer unreleased."
step_catalogue_json "$id_override"
check "lineage marks the step an override" test "$(lineage_field "$id_override" override)" = True
check "lineage says the signer is unreleased" test "$(lineage_field "$id_override" signer)" = unreleased
check "lineage names no commit for a working tree" test -z "$(lineage_field "$id_override" commit)"

say "The same catalogue may be pinned under two local names. The space now lists acme-eval twice: once keyed acme-eval, once keyed acme-eval-dev."
show "gb catalogue add space.yaml acme-eval-dev --uri $(catalogue_uri "$ORG" "$REPO") --branch main"
gb catalogue add "$space" acme-eval-dev --uri "$(catalogue_uri "$ORG" "$REPO")" --branch main
show_pin
check "two entries name the catalogue acme-eval" \
  gb_python -c 'import sys, yaml; s = yaml.safe_load(open(sys.argv[1])); names = {e["name"] for e in s["catalogues"]}; sys.exit(0 if len(s["catalogues"]) == 2 and names == {"acme-eval", "acme-eval-dev"} else 1)' "$space"

say "A qualified step names the catalogue, not the local key. With two entries named acme-eval, the server cannot choose one and refuses the build."
expect_fail "a namespace with aliases needs a mapping" \
  "namespace 'acme-eval' has aliases" \
  gb build validate -f "$build"

say "The build maps the namespace for itself: --catalogue acme-eval=acme-eval-dev picks the entry keyed acme-eval-dev."
expect_ok "the per-build mapping lets the build validate" \
  gb build validate -f "$build" --catalogue acme-eval=acme-eval-dev

say "gb catalogue map saves that choice as the space's default in catalogue_mappings:."
show "gb catalogue map space.yaml acme-eval acme-eval-dev"
gb catalogue map "$space" acme-eval acme-eval-dev
show_mappings
expect_ok "the saved default lets the build validate without a flag" \
  gb build validate -f "$build"

say "The scenario removes the saved default again, so the next scenario starts without one."
gb catalogue unmap "$space" acme-eval
show_mappings

say "A production server runs the same catalogue settings with development_server: false."
prod() { DEMO_SERVER_PROFILE=production bash "$DEMO_BIN/demo-server" "$@"; }
prod_url=$(prod url)
gb_prod() {
  mkdir -p "$STATE_DIR/cli-production"
  printf '{"failed": true, "checked_at": %s}\n' "$(date +%s)" \
    >"$STATE_DIR/cli-production/version_check.json"
  GB_CONFIG="$STATE_DIR/cli-production" GBSERVER_HOST="$prod_url" gb_cli "$@"
}
trap 'prod stop' EXIT
prod start
prod_space=$(prod space-dir)/space.yaml
# The override is refused before the space is read, so test it on a space with
# no pin; clear any branch pin a previous run left.
clear_catalogues "$prod_space"

say "It refuses a build carrying --with-step when it is validated: overrides serve unreleased, unsigned steps."
expect_fail "the --with-step override is refused" \
  'with-step.*development server' \
  gb_prod build start -f "$build_override" --with-step "eval/toy-accuracy=file://$tree"

say "It refuses a space pinned to a branch when it loads the space. The CLI happily writes the pin; only the production server rejects it."
expect_ok "the CLI writes the production space's branch pin" \
  gb catalogue add "$prod_space" acme-eval --uri "$(catalogue_uri "$ORG" "$REPO")" --branch main
expect_fail "the branch pin is refused" \
  'branch pin.*development server' \
  gb_prod build validate -f "$build"

say "Production builds must name steps a trusted signer released; the development server keeps serving unreleased branch heads and working trees."
