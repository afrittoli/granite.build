#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Helpers for the scenario scripts. Source this file; do not run it.
#
# Each scenario prints a narration line (say), shows each command before it
# runs it (run), and checks the outcome it claims (expect_ok, expect_fail,
# check). A scenario exits non-zero when an outcome does not happen, including a
# refusal that does not happen.

SCENARIO_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=../bin/lib.sh
source "$SCENARIO_DIR/../bin/lib.sh"

# The Python that runs gb and gbserver: the repo's venv when there is one.
if [[ -z "${GB_PYTHON:-}" && -x "$REPO_ROOT/.venv/bin/python" ]]; then
  export GB_PYTHON="$REPO_ROOT/.venv/bin/python"
fi

DEMO_BIN="$DEMO_DIR/bin"
GIT_MIRRORS="$STATE_DIR/git"
WORK="$STATE_DIR/work"
SCRATCH="$STATE_DIR/scenarios"
mkdir -p "$SCRATCH"

if [[ -t 1 ]]; then
  C_SAY=$'\033[1;36m' C_CMD=$'\033[1;33m' C_OK=$'\033[1;32m' C_BAD=$'\033[1;31m' C_OFF=$'\033[0m'
else
  C_SAY='' C_CMD='' C_OK='' C_BAD='' C_OFF=''
fi

# say TEXT -- a narration line for the video.
say() { printf '\n%s# %s%s\n' "$C_SAY" "$*" "$C_OFF" >&2; }

# show ARGS... -- print a command the way a viewer would type it.  Narration and
# commands go to stderr, so a helper whose stdout is captured can still show them.
show() {
  local line="$*"
  line=${line//"$STATE_DIR"/.state}
  line=${line//"$DEMO_DIR"/demo/catalogue}
  printf '%s$ %s%s\n' "$C_CMD" "$line" "$C_OFF" >&2
}

# run ARGS... -- show a command, then run it; its status is returned.
run() { show "$*"; "$@"; }

ok() { printf '%sOK%s %s\n' "$C_OK" "$C_OFF" "$*"; }
fail() { printf '%sFAILED%s %s\n' "$C_BAD" "$C_OFF" "$*" >&2; exit 1; }

# check DESCRIPTION CMD... -- fail the scenario unless CMD succeeds (quietly).
check() {
  local what=$1; shift
  if "$@" >/dev/null 2>&1; then ok "$what"; else fail "$what"; fi
}

# expect_ok DESCRIPTION CMD... -- run CMD visibly; it must succeed.
expect_ok() {
  local what=$1; shift
  if run "$@"; then ok "$what"; else fail "$what"; fi
}

# expect_fail DESCRIPTION PATTERN CMD... -- run CMD visibly; it must fail and
# its output must match PATTERN (an extended regex).
expect_fail() {
  local what=$1 pattern=$2; shift 2
  local out status
  show "$*"
  if out=$("$@" 2>&1); then status=0; else status=$?; fi
  printf '%s\n' "$out" | shorten | tail -15
  if (( status == 0 )); then fail "$what: the command succeeded"; fi
  if ! grep -Eq -- "$pattern" <<<"$out"; then
    fail "$what: the output does not match /$pattern/"
  fi
  ok "$what"
}

# gb ARGS... -- this checkout's CLI, talking to the demo gbserver.
# It uses its own config dir, .state/cli, so it never reads or changes your
# ~/.gbcli. The CLI's update check asks the public GitHub repo for release
# tags; the demo stays local, so the config dir records a recent failed lookup,
# which the CLI treats as "unknown version" and skips the network call.
gb() {
  mkdir -p "$STATE_DIR/cli"
  printf '{"failed": true, "checked_at": %s}\n' "$(date +%s)" \
    >"$STATE_DIR/cli/version_check.json"
  GB_CONFIG="$STATE_DIR/cli" \
  GBSERVER_HOST="$(bash "$DEMO_BIN/demo-server" url)" gb_cli "$@"
}

# ensure_server -- start the demo gbserver (idempotent).
ensure_server() { bash "$DEMO_BIN/demo-server" start; }

# prod ARGS... -- the demo gbserver under the "production" profile
# (development_server: false, approval required, catalogue mirrors, space
# steps refused). The plain-http approvals and mirrors are demo-only:
# loopback, no transport authentication.
prod() { DEMO_SERVER_PROFILE=production bash "$DEMO_BIN/demo-server" "$@"; }

# gb_prod ARGS... -- this checkout's CLI, talking to the production server.
# It uses its own config dir, .state/cli-production, so it never shares the
# update-check state with the development CLI. The production URL is resolved
# on each call, so the server may be started after this library is sourced.
gb_prod() {
  local prod_url
  prod_url=$(prod url)
  mkdir -p "$STATE_DIR/cli-production"
  printf '{"failed": true, "checked_at": %s}\n' "$(date +%s)" \
    >"$STATE_DIR/cli-production/version_check.json"
  GB_CONFIG="$STATE_DIR/cli-production" GBSERVER_HOST="$prod_url" gb_cli "$@"
}

# sync_mirror ORG REPO -- refresh the bare mirror the server fetches from.
# The demo repos are public, so the mirror is cloned anonymously.
sync_mirror() {
  local org=${1:?org} repo=${2:?repo}
  local bare="$GIT_MIRRORS/$org/$repo.git"
  if [[ -d "$bare" ]]; then
    git -C "$bare" remote update --prune >/dev/null 2>&1 \
      || die "cannot update the mirror of $org/$repo"
  else
    mkdir -p "$GIT_MIRRORS/$org"
    git clone -q --mirror "$PUBLIC_GIT_URL/$org/$repo.git" "$bare" \
      || die "cannot mirror $org/$repo from the public git host"
  fi
}

# catalogue_uri ORG REPO -- the git+file URI of a catalogue's mirror.
catalogue_uri() { printf 'git+file://%s/%s/%s.git\n' "$GIT_MIRRORS" "$1" "$2"; }

# latest_version ORG REPO -- the highest version with a record in the records repo.
latest_version() {
  local releases="$WORK/$1/$2-releases"
  git -C "$releases" pull -q --ff-only >/dev/null 2>&1 || true
  find "$releases" -maxdepth 1 -name '*.json' -exec basename {} .json \; \
    | sort -t. -k1,1n -k2,2n -k3,3n | tail -1
}

# record_field ORG REPO VERSION FIELD -- a top-level field of a release record.
record_field() {
  gb_python - "$WORK/$1/$2-releases/$3.json" "$4" <<'PY'
import json, sys
print(json.load(open(sys.argv[1]))[sys.argv[2]])
PY
}

# pin NAME ORG REPO VERSION COMMIT [CREDENTIAL] -- set the space's only pin.
# Rewrites the catalogues: list of the demo server's space.yaml.
pin() {
  local name=$1 org=$2 repo=$3 version=$4 commit=$5 credential=${6:-}
  pin_uri "$name" "$(catalogue_uri "$org" "$repo")" "$version" "$commit" "$credential"
}

# pin_uri NAME URI VERSION COMMIT [CREDENTIAL] [DIGEST] -- as pin, with an
# explicit URI.  DIGEST is written as the pin's digest field: a PyPI pin
# names the wheel's sha256 there (required), an OCI pin's uri already names
# the manifest digest (so DIGEST is rarely given for OCI).  PIN_SPACE names
# the space.yaml to rewrite; it defaults to the development server's space,
# so a scenario that pins into another profile sets it.  It also drops
# catalogue_mappings: a saved namespace default names an entry of the pins it
# was written for, not of the one pin written here.
pin_uri() {
  local space="${PIN_SPACE:-$(bash "$DEMO_BIN/demo-server" space-dir)/space.yaml}"
  gb_python - "$space" "$@" <<'PY'
import sys
import yaml
path, name, uri, version, commit = sys.argv[1:6]
credential = sys.argv[6] if len(sys.argv) > 6 else ""
digest = sys.argv[7] if len(sys.argv) > 7 else ""
space = yaml.safe_load(open(path))
entry = {"name": name, "uri": uri, "version": version, "commit": commit}
if credential:
    entry["credential"] = credential
if digest:
    entry["digest"] = digest
space["catalogues"] = [entry]
space.pop("catalogue_mappings", None)
open(path, "w").write(yaml.safe_dump(space, sort_keys=False))
PY
}

# show_pin -- print the space's catalogues: list, paths shortened. PIN_SPACE
# selects the space, as for pin_uri.
show_pin() {
  local space="${PIN_SPACE:-$(bash "$DEMO_BIN/demo-server" space-dir)/space.yaml}"
  show "cat space.yaml   # catalogues:"
  gb_python - "$space" "$STATE_DIR" <<'PY'
import sys
import yaml
space = yaml.safe_load(open(sys.argv[1]))
text = yaml.safe_dump({"catalogues": space.get("catalogues", [])}, sort_keys=False)
print(text.replace(sys.argv[2], ".state"))
PY
}

# show_mappings -- print the space's catalogue_mappings, paths shortened.
show_mappings() {
  local space
  space="$(bash "$DEMO_BIN/demo-server" space-dir)/space.yaml"
  show "cat space.yaml   # catalogue_mappings:"
  gb_python - "$space" "$STATE_DIR" <<'PY'
import sys
import yaml
space = yaml.safe_load(open(sys.argv[1]))
text = yaml.safe_dump(
    {"catalogue_mappings": space.get("catalogue_mappings", {})}, sort_keys=False
)
print(text.replace(sys.argv[2], ".state"))
PY
}

# publish_channel CHANNEL ORG -- publish the signed channel index
# bin/step-release-job leaves in .state/channels/<channel> as the git
# repository the server fetches: a working clone under .state/work/channels/
# pushed to the bare repository .state/git/channels/<channel>.git (the uri the
# demo server's accepted_channels names).  A channel repository carries the
# keys it vouches for, so the org's CI public key is copied in as
# keys/<fingerprint>.pem.  Idempotent: nothing is committed or pushed when the
# index and the key did not change.
publish_channel() {
  local channel=${1:?channel name required}
  local org=${2:?organisation required}
  local signed="$STATE_DIR/channels/$channel"
  local work="$WORK/channels/$channel"
  local bare="$GIT_MIRRORS/channels/$channel.git"
  local pub="$STATE_DIR/keys/$org-ci.pub"
  local fingerprint

  require_file "$signed/channel.yaml"
  require_file "$signed/channel.yaml.sig"
  require_file "$pub"

  fingerprint=$(gb_python - "$pub" <<'PY'
import sys
from pathlib import Path

from gbcommon.catalogue.signing import public_key_fingerprint

print(public_key_fingerprint(Path(sys.argv[1]).read_bytes()))
PY
)

  if [[ ! -d "$work/.git" ]]; then
    rm -rf "$work"
    mkdir -p "$work"
    git -C "$work" init -q -b main
  fi
  set_git_remote "$work" origin "$bare"
  # Follow the published history when there is one, so a working clone lost
  # between runs is rebuilt on top of the repository instead of diverging.
  if [[ -d "$bare" ]]; then
    git -C "$work" fetch -q origin >/dev/null 2>&1 || true
    if git -C "$work" rev-parse -q --verify origin/main >/dev/null 2>&1; then
      git -C "$work" reset -q --hard origin/main
    fi
  fi

  cp "$signed/channel.yaml" "$signed/channel.yaml.sig" "$work/"
  mkdir -p "$work/keys"
  cp "$pub" "$work/keys/$fingerprint.pem"
  if [[ -n "$(git -C "$work" status --porcelain)" ]]; then
    git -C "$work" add -A
    git_commit_as "$work" "Demo Channel Maintainer" "channel@demo.localhost" \
      "publish the $channel channel index"
  fi
  if [[ ! -d "$bare" ]]; then
    mkdir -p "$GIT_MIRRORS/channels"
    git init -q --bare -b main "$bare"
  fi
  git -C "$work" push -q origin main \
    || die "cannot publish the $channel channel repository at $bare"
}

# subscribe_channels NAME... -- set the space's channels: list to the named
# channels (a bare subscription each: no priority, schedule or narrowing).
# The catalogue pins are untouched.
subscribe_channels() {
  local space="${PIN_SPACE:-$(bash "$DEMO_BIN/demo-server" space-dir)/space.yaml}"
  [[ $# -gt 0 ]] || die "subscribe_channels needs a channel name"
  gb_python - "$space" "$@" <<'PY'
import sys

import yaml

path = sys.argv[1]
space = yaml.safe_load(open(path)) or {}
space["channels"] = [{"name": name} for name in sys.argv[2:]]
with open(path, "w") as handle:
    handle.write(yaml.safe_dump(space, sort_keys=False))
PY
}

# show_channels -- print the space's channels: list, paths shortened.
show_channels() {
  local space
  space="$(bash "$DEMO_BIN/demo-server" space-dir)/space.yaml"
  show "cat space.yaml   # channels:"
  gb_python - "$space" "$STATE_DIR" <<'PY'
import sys

import yaml

space = yaml.safe_load(open(sys.argv[1]))
text = yaml.safe_dump({"channels": space.get("channels", [])}, sort_keys=False)
print(text.replace(sys.argv[2], ".state"))
PY
}

# build_file NAME CONFIG_YAML [STEP_URI] -- write a one-target build running
# eval/toy-accuracy@1 with CONFIG_YAML (an inline YAML mapping); prints the
# path.  STEP_URI defaults to the qualified catalogue reference; pass an
# unqualified name for a build whose --with-step override serves it (an
# override applies to the unqualified name).  A catalogue step is named in the
# qualified form space://steps/<catalogue>:<step>@<major>, with the catalogue's
# record name.
build_file() {
  local name=$1 config=$2
  local step_uri=${3:-space://steps/acme-eval:eval/toy-accuracy@1}
  local path="$SCRATCH/$name.yaml"
  cat >"$path" <<EOF
granite.build:
  name: $name
  targets:
    accuracy:
      environment_uri: space://environments/bash
      outputs:
        results:
          uri: "env:///tmp/gb-demo-$name"
          type: fileset
      steps:
        - step_uri: $step_uri
          config: $config
EOF
  printf '%s\n' "$path"
}

# build_id_from OUTPUT -- the first build UUID printed in OUTPUT.
build_id_from() {
  { grep -Eo '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}' <<<"$1" || true; } | head -1
}

# shorten -- filter: replace local paths with short ones, drop log lines.
shorten() {
  grep -v '^\[[0-9]' | sed -e "s|$STATE_DIR|.state|g" -e "s|$DEMO_DIR|demo/catalogue|g" || true
}

# _start_build CLI FILE [ARGS] -- submit a build with CLI; prints its id (the
# CLI output goes to stderr).  ARGS are passed to `build start` as-is: the
# scenarios use --skip-validation to keep the submit from validating the
# build in the server's own process first (that validation resolves the
# steps, fetching catalogue trees into the store the runner then cache-hits).
_start_build() {
  local cli=$1 file=$2 out id
  shift 2
  if [[ $# -gt 0 ]]; then
    show "$cli build start -f $(basename "$file") $*"
  else
    show "$cli build start -f $(basename "$file")"
  fi
  out=$("$cli" build start -f "$file" "$@" 2>&1) || { printf '%s\n' "$out" | grep -v '^\[' | tail -20 >&2; return 1; }
  id=$(build_id_from "$out")
  [[ -n "$id" ]] || { printf '%s\n' "$out" | grep -v '^\[' | tail -20 >&2; return 1; }
  printf 'build %s submitted\n' "$id" >&2
  printf '%s\n' "$id"
}

# start_build FILE -- submit a build to the development server.
start_build() { _start_build gb "$@"; }

# start_build_prod FILE -- submit a build to the production server.
start_build_prod() { _start_build gb_prod "$@"; }

# _build_status CLI ID -- the build's status word (success, failed, invalid, ...).
_build_status() {
  "$1" build status "$2" --format json 2>/dev/null \
    | gb_python -c 'import json,sys; print(json.load(sys.stdin)["details"]["status"])' \
    2>/dev/null || echo unknown
}

# build_status ID -- the development server's build status word.
build_status() { _build_status gb "$1"; }

# build_status_prod ID -- the production server's build status word.
build_status_prod() { _build_status gb_prod "$1"; }

# _wait_build CLI ID [TIMEOUT] -- wait until the build finishes; prints its status.
_wait_build() {
  local cli=$1 id=$2 timeout=${3:-180} start=$SECONDS st
  show "$cli build status $id"
  while :; do
    st=$(_build_status "$cli" "$id")
    case "$st" in
      success|failed|invalid|cancelled|canceled) break ;;
    esac
    (( SECONDS - start < timeout )) || { st="timeout($st)"; break; }
    sleep 3
  done
  printf 'status: %s\n' "$st" >&2
  printf '%s\n' "$st"
}

# wait_build ID [TIMEOUT] -- wait on the development server; prints the status.
wait_build() { _wait_build gb "$@"; }

# wait_build_prod ID [TIMEOUT] -- wait on the production server.
wait_build_prod() { _wait_build gb_prod "$@"; }

# _step_catalogue_json URL ID -- the catalogue lineage of the build's first
# step, as JSON, with local paths shortened. Read from the REST API
# (builds/ID/status2): the CLI does not print step metadata yet.
_step_catalogue_json() {
  curl -fsS "$1/api/v1/builds/$2/status2" \
    | gb_python -c '
import json, sys
state = sys.argv[1]
data = json.load(sys.stdin)
def walk(node):
    if isinstance(node, dict):
        meta = node.get("metadata")
        if isinstance(meta, dict) and "catalogue" in meta:
            yield json.loads(meta["catalogue"])
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)
found = next(walk(data), None)
text = json.dumps(found, indent=2, sort_keys=True) if found else "null"
print(text.replace(state, ".state"))
' "$STATE_DIR"
}

# step_catalogue_json ID -- the development server's step catalogue lineage.
step_catalogue_json() {
  _step_catalogue_json "$(bash "$DEMO_BIN/demo-server" url)" "$1"
}

# step_catalogue_json_prod ID -- the production server's step catalogue lineage.
step_catalogue_json_prod() {
  _step_catalogue_json "$(prod url)" "$1"
}

# _lineage_field CMD ID FIELD -- one field of a step's catalogue lineage.
_lineage_field() {
  "$1" "$2" | gb_python -c 'import json,sys; print((json.load(sys.stdin) or {}).get(sys.argv[1], ""))' "$3"
}

# lineage_field ID FIELD -- one field of the development server's lineage.
lineage_field() { _lineage_field step_catalogue_json "$1" "$2"; }

# lineage_field_prod ID FIELD -- one field of the production server's lineage.
lineage_field_prod() { _lineage_field step_catalogue_json_prod "$1" "$2"; }

# _results_json SERVER_HOME ID -- the results.json the toy step wrote.
_results_json() {
  local f
  f=$(find "$1/workdir/llm-build-$2" -path '*/results/results.json' 2>/dev/null | head -1)
  [[ -n "$f" ]] && cat "$f"
}

# results_json ID -- results from the development server's workdir.
results_json() { _results_json "$STATE_DIR/server/home" "$1"; }

# results_json_prod ID -- results from the production server's workdir.
results_json_prod() { _results_json "$STATE_DIR/server-production/home" "$1"; }
