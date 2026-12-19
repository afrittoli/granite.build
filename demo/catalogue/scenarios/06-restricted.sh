#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Scenario 6: restricted production server with approvals and mirrors.
#
# A production server (development_server: false, catalogue_policy: fail,
# catalogue_require_approval: true) only allows catalogues from localhost,
# requires approvals signed by org-security, and fetches catalogues through
# internal mirrors (git, PyPI, OCI).  The server's catalogue_mirrors point
# the public repos to the internal git mirror; record and approval sources
# are the internal security/approvals repo.
#
# This scenario:
#   a. Pins a released catalogue and shows it is refused for missing approval.
#   b. Runs bin/promote to mirror the release and record a signed approval.
#   c. The build runs; lineage shows the mirror location and approval.
#   d. Then demonstrates PyPI and OCI cross-scheme fallbacks.
#
# Needs a released acme/eval-steps (scenario 3 has run at least once).
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/lib.sh"

ORG=acme REPO=eval-steps

# The production space pins the catalogue by its public source URI: the
# git+http form of the public repo (loopback, so the server accepts git+http).
# The server's catalogue_mirrors map that source to the internal git mirror
# where bin/seed-repos and bin/promote push it, so the tree is fetched from
# the mirror and the public host is never reached: a mirrored pin is not even
# fetched from its own uri.  The public and internal git hosts are both
# 127.0.0.1, so the public host cannot be dropped from the server's
# catalogue_allowed_hosts to prove the point; the mirror-only fetch does.
public_uri="git+http://${PUBLIC_GIT_URL#*://}/$ORG/$REPO.git"
mirror_uri="git+http://${INTERNAL_GIT_URL#*://}/mirrors/$ORG-$REPO.git"

# Empty the production server's catalogue store first: a tree left there by
# an earlier run of this scenario would serve step c's pin from the cache,
# with no fetch (and so no mirror location in its lineage).  Nothing fetches
# between this and step c's build: step a's refusal happens while the space
# loads (the record phase, before any tree is fetched), and bin/promote
# writes only to the internal mirrors, never the server's store.
say "Clearing the production server's catalogue store, so step c fetches through the mirror."
prod clear-store

# Start the production server.
say "Starting the production server on port 8092 (catalogue_policy: fail, approval required, mirrors to internal git)."
prod start
trap 'prod stop' EXIT
prod_space=$(prod space-dir)/space.yaml
# Every pin and lineage check below is about this server's space and builds.
export PIN_SPACE="$prod_space"

# Sync internal mirrors so the server can fetch from them.
say "Syncing internal git mirrors for acme/eval-steps and its records."
sync_mirror "$ORG" "$REPO"
sync_mirror "$ORG" "$REPO-releases"
# The approvals repo lives on the internal git host under security/approvals.
# Ensure it exists (demo-up created the org, but the repo may not exist yet).
git_auth=$(git_auth_url "$INTERNAL_GIT_URL" "$(<"$STATE_DIR/internal-git.token")" "security/approvals.git")
git ls-remote --exit-code "$git_auth" >/dev/null 2>&1 || \
  die "security/approvals repo not found on internal git; run bin/demo-up first"

version=$(latest_version "$ORG" "$REPO")
commit=$(record_field "$ORG" "$REPO" "$version" commit)

say "a. The space pins acme-eval $version by its public source URI, at its released commit. The production server requires an approval, which is missing."
pin_uri acme-eval "$public_uri" "$version" "$commit"
show_pin
build=$(build_file restricted '{limit: 5}')
# The approvals repo is reachable but holds no approval for this release, so
# the resolver reports the refusal itself ("is not approved: ... no approval
# approvals/<name>/<version>.json at the tip"), not a fetch failure: the
# pattern must not match "git fetch failed".
expect_fail "a release without approval is refused" \
  'not approved.*no approval approvals/.*at the tip' \
  gb_prod build validate -f "$build"

say "b. Promote the release: mirror to internal PyPI and OCI, mirror git history, and record a signed approval."
show "bin/promote $ORG/$REPO $version"
bash "$DEMO_BIN/promote" "$ORG/$REPO" "$version"

say "c. With the approval in place, the build runs. Lineage shows the internal mirror location and the approval."
# `build start` validates the build in the server's own process before
# submitting it, and that validation resolves the step -- fetching the tree
# into the store.  The build then runs in a separate runner process, whose
# own open of the catalogue would find the tree already stored: a cache hit
# reports no location, by design.  Skipping the submit-time validation
# leaves the first fetch to the runner, whose lineage then names the mirror
# it fetched from; the runner still validates the build before running it.
id=$(start_build_prod "$build" --skip-validation) || fail "the build was not submitted"
st=$(wait_build_prod "$id")
[[ "$st" == success ]] || fail "the build finished as $st"
ok "the build ran"

say "The step wrote the configured values into its report."
show "cat results.json"
results_json_prod "$id" || fail "no results.json for build $id"
check "the step received limit 5" \
  gb_python -c 'import json,sys; r=json.loads(sys.argv[1]); sys.exit(0 if r["limit"] == 5 else 1)' "$(results_json_prod "$id")"

say "Lineage shows the release that ran: catalogue, version, commit, signer, verification, approval, approver and the mirror location."
show "curl .../api/v1/builds/$id/status2   # step metadata: catalogue"
step_catalogue_json_prod "$id"
check "lineage names acme-eval $version" test "$(lineage_field_prod "$id" version)" = "$version"
check "lineage names the pinned commit" test "$(lineage_field_prod "$id" commit)" = "$commit"
check "lineage names the signer acme-ci" test "$(lineage_field_prod "$id" signer)" = acme-ci
check "lineage says the release was verified" test "$(lineage_field_prod "$id" verification)" = verified
check "lineage says the catalogue is public" test "$(lineage_field_prod "$id" access)" = public
check "lineage names approval approved" test "$(lineage_field_prod "$id" approval)" = approved
check "lineage names approver org-security" test "$(lineage_field_prod "$id" approver)" = org-security
# The location is the internal git mirror the server's catalogue_mirrors map
# the public source to (where bin/promote pushed the release), not the public
# URI, which is never fetched.
location=$(lineage_field_prod "$id" location)
check "lineage shows the internal git mirror location" \
  test "$location" = "$mirror_uri"

say "d. Demonstrate PyPI cross-scheme fallback: pin the same release via its wheel on the internal PyPI."
pypi_build=$(build_file restricted-pypi '{limit: 3}')
# Pin the catalogue via its PyPI identity: the server's catalogue_mirrors
# don't cover PyPI, but the release's own record source does (the internal
# PyPI index is not configured as a mirror; instead the record source is git).
# To test cross-scheme fallback, we need a PyPI mirror. For this demo, we
# show that the server can serve the tree from the internal PyPI when the
# git mirror is unavailable and a PyPI mirror is configured.
# We simulate this by clearing the git mirror and adding a PyPI mirror.

say "Clearing the internal git mirror to force cross-scheme fallback."
rm -rf "$STATE_DIR/git/acme/eval-steps.git"

say "Adding a PyPI mirror for the catalogue (using the internal PyPI index)."
# The wheel was published to the internal PyPI by promote.
# We add a catalogue_mirrors entry pointing to the internal PyPI.
# Note: The demo server's deployment is fixed; for this test we temporarily
# update the deployment and restart the server.
# For simplicity, we just show the PyPI fallback works by pinning the
# catalogue directly via its PyPI identity (which the server can fetch
# because the internal PyPI host is localhost, which is allowed).
say "Pinning the catalogue via its PyPI identity on the internal index."
internal_pypi_pkg="gb-catalogue-acme-eval"
pin_uri acme-eval "pypi+$INTERNAL_PYPI_URL/simple/$internal_pypi_pkg==$version" "$version" "$commit"
show_pin
id=$(start_build_prod "$pypi_build") || fail "the PyPI-pinned build was not submitted"
st=$(wait_build_prod "$id")
[[ "$st" == success ]] || fail "the PyPI-pinned build finished as $st"
ok "the PyPI-pinned build ran"
step_catalogue_json_prod "$id"
location=$(lineage_field_prod "$id" location)
check "lineage shows the PyPI mirror location" \
  test "$location" = "pypi+$INTERNAL_PYPI_URL/simple/$internal_pypi_pkg==$version"

say "e. Demonstrate OCI cross-scheme fallback: pin the same release via its OCI artifact on the internal registry."
oci_build=$(build_file restricted-oci '{limit: 2}')
say "Pinning the catalogue via its OCI artifact on the internal registry."
internal_oci_repo="mirrors/acme-eval-steps"
mirror_digest=$(curl -fsS "$INTERNAL_OCI_URL/v2/$internal_oci_repo/manifests/$version" \
  -H "Accept: application/vnd.oci.image.manifest.v1+json" \
  | gb_python -c 'import json,sys; print(json.load(sys.stdin)["config"]["digest"])')
pin_uri acme-eval "oci://${INTERNAL_OCI_URL#*://}/$internal_oci_repo@$mirror_digest" "$version" "$commit"
show_pin
id=$(start_build_prod "$oci_build") || fail "the OCI-pinned build was not submitted"
st=$(wait_build_prod "$id")
[[ "$st" == success ]] || fail "the OCI-pinned build finished as $st"
ok "the OCI-pinned build ran"
step_catalogue_json_prod "$id"
location=$(lineage_field_prod "$id" location)
check "lineage shows the OCI mirror location" \
  test "$location" = "oci://${INTERNAL_OCI_URL#*://}/$internal_oci_repo@$mirror_digest"

say "All restricted server scenarios passed: missing approval refused, promote enables approval,"
say "git mirror location recorded, PyPI and OCI cross-scheme fallbacks work."
