#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Scenario 21: release a step through gb step and the channel.
#
# A step author tightens the toy-accuracy contract -- its limit field now
# refuses low values -- and bumps the step's version. `gb step check` refuses
# a patch bump for a breaking contract change; the major bump the change
# requires passes. The maintainer merges the bump, and bin/step-release-job
# releases the step (a signed record in the records repository, an annotated
# tag in the catalogue repository) and signs the acme channel index.
#
# Each run releases a new major: the previous release's major plus one, with
# the limit minimum raised onto it (always a breaking change). Needs the demo
# services and bin/seed-repos; scenario 3 may run before or after.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

ORG=acme REPO=eval-steps STEP_DIR=eval/toy-accuracy
work="$WORK/$ORG/$REPO"
token=$(<"$STATE_DIR/public-git.token")
[[ -d "$work/.git" ]] || die "missing $work (run bin/seed-repos first)"

git_with_token "$work" "$token" pull -q --ff-only origin main

# A bump needs a previous release to bump from: when the repository carries
# no step release yet, the release job publishes the current content first
# (it is idempotent, and it signs the channel either way).
if [[ -z "$(git -C "$work" tag --list "$STEP_DIR/v*")" ]]; then
  say "No step release exists yet; the release job publishes the repository's current steps first."
  expect_ok "step-release-job released the current steps" \
    bash "$DEMO_BIN/step-release-job" "$ORG/$REPO"
fi

previous=$(git -C "$work" tag --list "$STEP_DIR/v*" \
  | sed "s|^$STEP_DIR/v||" | sort -t. -k1,1n -k2,2n -k3,3n | tail -1)
[[ -n "$previous" ]] || fail "no previous release of $STEP_DIR was found"
major=${previous%%.*}
rest=${previous#*.}
patch=${rest##*.}
patch_bump="$major.${rest%%.*}.$((patch + 1))"
new_major=$((major + 1))
new_version="$new_major.0.0"

# set_definition FILE VERSION MAJOR MINIMUM -- rewrite the toy-accuracy
# definition's version, major and the minimum of its limit config field,
# leaving the rest of the file as it is.
set_definition() {
  gb_python - "$1" "$2" "$3" "$4" <<'PY'
import re
import sys

path, version, major, minimum = sys.argv[1:5]
text = open(path).read()


def sub(pattern, repl, what):
    global text
    text, count = re.subn(pattern, repl, text, count=1)
    if count != 1:
        raise SystemExit(f"could not set {what} in {path}")


sub(r"(?m)^version: .*$", f"version: {version}", "version")
sub(r"(?m)^major: .*$", f"major: {major}", "major")
sub(
    r"(?m)^(    limit:\n(?:      .*\n)*?      )minimum: .*$",
    r"\1minimum: " + minimum,
    "the limit minimum",
)
open(path, "w").write(text)
PY
}

say "The last release of $STEP_DIR is $previous. The author tightens its contract -- limit now refuses values below $new_major -- and tries a patch bump to $patch_bump."
set_definition "$work/$STEP_DIR/definition.yaml" "$patch_bump" "$major" "$new_major"
show "git diff $STEP_DIR/definition.yaml"
git -C "$work" diff -- "$STEP_DIR/definition.yaml" | shorten
expect_fail "a patch bump for a breaking contract change is refused" \
  "patch bump but the change requires a major bump" \
  gb step check "$work" "$STEP_DIR"

say "A breaking change requires a major bump: $new_version, with the step's major raised to $new_major."
set_definition "$work/$STEP_DIR/definition.yaml" "$new_version" "$new_major" "$new_major"
show "git diff $STEP_DIR/definition.yaml"
git -C "$work" diff -- "$STEP_DIR/definition.yaml" | shorten
expect_ok "the major bump passes the release checks" gb step check "$work" "$STEP_DIR"

say "The maintainer merges the bump, and the release job cuts the release -- a signed record in the records repository, a tag in the catalogue repository -- and signs the acme channel."
git -C "$work" add -A
git_commit_as "$work" "Acme Maintainer" "maintainer@acme.example" \
  "breaking change: tighten the accuracy limit, bump to $new_version"
git_with_token "$work" "$token" push -q origin main
expect_ok "step-release-job released $STEP_DIR $new_version and signed the acme channel" \
  bash "$DEMO_BIN/step-release-job" "$ORG/$REPO"

say "The record is a small JSON file in the records repository: the step, the version, the commit it was cut from and the step tree's content hash."
git -C "$WORK/$ORG/$REPO-releases" pull -q --ff-only 2>/dev/null || true
show "cat eval-steps-releases/$STEP_DIR/$new_version.json"
gb_python -m json.tool "$WORK/$ORG/$REPO-releases/$STEP_DIR/$new_version.json"
check "the record names version $new_version" \
  test "$(record_field "$ORG" "$REPO" "$STEP_DIR/$new_version" version)" = "$new_version"
check "the record names the merged commit" \
  test "$(record_field "$ORG" "$REPO" "$STEP_DIR/$new_version" commit)" \
       = "$(git -C "$work" rev-parse HEAD)"
check "the release tagged $STEP_DIR/v$new_version" \
  test -n "$(git -C "$work" tag --list "$STEP_DIR/v$new_version")"

say "The job also re-signed the acme channel index; it checks and verifies with the acme public key."
expect_ok "the signed channel index checks" gb channel check "$STATE_DIR/channels/acme"
expect_ok "the signed channel index verifies" \
  gb channel verify "$STATE_DIR/channels/acme" --trust "$STATE_DIR/keys/acme-ci.pub"
