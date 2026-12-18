#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Shared helpers for the local catalogue demo. Source this file; do not run it.

DEMO_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
STATE_DIR="$DEMO_DIR/.state"
COMPOSE_FILE="$DEMO_DIR/compose.yaml"
PROJECT_NAME=${DEMO_PROJECT_NAME:-gb-demo-catalogue}

log() { printf '[demo] %s\n' "$*" >&2; }

die() { printf '[demo] error: %s\n' "$*" >&2; exit 1; }

# service_url SERVICE -- print the host-side base URL of a compose service.
service_url() {
  case "${1:-}" in
    public-git)    printf '%s\n' 'http://127.0.0.1:3001' ;;
    internal-git)  printf '%s\n' 'http://127.0.0.1:3002' ;;
    public-pypi)   printf '%s\n' 'http://127.0.0.1:8081' ;;
    internal-pypi) printf '%s\n' 'http://127.0.0.1:8082' ;;
    public-oci)    printf '%s\n' 'http://127.0.0.1:5001' ;;
    internal-oci)  printf '%s\n' 'http://127.0.0.1:5002' ;;
    *)
      printf '[demo] error: unknown service %s\n' "${1:-}" >&2
      return 1
      ;;
  esac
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
