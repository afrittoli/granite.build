#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Scenario 3: release a catalogue.
#
# A maintainer merges a version bump into acme/eval-steps. The release job (a
# stand-in for a protected CI workflow) writes a release record for the merged
# commit, signs it with the acme CI key and commits it to the separate records
# repository acme/eval-steps-releases. Nothing is committed to the catalogue
# repository itself.
#
# Each run releases a new version: the next minor version when the branch's toy
# content differs from the hosted repository, else the next patch version.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

ORG=acme REPO=eval-steps
work="$WORK/$ORG/$REPO"
token=$(<"$STATE_DIR/public-git.token")
[[ -d "$work/.git" ]] || die "missing $work (run bin/seed-repos first)"

git_with_token "$work" "$token" pull -q --ff-only origin main
previous=$(latest_version "$ORG" "$REPO")
say "The last release of acme/eval-steps is $previous."

# Bring in the branch's toy content (shared code included); keep the old
# in-repo releases/ directory of 1.0.0 and the hosted README (it collects the
# patch release notes) as they are.
rsync -a --delete --exclude .git --exclude releases --exclude catalogue.yaml \
  --exclude README.md \
  "$DEMO_DIR/repos/acme-eval-steps/" "$work/"
if [[ -n "$(git -C "$work" status --porcelain)" ]]; then
  next=$(gb_python -c "import sys; a,b,c=map(int,sys.argv[1].split('.')); print(f'{a}.{b+1}.0')" "$previous")
  change="new steps content from the branch"
else
  next=$(gb_python -c "import sys; a,b,c=map(int,sys.argv[1].split('.')); print(f'{a}.{b}.{c+1}')" "$previous")
  change="release notes only"
  printf '\n- %s: patch release, no step changes.\n' "$next" >>"$work/README.md"
fi
gb_python - "$work/catalogue.yaml" "$next" <<'PY'
import sys, re
path, version = sys.argv[1:]
text = open(path).read()
open(path, "w").write(re.sub(r"(?m)^version:.*$", f"version: {version}", text))
PY

say "A maintainer merges the bump to $next ($change). Contributors never set versions; the maintainer does, once per release."
show "git diff --stat"
git -C "$work" add -A
git -C "$work" diff --cached --stat | tail -5
git_commit_as "$work" "Acme Maintainer" "maintainer@acme.example" "bump $next"
git_with_token "$work" "$token" push -q origin main

say "The release job runs on the merged commit, writes the record and signs it with the acme CI key."
expect_ok "release-job signed and published $next" bash "$DEMO_BIN/release-job" "$ORG/$REPO"

say "The record is a small JSON file in the records repository: the catalogue, the version, the commit, and each step's major and content hash."
git -C "$WORK/$ORG/$REPO-releases" pull -q --ff-only 2>/dev/null || true
show "cat $REPO-releases/$next.json"
gb_python -m json.tool "$WORK/$ORG/$REPO-releases/$next.json"
check "the record names version $next" \
  test "$(record_field "$ORG" "$REPO" "$next" version)" = "$next"
check "the record names the merged commit" \
  test "$(record_field "$ORG" "$REPO" "$next" commit)" = "$(git -C "$work" rev-parse HEAD)"

say "The catalogue repository has no release commit: the record lives only in the records repository."
show "git log --oneline -2"
git -C "$work" log --oneline -2
check "the catalogue repository's last commit is the bump" \
  test "$(git -C "$work" log -1 --format=%s)" = "bump $next"

say "Anyone can verify the record against the released tree with the acme public key."
tree="$SCRATCH/tree-$next"
rm -rf "$tree"
git -C "$work" archive --format=tar --prefix=tree/ HEAD | (mkdir -p "$tree" && tar -x -C "$tree")
expect_ok "the record verifies against the tree" \
  gb catalogue verify "$tree/tree" \
    --record "$WORK/$ORG/$REPO-releases/$next.json" \
    --signature "$WORK/$ORG/$REPO-releases/$next.sig" \
    --trust "acme-ci=$STATE_DIR/keys/acme-ci.pub"
