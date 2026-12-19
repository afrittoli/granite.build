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

# pin_uri NAME URI VERSION COMMIT [CREDENTIAL] -- as pin, with an explicit URI.
# It also drops catalogue_mappings: a saved namespace default names an entry of
# the pins it was written for, not of the one pin written here.
pin_uri() {
  local space
  space="$(bash "$DEMO_BIN/demo-server" space-dir)/space.yaml"
  gb_python - "$space" "$@" <<'PY'
import sys
import yaml
path, name, uri, version, commit = sys.argv[1:6]
credential = sys.argv[6] if len(sys.argv) > 6 else ""
space = yaml.safe_load(open(path))
entry = {"name": name, "uri": uri, "version": version, "commit": commit}
if credential:
    entry["credential"] = credential
space["catalogues"] = [entry]
space.pop("catalogue_mappings", None)
open(path, "w").write(yaml.safe_dump(space, sort_keys=False))
PY
}

# show_pin -- print the space's catalogues: list, paths shortened.
show_pin() {
  local space
  space="$(bash "$DEMO_BIN/demo-server" space-dir)/space.yaml"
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

# start_build FILE -- submit a build; prints its id (the CLI output goes to stderr).
start_build() {
  local out id
  show "gb build start -f $(basename "$1")"
  out=$(gb build start -f "$1" 2>&1) || { printf '%s\n' "$out" | grep -v '^\[' | tail -20 >&2; return 1; }
  id=$(build_id_from "$out")
  [[ -n "$id" ]] || { printf '%s\n' "$out" | grep -v '^\[' | tail -20 >&2; return 1; }
  printf 'build %s submitted\n' "$id" >&2
  printf '%s\n' "$id"
}

# build_status ID -- the build's status word (success, failed, invalid, ...).
build_status() {
  gb build status "$1" --format json 2>/dev/null \
    | gb_python -c 'import json,sys; print(json.load(sys.stdin)["details"]["status"])' \
    2>/dev/null || echo unknown
}

# wait_build ID [TIMEOUT] -- wait until the build finishes; prints its status.
wait_build() {
  local id=$1 timeout=${2:-180} start=$SECONDS st
  show "gb build status $id"
  while :; do
    st=$(build_status "$id")
    case "$st" in
      success|failed|invalid|cancelled|canceled) break ;;
    esac
    (( SECONDS - start < timeout )) || { st="timeout($st)"; break; }
    sleep 3
  done
  printf 'status: %s\n' "$st" >&2
  printf '%s\n' "$st"
}

# step_catalogue_json ID -- the catalogue lineage of the build's first step, as
# JSON, with local paths shortened. Read from the REST API (builds/ID/status2):
# the CLI does not print step metadata yet.
step_catalogue_json() {
  curl -fsS "$(bash "$DEMO_BIN/demo-server" url)/api/v1/builds/$1/status2" \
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

# lineage_field ID FIELD -- one field of the step's catalogue lineage.
lineage_field() {
  step_catalogue_json "$1" | gb_python -c 'import json,sys; print((json.load(sys.stdin) or {}).get(sys.argv[1], ""))' "$2"
}

# results_json ID -- the results.json the toy step wrote, from the server's workdir.
results_json() {
  local f
  f=$(find "$STATE_DIR/server/home/workdir/llm-build-$1" -path '*/results/results.json' 2>/dev/null | head -1)
  [[ -n "$f" ]] && cat "$f"
}
