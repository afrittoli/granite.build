#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Shared helpers for the local catalogue demo. Source this file; do not run it.

DEMO_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
# This file lives in demo/catalogue/bin, so two levels up is the repository root.
REPO_ROOT=$(cd -- "$DEMO_DIR/../.." && pwd)
STATE_DIR="$DEMO_DIR/.state"
COMPOSE_FILE="$DEMO_DIR/compose.yaml"
PROJECT_NAME=${DEMO_PROJECT_NAME:-gb-demo-catalogue}

# The one and only gb CLI of this checkout.
GB_BIN="$DEMO_DIR/bin/gb"

# gb_cli ARGS... -- run this checkout's CLI through the bin/gb shim.  Calling
# it with bash keeps the scripts working even when the executable bit has not
# been set on a fresh checkout.
gb_cli() {
  bash "$GB_BIN" "$@"
}

# Every URL any script in this directory may use.  They are all local service
# URLs; nothing else is reachable from the demo.  Keep them here: the other
# scripts compose their endpoints from these variables.
PUBLIC_GIT_URL='http://127.0.0.1:3001'
INTERNAL_GIT_URL='http://127.0.0.1:3002'
PUBLIC_PYPI_URL='http://127.0.0.1:8081'
INTERNAL_PYPI_URL='http://127.0.0.1:8082'
PUBLIC_OCI_URL='http://127.0.0.1:5001'
INTERNAL_OCI_URL='http://127.0.0.1:5002'

log() { printf '[demo] %s\n' "$*" >&2; }

die() { printf '[demo] error: %s\n' "$*" >&2; exit 1; }

# service_url SERVICE -- print the host-side base URL of a compose service.
service_url() {
  case "${1:-}" in
    public-git)    printf '%s\n' "$PUBLIC_GIT_URL" ;;
    internal-git)  printf '%s\n' "$INTERNAL_GIT_URL" ;;
    public-pypi)   printf '%s\n' "$PUBLIC_PYPI_URL" ;;
    internal-pypi) printf '%s\n' "$INTERNAL_PYPI_URL" ;;
    public-oci)    printf '%s\n' "$PUBLIC_OCI_URL" ;;
    internal-oci)  printf '%s\n' "$INTERNAL_OCI_URL" ;;
    *)
      printf '[demo] error: unknown service %s\n' "${1:-}" >&2
      return 1
      ;;
  esac
}

# require_file PATH -- die unless PATH is a non-empty file.
require_file() {
  local path=${1:?path required}
  [[ -s "$path" ]] || die "missing $path (run bin/demo-up first)"
}

# git_auth_url BASE TOKEN PATH -- print an HTTP clone URL for demo-admin.
# The token is only ever passed as an argument; callers must not echo the
# result.  BASE is one of the *_GIT_URL variables above.
git_auth_url() {
  local base=${1:?base URL required}
  local token=${2:?token required}
  local path=${3:?repository path required}
  printf 'http://demo-admin:%s@%s/%s\n' "$token" "${base#*://}" "$path"
}

# git_with_token DIR TOKEN ARGS... -- run git in DIR, hiding TOKEN from output.
# Git prints remote URLs (credentials included) in some messages, so every
# git call that talks to a git host goes through here.
git_with_token() {
  local dir=${1:?directory required}
  local token=${2:?token required}
  shift 2
  local output status

  if output=$(git -C "$dir" "$@" 2>&1); then
    status=0
  else
    status=$?
  fi

  output=${output//"$token"/***}
  if [[ -n "$output" ]]; then
    printf '%s\n' "$output" >&2
  fi
  return "$status"
}

# set_git_remote DIR NAME URL -- add or update a remote.
set_git_remote() {
  local dir=${1:?directory required}
  local name=${2:?remote name required}
  local url=${3:?remote URL required}

  if git -C "$dir" remote get-url "$name" >/dev/null 2>&1; then
    git -C "$dir" remote set-url "$name" "$url"
  else
    git -C "$dir" remote add "$name" "$url"
  fi
}

# git_commit_as DIR NAME EMAIL MESSAGE -- commit with an explicit identity.
git_commit_as() {
  local dir=${1:?directory required}
  local name=${2:?name required}
  local email=${3:?email required}
  local message=${4:?message required}

  GIT_AUTHOR_NAME="$name" GIT_AUTHOR_EMAIL="$email" \
  GIT_COMMITTER_NAME="$name" GIT_COMMITTER_EMAIL="$email" \
    git -C "$dir" commit -q -m "$message"
}

# The Python that runs gb and gbserver: GB_PYTHON, else the repo's .venv, else
# python3. It needs the repo's dependencies (PyYAML, click, ...).
if [ -z "${GB_PYTHON:-}" ] && [ -x "$REPO_ROOT/.venv/bin/python" ]; then
  GB_PYTHON="$REPO_ROOT/.venv/bin/python"
fi
export GB_PYTHON="${GB_PYTHON:-python3}"
if ! "$GB_PYTHON" -c 'import yaml, click' 2>/dev/null; then
  echo "lib.sh: $GB_PYTHON cannot import yaml and click; set GB_PYTHON to the repo's virtualenv Python" >&2
  exit 1
fi

# gb_python ARGS... -- run the Python that runs bin/gb, with gbcommon on the path.
gb_python() {
  PYTHONPATH="$REPO_ROOT/src" "${GB_PYTHON:-python3}" "$@"
}

# sha256_file FILE -- print the lowercase hex SHA-256 of FILE's bytes.
sha256_file() {
  gb_python - "${1:?file required}" <<'PY'
import hashlib
import sys
from pathlib import Path

print(hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest())
PY
}

# catalogue_field ROOT FIELD -- print a field (name, version) of catalogue.yaml.
# Uses the catalogue loader so the value is validated exactly as releases see it.
catalogue_field() {
  local root=${1:?catalogue root required}
  local field=${2:?field required}

  gb_python - "$root" "$field" <<'PY'
import sys
from pathlib import Path

from gbcommon.catalogue.release import load_catalogue

manifest = load_catalogue(Path(sys.argv[1]))
print(getattr(manifest, sys.argv[2]))
PY
}

# forgejo_api_status SVC METHOD PATH BODY_FILE [JSON] -- call a Forgejo REST
# endpoint, write the response body to BODY_FILE and print the HTTP status
# code.  Unlike forgejo_api this exposes the code, so a caller can tell a 409
# ("already exists") from a real failure without reading the body.
forgejo_api_status() {
  local svc=${1:?service required}
  local method=${2:?method required}
  local path=${3:?path required}
  local body_file=${4:?body file required}
  local data=${5:-}
  local base token_file password_file
  local args code

  base=$(service_url "$svc") || return 1
  token_file="$STATE_DIR/$svc.token"
  password_file="$STATE_DIR/forgejo-admin-password"

  args=(-sS -X "$method" -H 'Accept: application/json')
  if [[ -s "$token_file" ]]; then
    args+=(-H "Authorization: token $(<"$token_file")")
  elif [[ -s "$password_file" ]]; then
    args+=(-u "demo-admin:$(<"$password_file")")
  fi
  if [[ -n "$data" ]]; then
    args+=(-H 'Content-Type: application/json' --data "$data")
  fi

  code=$(curl "${args[@]}" -o "$body_file" -w '%{http_code}' "$base$path") \
    || return 1
  printf '%s\n' "$code"
}

# ensure_forgejo_repo SVC ORG REPO -- create a repository, ignoring a 409.
ensure_forgejo_repo() {
  local svc=${1:?service required}
  local org=${2:?organisation required}
  local repo=${3:?repository required}
  local payload body_file code body

  body_file=$(mktemp "${TMPDIR:-/tmp}/gb-demo-forgejo.XXXXXX")
  payload=$(printf '{"name":"%s","private":false}' "$repo")

  if ! code=$(forgejo_api_status "$svc" POST \
      "/api/v1/orgs/$org/repos" "$body_file" "$payload"); then
    rm -f "$body_file"
    die "cannot reach $svc to create $org/$repo"
  fi

  case "$code" in
    2??)
      log "created repository $org/$repo on $svc"
      ;;
    409)
      log "repository $org/$repo already exists on $svc"
      ;;
    *)
      body=$(<"$body_file")
      rm -f "$body_file"
      die "failed to create $org/$repo on $svc (HTTP $code): $body"
      ;;
  esac
  rm -f "$body_file"
}

# detect_compose -- fill the COMPOSE array with the compose command to use.
# Prefers `podman compose`, falls back to `docker compose`. Set DEMO_COMPOSE to
# override (for example DEMO_COMPOSE="docker compose").
detect_compose() {
  [[ -f "$COMPOSE_FILE" ]] || die "missing compose file: $COMPOSE_FILE"

  if [[ -n "${DEMO_COMPOSE:-}" ]]; then
    # Word splitting is intentional: DEMO_COMPOSE is a command line.
    # shellcheck disable=SC2206
    COMPOSE=( ${DEMO_COMPOSE} -f "$COMPOSE_FILE" )
  elif command -v podman >/dev/null 2>&1 \
    && podman compose version >/dev/null 2>&1; then
    COMPOSE=( podman compose -f "$COMPOSE_FILE" )
  elif command -v docker >/dev/null 2>&1 \
    && docker compose version >/dev/null 2>&1; then
    COMPOSE=( docker compose -f "$COMPOSE_FILE" )
  else
    die "neither 'podman compose' nor 'docker compose' is available"
  fi

  # Keep volume and network names stable no matter where the script is run.
  export COMPOSE_PROJECT_NAME="$PROJECT_NAME"
  log "using compose command: ${COMPOSE[*]}"
}

# wait_http URL TIMEOUT -- poll URL until it returns 2xx or TIMEOUT seconds pass.
wait_http() {
  local url=${1:?url required}
  local timeout=${2:-120}
  local start=$SECONDS

  while (( SECONDS - start < timeout )); do
    if curl -fsS --max-time 5 -o /dev/null "$url" 2>/dev/null; then
      log "ready: $url"
      return 0
    fi
    sleep 2
  done

  printf '[demo] error: timed out after %ss waiting for %s\n' "$timeout" "$url" >&2
  return 1
}

# forgejo_api SVC METHOD PATH [JSON] -- call a Forgejo REST endpoint.
# Uses the stored API token when present, otherwise the admin credentials.
# Prints the response body and returns non-zero for HTTP 4xx/5xx, so callers
# can still inspect an error such as "already exists".
forgejo_api() {
  local svc=${1:?service required}
  local method=${2:?method required}
  local path=${3:?path required}
  local data=${4:-}
  local base token_file password_file
  local args out body http_code

  base=$(service_url "$svc") || return 1
  token_file="$STATE_DIR/$svc.token"
  password_file="$STATE_DIR/forgejo-admin-password"

  args=(-sS -X "$method" -H 'Accept: application/json')
  if [[ -s "$token_file" ]]; then
    args+=(-H "Authorization: token $(<"$token_file")")
  elif [[ -s "$password_file" ]]; then
    args+=(-u "demo-admin:$(<"$password_file")")
  fi
  if [[ -n "$data" ]]; then
    args+=(-H 'Content-Type: application/json' --data "$data")
  fi

  # Append the status on its own last line; that keeps the body intact and
  # avoids depending on --fail-with-body (curl < 7.76).
  out=$(curl "${args[@]}" -w '\n%{http_code}' "$base$path") || return 1
  http_code=${out##*$'\n'}
  body=${out%$'\n'*}

  printf '%s' "$body"
  case "$http_code" in
    2??) return 0 ;;
    *) return 1 ;;
  esac
}

# compose_exec SVC CMD... -- run CMD as the image's git user inside SVC.
compose_exec() {
  local svc=${1:?service required}
  shift
  local args=(exec) help

  # docker compose allocates a TTY by default and then refuses to run without
  # one; add -T when the provider supports it (podman-compose does not always).
  help=$("${COMPOSE[@]}" exec --help 2>&1 || true)
  case "$help" in
    *-T*) args+=(-T) ;;
  esac

  "${COMPOSE[@]}" "${args[@]}" -u git "$svc" "$@"
}

# The demo's throwaway repos are never signed, whatever the user's global git
# config says (commit signing through an agent would prompt or fail here).
export GIT_CONFIG_COUNT=2
export GIT_CONFIG_KEY_0=commit.gpgsign GIT_CONFIG_VALUE_0=false
export GIT_CONFIG_KEY_1=tag.gpgsign GIT_CONFIG_VALUE_1=false
