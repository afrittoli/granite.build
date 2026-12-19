#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Scenario 11: one change to shared code changes several steps.
#
# eval/toy-accuracy and eval/toy-latency both use shared/acme_eval, and both
# list it in their definition's shared_files, so it is part of each step's
# content hash. Changing one constant there changes the content hash of both
# steps. Both ship in the next catalogue release, under the catalogue's one
# version, and the author bumps no per-step version.
#
# The release here is a dry run on a scratch copy, signed with a throwaway key;
# nothing is published. Needs a released acme/eval-steps (scenario 3).
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

ORG=acme REPO=eval-steps
version=$(latest_version "$ORG" "$REPO")
commit=$(record_field "$ORG" "$REPO" "$version" commit)
dry="$SCRATCH/shared-code"
rm -rf "$dry" && mkdir -p "$dry"
git -C "$WORK/$ORG/$REPO" archive --format=tar --prefix=tree/ "$commit" | tar -x -C "$dry"
tree="$dry/tree"

say "Both toy steps declare the shared report module in their definitions."
show "grep -A1 shared_files eval/*/definition.yaml"
(cd "$tree" && grep -A1 shared_files eval/*/definition.yaml)

say "The released content hashes of acme-eval $version:"
hashes() {
  gb_python - "$1" <<'PY'
import json, sys
for step in json.load(open(sys.argv[1]))["steps"]:
    print(step["name"], step["content_hash"])
PY
}
show "jq '.steps[] | {name, content_hash}' $version.json"
hashes "$WORK/$ORG/$REPO-releases/$version.json" | tee "$dry/before.txt"

say "A contributor changes one constant in the shared module: REPORT_FORMAT 1 becomes 2."
sed -i.bak 's/^REPORT_FORMAT = 1$/REPORT_FORMAT = 2/' "$tree/shared/acme_eval/report.py"
rm -f "$tree/shared/acme_eval/report.py.bak"
show "diff shared/acme_eval/report.py"
git -C "$WORK/$ORG/$REPO" show "$commit:shared/acme_eval/report.py" \
  | diff - "$tree/shared/acme_eval/report.py" || true
check "the shared module changed" grep -q '^REPORT_FORMAT = 2$' "$tree/shared/acme_eval/report.py"

say "A dry-run release of the changed tree, signed with a throwaway key, lists the new content hashes."
gb catalogue keygen --private "$dry/throwaway.key" --public "$dry/throwaway.pub" >/dev/null 2>&1
show "gb catalogue release tree --commit 0000... --source $PUBLIC_GIT_URL/$ORG/$REPO --key throwaway.key --out out"
gb catalogue release "$tree" --commit "$(printf '0%.0s' {1..40})" \
  --source "$PUBLIC_GIT_URL/$ORG/$REPO" \
  --key "$dry/throwaway.key" --out "$dry/out" >/dev/null 2>&1 \
  || fail "the dry-run release failed"
record=$(ls "$dry/out/"*.json)
hashes "$record" | tee "$dry/after.txt"

say "Both steps have a new content hash, from a change to one shared file."
show "diff before after"
diff "$dry/before.txt" "$dry/after.txt" || true
for step in eval/toy-accuracy eval/toy-latency; do
  before=$(grep "^$step " "$dry/before.txt" | cut -d' ' -f2)
  after=$(grep "^$step " "$dry/after.txt" | cut -d' ' -f2)
  check "$step has a new content hash" test "$before" != "$after"
done

say "The next acme-eval release carries both changes under one catalogue version. Spaces take them by moving one pin, and each build records the content hash of the step it ran."
