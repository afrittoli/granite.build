#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Scenario 5: what the server refuses.
#
# Each case pins a catalogue the server must not run, and each one fails
# validation with a reason before any job launches:
#   a. a pinned commit that is not the commit its release record names;
#   b. a release signed by a key the server does not trust (mallory);
#   c. a catalogue on a host that is not on the server's allowlist;
#   d. a private catalogue whose credential secret the space does not have.
#
# Needs a released acme/eval-steps (scenario 3 has run at least once). The
# space's pin is restored to the good release at the end.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

ORG=acme REPO=eval-steps
ensure_server
sync_mirror "$ORG" "$REPO"
sync_mirror "$ORG" "$REPO-releases"
version=$(latest_version "$ORG" "$REPO")
commit=$(record_field "$ORG" "$REPO" "$version" commit)
other=$(git -C "$WORK/$ORG/$REPO" rev-parse "$commit~1")
build=$(build_file refused '{limit: 5}')
restore() { pin acme-eval "$ORG" "$REPO" "$version" "$commit"; }
trap restore EXIT

say "a. The space pins acme-eval $version, but at a different commit than the one its signed record names."
pin acme-eval "$ORG" "$REPO" "$version" "$other"
show_pin
expect_fail "a commit that does not match its record is refused" \
  'commit|does not match|record' gb build validate -f "$build"

say "b. community/eval-steps is a copy of acme's steps, and the server trusts acme-ci to sign its releases. Mallory publishes a release of it signed with her own key."
community="$GIT_MIRRORS/community"
mkdir -p "$community"
rm -rf "$community/eval-steps.git" "$community/eval-steps-releases.git" "$SCRATCH/mallory"
git clone -q --mirror "$GIT_MIRRORS/$ORG/$REPO.git" "$community/eval-steps.git"
git init -q --bare -b main "$community/eval-steps-releases.git"
mkdir -p "$SCRATCH/mallory"
git -C "$WORK/$ORG/$REPO" archive --format=tar --prefix=tree/ "$commit" | tar -x -C "$SCRATCH/mallory"
show "gb catalogue release tree --commit ${commit:0:12}... --source $PUBLIC_GIT_URL/community/eval-steps --key mallory.key --out out"
gb catalogue release "$SCRATCH/mallory/tree" --commit "$commit" \
  --source "$PUBLIC_GIT_URL/community/eval-steps" \
  --key "$STATE_DIR/keys/mallory.key" --out "$SCRATCH/mallory/out" >/dev/null 2>&1 \
  || fail "mallory's release could not be written"
git clone -q "$community/eval-steps-releases.git" "$SCRATCH/mallory/records" 2>/dev/null
cp "$SCRATCH/mallory/out/"*.json "$SCRATCH/mallory/records/$version.json"
cp "$SCRATCH/mallory/out/"*.sig "$SCRATCH/mallory/records/$version.sig"
git -C "$SCRATCH/mallory/records" add -A
git_commit_as "$SCRATCH/mallory/records" Mallory mallory@example.invalid "release $version"
git -C "$SCRATCH/mallory/records" push -q origin HEAD:main 2>&1 | shorten
pin_uri acme-eval "$(catalogue_uri community eval-steps)" "$version" "$commit"
show_pin
expect_fail "a release signed by an untrusted key is refused" \
  'signature|signer' gb build validate -f "$build"

say "c. The space pins a catalogue from git.example.invalid, a host the server does not allow."
pin_uri acme-eval "git+https://git.example.invalid/acme/eval-steps" "$version" "$commit"
show_pin
expect_fail "a host off the allowlist is refused" \
  'allow|host' gb build validate -f "$build"

say "d. The space marks acme-eval private with credential ACME_TOKEN, but has no such secret."
pin acme-eval "$ORG" "$REPO" "$version" "$commit" ACME_TOKEN
show_pin
expect_fail "a private catalogue without its secret is refused" \
  'ACME_TOKEN' gb build validate -f "$build"

say "With the good pin back, the same build validates."
restore
expect_ok "the good release validates" gb build validate -f "$build"
