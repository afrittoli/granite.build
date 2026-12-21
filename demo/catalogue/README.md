# Local catalogue demo infrastructure

This directory runs local stand-ins for the external services a Granite.build
channels demo talks to. It uses `podman compose` when available, otherwise
`docker compose`, and publishes every port on `127.0.0.1` only.

## Hard rule: everything stays local

Nothing in this demo may upload to, read from, or otherwise contact a public
service. No default index, registry or git URL points anywhere except
`localhost` / `127.0.0.1`. Pulling the container images themselves from their
public registries is the only allowed network access; once the containers are
running, all traffic stays inside the host and the compose network. The pypi
servers run with `--disable-fallback`, so a missing package is a 404 rather than
a redirect to public PyPI.

## Services

| Service | Stands in for | Host URL | Container port | Credentials |
|---|---|---|---|---|
| `public-git` | `github.com` | <http://127.0.0.1:3001/> | 3000 | `demo-admin` (password in `.state/forgejo-admin-password`) |
| `internal-git` | an internal git host | <http://127.0.0.1:3002/> | 3000 | `demo-admin` (same password) |
| `public-pypi` | PyPI | <http://127.0.0.1:8081/simple/> | 8080 | `demo:demo` |
| `internal-pypi` | an internal Python index | <http://127.0.0.1:8082/simple/> | 8080 | `demo:demo` |
| `public-oci` | a public OCI registry | <http://127.0.0.1:5001/v2/> | 5000 | anonymous |
| `internal-oci` | an internal OCI registry | <http://127.0.0.1:5002/v2/> | 5000 | anonymous |

Both git hosts use Forgejo 11 with SQLite, `INSTALL_LOCK`, registration and
Actions disabled, and no mailer. Their `ROOT_URL` is
`http://localhost:<host port>/`, so generated clone URLs point at localhost.

Both Python indexes are `pypiserver` with upload, download and listing protected
by the `demo:demo` htpasswd (stored under `.state/`). Both registries are
`zot-minimal` with filesystem storage and no authentication.

## Start

Requirements: `podman compose` or `docker compose`, plus `openssl` and
`python3` (`htpasswd` from Apache utils is used when present, with an
`openssl passwd` fallback).

```shell
bash bin/demo-up
```

The script starts the containers, waits up to 120 seconds per service for its
health endpoint, creates the Forgejo admin, an API token per Forgejo, the demo
organisations and the demo signing keys, then prints a URL summary. It is
idempotent: an existing token file or key is reused, and "already exists"
responses are ignored.

Generated state lives in `.state/` (git-ignored):

- `forgejo-admin-password`: the `demo-admin` password, shared by both hosts.
- `public-git.token`, `internal-git.token`: API tokens for `demo-admin`.
- `public-pypi/`, `internal-pypi/`: bind-mounted `/data` for each index,
  including its `.htpasswd` and `packages/` directory.
- `keys/`: EC P-256 signing keys (`acme-ci`, `granite-ci`, `org-security`,
  `mallory`), each `<name>.key` (PKCS#8 PEM, mode 0600) and `<name>.pub`
  (SPKI PEM).

Organisations created by `demo-up`:

- `public-git`: `acme`, `granite`, `community`
- `internal-git`: `mirrors`, `security`, `platform`

## Step release and channels

After `bash bin/demo-up`, seed the toy repositories into the public git host:

```shell
bash bin/seed-repos
```

These scripts run `bin/gb`, which runs this checkout's `gb` CLI, and only ever
talk to the local services listed above.

- `bin/seed-repos`: create the `acme/eval-steps`, `granite/core` and
  `acme/recipes` repositories on `public-git` (an existing repository is left
  alone), keep a working clone of each under `.state/work/<org>/<repo>`, and
  push `main`. It is idempotent.
- `bin/step-release-job <org>/<repo>`: the stand-in for a protected per-step
  release workflow. It refuses unless the working clone is a clean `main` that
  matches the public origin. Every step in the repository is released on its
  own version (`gb step release`): the signed step release record is committed
  to the catalogue's records repository, `<org>/<repo>-releases`, as
  `<step>/<version>.json` and `.sig`, and the annotated tag
  `<step>/v<version>` is pushed to the catalogue repository itself. Afterwards
  the channel index of the channel the repository belongs to
  (`channels/<channel>/channel.yaml` in this checkout) is checked and signed
  (`gb channel sign`) with the organisation's CI key; the signed copy and its
  signature live in `.state/channels/<channel>/`, so nothing in this checkout
  is written to.

A typical run:

```shell
bash bin/seed-repos
bash bin/step-release-job acme/eval-steps
```

## Scenarios

`scenarios/` holds one script per demo scenario, recordable as CLI videos, and
`bin/demo-server` starts the standalone gbserver they use (port 8091, state in
`.state/server`). See [scenarios/README.md](scenarios/README.md).

```shell
bash scenarios/run-all.sh
bash bin/demo-server stop
```

## Stop

```shell
bash bin/demo-down
```

Stops and removes the containers and networks but keeps the named volumes
(Forgejo and zot data) and `.state/`, so a later `bash bin/demo-up` resumes
where it left off.

## Reset

```shell
bash bin/demo-reset --yes
```

Removes the containers, the named volumes and `.state/`. Without `--yes` it
refuses to run.
