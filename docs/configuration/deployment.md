# Deployment settings

> **Audience:** operators configuring what one gbserver installation is (standalone or shared, its
> name, database schema, public space, images, …). For the full env-var list see
> [environment-variables.md](environment-variables.md).

Each gbserver installation is a **deployment**. Its settings
([`src/gbserver/types/deployment.py`](../../src/gbserver/types/deployment.py)) are resolved from, lowest
precedence first:

1. built-in defaults, which describe a local standalone server;
2. a YAML file named by `GBSERVER_DEPLOYMENT_CONFIG` (keys are the field names below);
3. the `GBSERVER_*` environment variables.

Nothing deployment-specific is built into the code: a shared server sets its own values.

| Field (YAML key) | Env var | Default | Purpose |
|------------------|---------|---------|---------|
| `mode` | `GBSERVER_MODE` | `standalone` | `standalone` or `shared`; see [Server mode](#server-mode-gbserver_mode). |
| `deployment_name` | `GBSERVER_DEPLOYMENT_NAME` | `standalone` | A label (display, the `gb_environment` step variable, the per-user secret group). **Required in shared mode.** |
| `default_sql_schema` | `GBSERVER_SQL_SCHEMA` | `standalone` | PostgreSQL schema. **Required in shared mode.** |
| `default_pod_namespace` | `GBSERVER_BUILDRUNNERJOB_NAMESPACE` | `default` | Namespace for build-runner jobs. |
| `image_repository` | `GBSERVER_IMAGE_REPOSITORY` | — | gbserver image (no tag) for runner jobs and built-in steps. |
| `buildwatcher_deployment_yaml` | `GBSERVER_BUILDWATCHER_DEPLOYMENT_YAML` | `k8s/dep-build-runner.yaml` | Runner job template (k8s job runner); relative to the working directory. |
| `public_space_git_uri` | `GBSERVER_PUBLIC_SPACE_GIT_URI` | — | The public space's repo. |
| `space_config_branch_name` | `GBSERVER_SPACE_CONFIG_BRANCH_NAME` | `main` | Branch in a space repo holding steps, assetstores, etc. |
| `branch_assets` | `GBSERVER_BRANCH_ASSETS` | — | Branch the CLI reads step/template assets from. |
| `assets_repo_url` | `GBSERVER_ASSETS_REPO_URL` | — | Repo the CLI lists templates and steps from. |
| `default_space` | `GBSERVER_DEFAULT_SPACE` | `standalone` | The space `default` resolves to. |
| `web_ui_url` | `GBSERVER_WEB_UI_URL` | standalone: `http://localhost:<port>/dashboard` | Web UI base URL in build links. |
| `dashboard_instance` | `GBSERVER_DASHBOARD_INSTANCE` | — | Dashboard URL in build links. |
| `server_log_application_name` | `GBSERVER_LOG_APPLICATION_NAME` | `gbserver-standalone` | Application name in log queries. |
| `user_secret_group` | `GBSERVER_USER_SECRET_GROUP` | `_gbuser-<NAME>` | Secret-manager group for per-user secrets. |
| `hf_organization` | `GBSERVER_HF_ORGANIZATION` | — | Default HuggingFace organization for pushes. |
| `hf_enterprise_organizations` | `GBSERVER_HF_ENTERPRISE_ORGANIZATIONS` | all (standalone: the bundled hf store's list) | HF orgs using Enterprise resource groups (JSON list or comma-separated). Advertised to the CLI. |
| `hf_resource_group_suffix` | `GBSERVER_HF_RESOURCE_GROUP_SUFFIX` | — | Appended to space resource-group names (`gbspace-<space>-<suffix>`). |
| `require_prod_safe_artifacts` | `GBSERVER_REQUIRE_PROD_SAFE_ARTIFACTS` | `false` | Reject artifact registrations whose URI isn't production-safe. |
| `catalogue_store_dir` | `GBSERVER_CATALOGUE_STORE_DIR` | `$GBSERVER_DATA_DIR/catalogues` (`~/.gbserver/catalogues`) | Where the channel cache keeps fetched channel indexes and step trees. |
| `accepted_channels` | (YAML only) | none | Channels this server accepts steps from: each entry holds a channel's `name` (its namespace), `uri` (its repository), `keys` (the public key fingerprints allowed to sign its `channel.yaml`) and `gate` (how its new versions are admitted). See [Channels](../channels/README.md). |
| `catalogue_space_steps` | `GBSERVER_CATALOGUE_SPACE_STEPS` | `allow` | `allow`: an unqualified `space://steps/<step>` resolves the space's own steps (legacy, unverified); `refuse`: a build using one for a step that is not a builtin is refused. See [Step namespaces](#step-namespaces). |
| `catalogue_local_recipes` | `GBSERVER_CATALOGUE_LOCAL_RECIPES` | `allow` | `allow`: a build may carry a local recipe (a `recipe.yaml` submitted with the build archive); `refuse`: a build that carries one is refused when it is validated. A build without a recipe is not affected. |
| `catalogue_config_coercion` | `GBSERVER_CATALOGUE_CONFIG_COERCION` | `literal` | `literal`: before a channel step's config is checked against its definition schema, a string is converted when the field's declared type is integer, number or boolean and the string is exactly a literal of that type (`"20"` to 20, `"0.7"` to 0.7, `"true"` to true); `off`: no conversion happens and the string fails the check. A migration aid: the default will change to `off` and the setting will later be removed, so unquoted typed placeholders are the recommended form. |
| `step_sources` | `GBSERVER_STEP_SOURCES` | development/standalone/local: `any`; otherwise `channels-only` | Where a build's steps may come from: `channels-only` admits a channel reference (the `gb` channel included) or a builtin step only; `any` admits anything. A space may narrow it to `channels-only` in its `space.yaml`, never widen it. See [Step sources](../channels/README.md#step-sources). |
| `build_update` / `build_events` | `GBSERVER_BUILD_UPDATE` / `GBSERVER_BUILD_EVENTS` | `true` / `true` | Capabilities advertised to clients. |
| `public_space_lh_subnamespace` | (YAML only) | `public` | Lakehouse namespace of the public space (removed with Lakehouse). |

Steps are distributed through **channels**: signed indexes that list the git repositories a channel
distributes steps from and the step versions it offers. A deployment lists the channels it accepts
in `accepted_channels:` and runs their admission gate; a space subscribes to accepted channels with
a `channels:` list in its `space.yaml`. The server caches fetched channel indexes and verified step
trees under `catalogue_store_dir`. See [Channels](../channels/README.md) for the whole story:
releasing a step, the channel index and its signing, acceptance and the gate, subscriptions, and
recipe lock files.

With the Helm chart, set these under `deploymentSettings:` in your values file
(see [`k8s/chart/values.yaml`](../../k8s/chart/values.yaml)). A blank env var counts as unset.

A shared server that leaves `GBSERVER_DEPLOYMENT_NAME` or `GBSERVER_SQL_SCHEMA` unset refuses to start,
rather than use the standalone name or schema.
Its server components also log a warning for each of the runner image, runner namespace, log
application name, public space repo, web UI URL and dashboard left unset. With job build runners,
`build-watch` refuses to start without a runner image or a readable runner template.
`--server-runtime-config <file>` is an alias for `GBSERVER_DEPLOYMENT_CONFIG`.

gbserver uses the space-config branch only once it has confirmed the branch exists in the space repo.
That check needs the deployment's token for the repo's host: `GBSERVER_GITHUB_TOKEN` for `GB_GH_DOMAIN`
(default `github.com`), or `GBSERVER_GIT_TOKEN_<HOST>` for any other host (see
[environment-variables.md](environment-variables.md#github--git)). Without one, the space loads from the
repo's default branch, and a warning is logged.

Build-runner pods receive the server's resolved settings in `GBSERVER_DEPLOYMENT_CONFIG_JSON`, so they
need no separate configuration.

## Recipes

A build may carry a `recipe.yaml` (see
[Recipes](../builds/build-yaml-specification.md#recipes-recipeyaml)) next to its `build.yaml`.
Its `steps:` mapping names, by channel-qualified reference
(`<channel>:<step>@<major>`), the steps the build takes from the channels its space subscribes to,
each with the version range the resolution must satisfy. A `<recipe-name>.lock.yaml` beside it pins
those references exactly; the recipe and its lock travel with the build archive, and a restart of
the build serves the lock copy the server stored on the first run, never one read from the archive
again. `gb recipe lock` resolves and writes the lock. See
[Lock files](../channels/README.md#lock-files).

A server can turn local recipes off with `catalogue_local_recipes: refuse`: a build that carries a
`recipe.yaml` is refused when it is validated. A build without a recipe is not affected.

## Step namespaces

A `space://steps/<step>` reference is unqualified and resolves the space's own steps only: the
space's `steps/` directory, its `base_uris`, and the builtins. This is legacy step resolution,
kept for migration. Nothing about it is verified, and a step served that way records
`resolution: space` with `verified: false` in its lineage; a step referenced outside the space
(a `file://` path or a direct git URI) records `resolution: file`, also with `verified: false`;
a builtin records `resolution: builtin`.
Subscribing a space to a channel does not change what an unqualified reference means, so a channel
never shadows a step the space already provides.

A step distributed by a channel is named in the qualified form, with the channel's namespace and
the step's major version:

```
space://steps/<channel>:<step>@<major>
```

```yaml
steps:
  - step_uri: space://steps/acme:eval/toy-accuracy@1
```

The namespace is the channel's name — the `channel` of the `channel.yaml` the space's subscription
names. The `@<major>` part is optional; without it the highest major is used. A qualified reference
resolves only through a channel the space subscribes to and never falls back to the space's own
steps: a step the named channel does not distribute fails the build. Its lineage records
`resolution: channel` with what was verified (the release record against the step tree) and whether
a lock entry pinned the release. The namespace `gb` is reserved for the channel published by the
Granite.build project; no other channel may claim it.

### Turning space steps off

`catalogue_space_steps: refuse` turns the legacy path off: a build whose unqualified
`space://steps/<step>` names a step that is not a builtin is refused when the build is validated,
with a message that asks for a qualified channel reference. The reference is checked as the
resolver renders it, so a template cannot hide the `steps/` prefix or supply the scheme, and a
step.yaml `validator_uri` or monitor `ref` into `space://steps/...` is refused the same way.
Builtin steps (for example `command` and `gbstep`) are always allowed. Set it on production
servers, so every step of a build comes from a channel or the builtins.

The migration path: release the space's `steps/` from a git repository a channel distributes,
switch the build's references to the qualified `space://steps/<channel>:<step>@<major>` form, then
set `catalogue_space_steps: refuse`. A space step keeps working until its references are switched.

## Server mode (`GBSERVER_MODE`)

Every gbserver runs in one of two modes:

- **`standalone`** — one user's own server, on their machine. Builds may use the
  server host itself, everything is stored locally, and nothing external is required.
- **`shared`** — a server that several users share. Builds can't reach the server
  host, users authenticate, and the deployment supplies its own database, secret
  manager, images and the other [deployment settings](#deployment-settings).

The mode is resolved, first match wins:

1. `gbserver standalone` always runs standalone (it sets `GBSERVER_MODE=standalone`);
2. `GBSERVER_MODE` (`standalone` or `shared`; any other value is an error);
3. `mode` in the deployment config file (or the settings forwarded to build-runner pods);
4. the deprecated `GB_ENVIRONMENT` (`STANDALONE` means standalone, anything else shared);
5. otherwise `standalone`.

The server components (`rest-server`, `build-watch`, `build-runner`, `lineage-watch`,
`lineage-indexer`) don't take that default: run alone, they refuse to start until one of 2–4 names
the mode. Local tools such as `gbserver build run` still default to standalone.

What the mode changes:

| | `standalone` | `shared` |
|---|---|---|
| Builds using the server host: the Bash environment, `file:` URIs, host-path file mounts | allowed | rejected |
| Metadata storage (`GBSERVER_METADATA_STORAGE`) | SQLite | PostgreSQL |
| Build runner (`GBSERVER_DEFAULT_BUILDRUNNER_TYPE`) | in-process thread | Kubernetes job |
| Auth (`GBSERVER_AUTH_MODE`) | API key; localhost allowed without one while `GBSERVER_API_KEY` is unset | `github` (or `oidc`, `multi`) |
| Per-user secrets (`GBSERVER_USER_SECRET_MANAGER`) | local files | a remote secret manager |
| Lineage provider (`GBSERVER_LINEAGE_PROVIDER`) | `none` | `wandb` |
| Build events (`GBSERVER_EVENT_PUBLISHING_ENABLED`) | on, via embedded NATS when `nats-server` is installed | off; RabbitMQ (`RABBITMQ_HOST`) when enabled |
| Required settings | none | `GBSERVER_DEPLOYMENT_NAME`, `GBSERVER_SQL_SCHEMA` (the server refuses to start without them) |

Except for host access and the required settings, these are only defaults: setting the
variable in the parentheses overrides them in either mode.

Clients don't read `GBSERVER_MODE`. The server advertises the mode, and what follows from
it (whether requests need a token, where spaces come from, the GitHub host), in
[`/api/v1/deployment-config`](#what-clients-see); the `gb` CLI caches that per context.

## What clients see

`GET /api/v1/deployment-config` (no authentication) returns the deployment's public configuration: mode,
login providers, web UI URL, default space, space branches, HF organizations, and capabilities. The `gb`
CLI caches it per [context](../cli/gb-cli-reference.md#contexts).

## `GB_ENVIRONMENT` (deprecated)

`GB_ENVIRONMENT` used to select a built-in per-environment config. Those built-ins are gone. On the
server it now only supplies the deployment name and mode when `GBSERVER_DEPLOYMENT_NAME` /
`GBSERVER_MODE` are unset (`STANDALONE` means standalone, anything else shared), and logs a warning.
`PROD` also turns on `GBSERVER_REQUIRE_PROD_SAFE_ARTIFACTS`, and `STAGING`/`DEV` set
`GBSERVER_HF_RESOURCE_GROUP_SUFFIX` to `staging`/`dev`, unless those are set.
The CLI rejects `GB_ENVIRONMENT=PROD|STAGING|DEV` in favor of contexts, and ignores `STANDALONE` with a
warning.

## Standalone mode

Standalone is the default: no Kubernetes or hosted services required. `gbserver standalone` also forces
it (`GBSERVER_MODE=standalone`). On startup `check_and_init_for_standalone()`
([`src/gbserver/commands/utils.py`](../../src/gbserver/commands/utils.py)) applies these defaults **only
where you haven't set them** (`STANDALONE_ENV_DEFAULTS` in
[`constants.py`](../../src/gbserver/types/constants.py)):

| Variable | Standalone default | Effect |
|----------|--------------------|--------|
| `GBSERVER_METADATA_STORAGE` | `sqlite` | Local SQLite instead of PostgreSQL. |
| `GBSERVER_DEFAULT_BUILDRUNNER_TYPE` | `thread` | Run builds in-process instead of as k8s jobs. |
| `GBSERVER_AUTH_MODE` | `apikey` | Simple shared-key auth (localhost allowed unauthenticated). |
| `GBSERVER_EVENT_PUBLISHING_ENABLED` | `true` | Publish build events (embedded NATS). |
| `GBSERVER_PROCEED_WITHOUT_SECRETS` | `true` | Don't require a remote secret manager. |

The defaults are applied with `os.environ.setdefault(...)`, so any variable you export before starting
the server wins (e.g. export `GBSERVER_METADATA_STORAGE=sql` to use PostgreSQL even in standalone). Two
settings are resolved dynamically rather than written to the environment: the per-user secret backend
defaults to `local`, and the lineage provider defaults to `none`.

Beyond applying those defaults, `check_and_init_for_standalone()` performs the rest of the one-time
standalone setup: it reloads the `constants` module so import-time values pick up the defaults, installs
the **SQLite** storage factory (migrating any legacy database first), installs the standalone **space
access manager** (which bypasses remote authorization), and — for the standalone *server* — registers
the `--space-dir` space under `public` (and the legacy aliases `standalone` / `local`). Outside standalone
the function is a no-op.

## See also

- [Configuration overview](README.md) · [Environment variables](environment-variables.md) · [Config files](config-files.md)
- [Channels](../channels/README.md) — step releases, channel indexes, acceptance and subscriptions
- [`gbserver` CLI reference](../cli/gbserver-cli-reference.md) — the `standalone` command
- [`gb` CLI contexts](../cli/gb-cli-reference.md#contexts) — choosing which deployment the CLI talks to
