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
| `catalogues_enabled` | `GBSERVER_CATALOGUES_ENABLED` | `false` | Resolve the `catalogues:` list of a space.yaml; when false it is ignored with a warning. |
| `catalogue_store_dir` | `GBSERVER_CATALOGUE_STORE_DIR` | `$GBSERVER_DATA_DIR/catalogues` (`~/.gbserver/catalogues`) | Where fetched catalogue commits are kept. |
| `catalogue_allowed_hosts` | `GBSERVER_CATALOGUE_ALLOWED_HOSTS` | none | Hosts catalogues and their record sources may come from (JSON list or comma-separated); `git+file` counts as `localhost`. |
| `catalogue_trusted_signers` | (YAML only) | none | List of `{name, public_key_file, catalogues, sources}`: signers whose release signatures are trusted. `catalogues` lists the catalogue URIs the signer may sign; `sources` lists the git repos it may sign releases of, matched against the release record's signed `source`. Empty means any; a signer with neither is logged as a warning at startup. See below. |
| `catalogue_record_sources` | (YAML only) | none | List of `{uri, sources}`: where the release record of the catalogue at `uri` is read from. See below. |
| `catalogue_policy` | `GBSERVER_CATALOGUE_POLICY` | `fail` | `fail`; `warn` to log and record a verification failure in lineage and continue; `off` to fetch the pinned commit and verify nothing. |
| `catalogue_space_steps` | `GBSERVER_CATALOGUE_SPACE_STEPS` | `allow` | `allow`: an unqualified `space://steps/<step>` resolves the space's own steps (legacy, unverified); `refuse`: a build using one for a step that is not a builtin is refused. See [Step namespaces](#step-namespaces). |
| `catalogue_local_recipes` | `GBSERVER_CATALOGUE_LOCAL_RECIPES` | `allow` | `allow`: a build may carry a local recipe (a `recipe.yaml` submitted with the build archive, unpinned); `refuse`: a build that carries one is refused when it is validated, so every recipe comes pinned from a repository. A build without a recipe is not affected. |
| `catalogue_config_coercion` | `GBSERVER_CATALOGUE_CONFIG_COERCION` | `literal` | `literal`: before a catalogue step's config is checked against its definition schema, a string is converted when the field's declared type is integer, number or boolean and the string is exactly a literal of that type (`"20"` to 20, `"0.7"` to 0.7, `"true"` to true); `off`: no conversion happens and the string fails the check. A migration aid: the default will change to `off` and the setting will later be removed, so unquoted typed placeholders are the recommended form. |
| `catalogue_require_approval` | `GBSERVER_CATALOGUE_REQUIRE_APPROVAL` | `false` | Serve a released catalogue only with a verified approval of its release. Needs `catalogue_approvers` and a policy other than `off`; `file://` catalogues are refused. See below. |
| `catalogue_approvers` | (YAML only) | none | List of `{name, public_key_file, catalogues, sources}`: approvers whose approval signatures are trusted, the same shape as `catalogue_trusted_signers`. |
| `development_server` | `GBSERVER_DEVELOPMENT_SERVER` | `false` | Accept unsigned `file://` catalogues, branch pins and `--with-step` overrides. See [Development catalogue pins](#development-catalogue-pins). |
| `build_update` / `build_events` | `GBSERVER_BUILD_UPDATE` / `GBSERVER_BUILD_EVENTS` | `true` / `true` | Capabilities advertised to clients. |
| `public_space_lh_subnamespace` | (YAML only) | `public` | Lakehouse namespace of the public space (removed with Lakehouse). |

A git catalogue's release record and signature are not read from the catalogue's own repo. They
come from the sources listed for the catalogue's URI, tried in order; the first whose record verifies
is used, and lineage records which one. A source is an OCI artifact tagged with the pinned version, a
Python package of that version on a simple index, or a git repo that holds only records
(`<path>/<version>.json` and `.sig` at the tip of its default branch). A git source with the
catalogue's own URI is refused. Every source's host must be in `catalogue_allowed_hosts`.

Python index and OCI registry requests send credentials only to the index or registry itself. A
redirect or a wheel link to another host is followed without them. A registry that answers with an
OCI `Bearer` challenge is asked for a token at the challenge's realm, with the user name and password
when they are set; a bare token is never sent to a realm. When a request is given a list of allowed
hosts, redirect, wheel-link and realm hosts must be in it too. Set `catalogue_allowed_hosts`
whenever catalogue credentials are configured, so a realm or redirect cannot lead to an unexpected
host. URLs with a backslash, whitespace, a control character or user information are refused.
Downloads stop as soon as they exceed the size the manifest declares; referrer manifests and layers
are limited to 1 MiB. A wheel pinned by sha256 must match that digest. Index entries that advertise
a different `#sha256=` are skipped. Release records and approvals can be attached to an OCI artifact
as OCI 1.1 referrers. Registries without the referrers API are read through the `sha256-<hex>` tag.
The publishing commands refuse public services (pypi.org, files.pythonhosted.org, docker.io,
ghcr.io, quay.io, gcr.io, public.ecr.aws, mcr.microsoft.com and their subdomains).

A release record (`gb-release-record/v2`) names its `source`: the git repo the release was cut
from, given to `gb catalogue release ... --source GIT_URI` and stored in canonical form
(`https://host[:port]/owner/repo` for a remote repo, keeping the whole repository path and a
non-default port, `file:///abs/path` without `.git` for a local one; a leading `git+`, `.git`, user
information and `@ref` are dropped). The signature covers it, so the source cannot be changed after
signing. A signer with a `sources` list verifies only records whose source is one of them (each
compared after canonicalising, so `git+ssh://git@github.com/acme/eval-steps.git` matches
`https://github.com/acme/eval-steps`); a `sources` entry must be a valid source URI and a local one
must be absolute. With no eligible signer the catalogue fails with
`no trusted signer for source <source>`. This applies to
every channel: git record sources, wheels and OCI artifacts. An approver's `sources` list limits
the releases it may approve in the same way (`no trusted approver for source <source>`). A record
without a source (`gb-release-record/v1`, cut before `--source` existed) fails under `fail` and is
served with the error in lineage's `verification_errors` under `warn`; re-release it with
`--source`. Changing a signer's or approver's `sources` verifies again.

```yaml
catalogue_allowed_hosts: [github.com, registry.example.com]
catalogue_trusted_signers:
  - name: acme-ci
    public_key_file: /etc/gbserver/keys/acme-ci.pub
    catalogues: [git+https://github.com/acme/eval-steps]
    sources: [https://github.com/acme/eval-steps]
catalogue_record_sources:
  - uri: git+https://github.com/acme/eval-steps
    sources:
      - kind: oci
        registry: https://registry.example.com
        repository: acme/eval-steps
      - kind: git
        uri: git+https://github.com/acme/eval-steps-releases
```

With `catalogue_require_approval: true`, a release that verifies is served only if a second party
approved it. An approval (`gb-approval/v1`) is canonical JSON naming the release record's
`catalogue`, `version` and `commit`, the sha256 of the exact signed record bytes, and
`approved_by`; `gb catalogue approve --record R --signature S --key K --approver NAME --out DIR`
writes one to `DIR/<catalogue>/<version>.json` with its signature in `.sig`. Approvals are read from
the `approval_sources` of the catalogue's `catalogue_record_sources` entry, tried in order; a `git`
approval source reads `<path>/<catalogue>/<version>.json` and `.sig` at the tip of its default
branch, where `<catalogue>` is the name in the release record. The first approval that verifies is
used: it must be signed by one of `catalogue_approvers` (an approver with a `catalogues` list only
for those URIs), match the release record, and be signed with a key other than the one that
verified the release. Every approval source's host must be in `catalogue_allowed_hosts`. Under
`fail` an unapproved release fails the build; under `warn` the failure is logged, recorded in
lineage's `verification_errors` with the prefix `approval: `, and the build continues. Lineage
records `approval` (`approved`, `missing`, `failed` or `not-required`), `approver` (the name of the
approver whose key verified) and `approval_source`. A verified approval is kept with the
verification result; a missing or failing one is looked up again at the next resolution. Changing
the approvers, approval sources or `catalogue_require_approval` verifies again.

```yaml
catalogue_require_approval: true
catalogue_approvers:
  - name: org-security
    public_key_file: /etc/gbserver/keys/org-security.pub
catalogue_record_sources:
  - uri: git+https://github.com/acme/eval-steps
    sources:
      - kind: git
        uri: git+https://github.com/acme/eval-steps-releases
    approval_sources:
      - kind: git
        uri: git+https://git.example.com/security/approvals
        path: approvals
```

A catalogue is **public** unless its `space.yaml` entry names a `credential`: the server fetches it
with its own service token for the catalogue's host, or anonymously, and the fetched tree is stored
under the `shared` scope, where every space reuses it. A **private** catalogue entry names a space
secret (`credential: ACME_TOKEN` — an env-var-like name) that holds a git token for the catalogue's
host. That secret is the *only* credential used for the catalogue: the server never falls back to
its service token, a host-wide `GIT_TOKEN_<HOST>` secret, or anonymous access, and the fetched tree
is stored under that space's own scope, invisible to other spaces — another space pinning the same
URI and commit fetches its own copy with its own credential. A missing secret is an error naming
the catalogue and the secret's name. The `credential` field is ignored for `file://` catalogues and
does not apply to record sources.

```yaml
# space.yaml
catalogues:
  - name: eval-steps
    uri: git+https://github.com/acme/eval-steps
    version: 1.2.0
    commit: 0123456789abcdef0123456789abcdef01234567
  - name: partner-steps          # a private catalogue
    uri: git+https://partner.example.com/steps
    version: 2.0.0
    commit: fedcba9876543210fedcba9876543210fedcba98
    credential: PARTNER_GIT_TOKEN   # a space secret holding the token
```

A catalogue can also be pinned as a wheel on a Python index or as an OCI artifact:

- `pypi+https://<host>[:port]/<simple path>/<package>==<version>` (`pypi+http` only for `localhost`
  and `127.0.0.1`). `digest` (the wheel's `sha256:<hex>`) is required, `version` must equal the
  URI's, and the package must be `gb-catalogue-<catalogue>` for the release record's catalogue.
- `oci://<host>[:port]/<repository>@sha256:<hex>`, pinned by manifest digest; a tag or a missing
  digest is refused. The registry is reached over `https://`, or plain `http://` on `localhost` and
  `127.0.0.1`. A `digest` field, when given, must equal the URI's.

Plain-HTTP fetches — `pypi+http` pins, plain-`http` OCI registries, and `git+http` catalogue pins and
mirror locations — are allowed only on loopback hosts (`localhost`, `127.0.0.1`, `::1`): plain HTTP
carries no transport security, so it is trusted only where the network is the machine itself.
`localhost` is trusted to resolve to a loopback address; in production, name `127.0.0.1` or `::1`
explicitly so the allowlist cannot be satisfied by a host where `localhost` resolves elsewhere.

`commit` stays required for both. Signers' and approvers' `catalogues:` lists and the `uri` of a
`catalogue_record_sources` entry name the identity URI: the pin's URI without `==<version>` or
`@<digest>`. The index or registry host, and every record source, approval source, redirect,
wheel-link and token-realm host, must be in `catalogue_allowed_hosts`. The wheel or artifact is
fetched by digest and verified before it is stored; under `fail` a bundle that does not verify is
not stored, and a later resolution of a stored, verified bundle makes no HTTP request. The release
record is the first that verifies of: the record the bundle carries, the release referrers of an
OCI pin's digest (for a tree-only artifact, `gb catalogue package --oci-tree-only` plus `gb
catalogue push-release-referrer`), then the configured record sources. Approvals of an OCI pin are
looked up first among the approval referrers of its digest (`gb catalogue approve --oci-registry R
--oci-repository P --digest D`), then in the approval sources; an approval source can also be
`{kind: oci, registry, repository}`, read from the approval referrers of the manifest tagged with
the version. Under policy `off` no signature is checked, but the tree is still checked against the
record the bundle carries (or a record built from the tree). A public pin is fetched with the
server's `GBSERVER_CATALOGUE_CREDENTIAL_<HOST_SLUG>` env var (`user:password` for basic auth, any
other value as a bearer token; the slug is the host upper-cased with `.` as `_` and `-` as `__`),
else anonymously, and stored under `shared`. A private pin (`credential:`) uses only that space
secret, in the same two forms, and is stored under the space's scope. Lineage records `channel`
(`git`, `pypi` or `oci`) and `digest`.

```yaml
# space.yaml
catalogues:
  - name: eval-wheel
    uri: pypi+https://pypi.example.com/simple/gb-catalogue-acme-eval==1.2.0
    version: 1.2.0
    commit: 0123456789abcdef0123456789abcdef01234567
    digest: sha256:<64 hex of the wheel>
  - name: eval-oci
    uri: oci://registry.example.com/acme/eval-steps@sha256:<64 hex>
    version: 1.2.0
    commit: 0123456789abcdef0123456789abcdef01234567
```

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

## Recipe pins

A build may carry a `recipe.yaml` (see
[Recipe pins](../builds/build-yaml-specification.md#recipe-pins-recipeyaml)) that pins some
`space://steps/...` to catalogue releases for that build only. A step resolves from, in order: a
`--with-step` override of it, the release the recipe pins it to, the space's `catalogues:`.

- Every `uri` a recipe pins must be listed in the space's `catalogues:`. The server opens the
  space's entry for that URI with the recipe's `version` and `commit`, so
  `catalogue_allowed_hosts`, record sources, trusted signers, `catalogue_policy`, approvals
  (`catalogue_require_approval`), the space's `credential` and the store scope apply exactly as
  for the space's pin. A recipe cannot name a `credential` or a `branch`, and a `file://` pin is
  accepted only by a development server.
- A recipe with pins is refused when `catalogues_enabled` is off, when the space lists no
  catalogues, or when it pins a URI the space does not list. A git pin without `commit` is
  refused with `run gb recipe update`.
- When the recipe and the space pin different releases of one URI, the recipe's release serves
  the recipe's steps and the server logs a warning naming both releases.
- Build validation opens every release the recipe pins and warns of a pinned step the build does
  not use.
- Lineage records `pinned_by: space` or `pinned_by: recipe` for each catalogue step. A recipe pin
  adds `recipe: {name, source, uri, commit, path}` (`source: local` for a `recipe.yaml` sent in
  the build archive) and, when the space pins another release of the same URI, `space_version`
  and `space_commit`; when the space follows a branch of that URI, `space_branch` instead.
- Recipes are not signed.

## Step namespaces

A `space://steps/<step>` reference is unqualified and resolves the space's own steps only: the
space's `steps/` directory, its `base_uris`, and the builtins. This is legacy step resolution,
kept for migration. Nothing about it is verified, and a step served that way records
`resolution: space` with `verified: false` in its lineage; a step referenced outside the space
(a `file://` path or a direct git URI) records `resolution: file`, also with `verified: false`;
a builtin records `resolution: builtin`.
Pinning a catalogue in a space does not change what an unqualified reference means, so a catalogue
never shadows a step the space already provides.

A recipe pin or a `--with-step` override can serve an unqualified `space://steps/<name>` from a
pinned catalogue for that build; the step's lineage records the namespace of the catalogue it
actually came from.

A step from a pinned catalogue is named in the qualified form, with the catalogue's namespace and
the step's major version:

```
space://steps/<namespace>:<step>@<major>
```

```yaml
steps:
  - step_uri: space://steps/acme-eval:eval/toy-accuracy@1
```

The namespace is the `catalogue` name in the catalogue's release record. For a development pin,
which has no release record, it is the `name` in the catalogue tree's `catalogue.yaml`. The
`@<major>` part is optional; without it the highest major is used. A qualified reference always
means a pinned catalogue and never falls back to the space's own steps: a step the named catalogue
does not have fails the build. Its lineage records `resolution: catalogue`. The namespace `gb` is
reserved for a catalogue published by the Granite.build project; no space entry, alias, mapping or
release record may use it, so `space://steps/gb:<step>@<major>` is refused like any namespace no
pinned catalogue has, with a hint that the unqualified `space://steps/<step>` resolves the space's
own steps.

### Turning space steps off

`catalogue_space_steps: refuse` turns the legacy path off: a build whose unqualified
`space://steps/<step>` names a step that is not a builtin is refused when the build is validated,
with a message that asks for a qualified catalogue reference. The reference is checked as the
resolver renders it, so a template cannot hide the `steps/` prefix or supply the scheme, and a
step.yaml `validator_uri` or monitor `ref` into `space://steps/...` is refused the same way.
Builtin steps (for example `command` and `gbstep`) are always allowed. Set it on production
servers, so every step of a build comes from a pinned catalogue or the builtins.

The migration path: move a space's `steps/` into a catalogue, pinned by `file://` or a branch
while developing it and released once it is stable; switch the build's references to the
qualified `space://steps/<catalogue>:<step>@<major>` form; then set `catalogue_space_steps:
refuse`. A space step keeps working until its references are switched.

### Aliases and mappings

A space may list several catalogues that name the same namespace. Each entry still has its own
local key (`name:` in `space.yaml`), so the entries are distinct, but a qualified reference to the
namespace has more than one candidate. It is refused until a mapping chooses one; the error names
the namespace and the candidate keys.

A mapping is `<namespace>=<target>`, where the target is a local entry key or the source URI of one
of the space's catalogues. A mapping only chooses among the catalogues the space already pins; it
never adds one, so production servers accept it as well as development servers.

- `gb build start --catalogue NS=TARGET` and `gb build validate --catalogue NS=TARGET` (both
  repeatable) map the namespace for that build only. A run mapping takes precedence over a saved
  default.
- `gb catalogue map space.yaml NS TARGET` saves a default in the space's `catalogue_mappings:`;
  `gb catalogue unmap space.yaml NS` removes it. The default applies to every build in the space
  that does not map the namespace itself.
- `--disambiguate-by-commit` is off by default. When it is given, a recipe-pinned step may pick the
  candidate whose commit equals the recipe's pinned commit, instead of requiring a mapping. With no
  recipe commit to match, the reference is refused as it is without the flag.
- The namespace `gb` is reserved for the Granite.build project and cannot be mapped.

```yaml
# space.yaml: two entries name acme-eval; the saved mapping picks the second
catalogues:
  - name: acme-eval
    uri: git+https://github.com/acme/eval-steps
    version: 1.2.0
    commit: 0123456789abcdef0123456789abcdef01234567
  - name: acme-eval-canary
    catalogue: acme-eval
    uri: git+https://github.com/acme/eval-steps-canary
    version: 2.0.0
    commit: fedcba9876543210fedcba9876543210fedcba98
catalogue_mappings:
  acme-eval: acme-eval-canary
```

### Archive files

The CLI writes a build's mappings to `gb-catalogue-mappings.yaml` in the build archive, next to
`build.yaml`, whether they came from `--catalogue` flags or only from `--disambiguate-by-commit`.
The server applies them when the build is created, so a restart resolves the same namespaces the
same way.

After the build's steps resolve, the server records each namespace a mapping or
`--disambiguate-by-commit` resolved, as `{target, origin}`, in server-side storage on the stored
build itself (`resolved_mappings`), written once on the first run that resolves and never
overwritten; a restart serves that record, so it resolves the same namespaces the same way even
when the space's defaults changed in between, and a served mapping's origin is `recorded`. For
display, the server also writes `gb-resolved-mappings.yaml` to the stored build archive; nothing
reads it back — a copy found in an extracted archive, including one a client put there, is always
deleted. A namespace resolved without a mapping is not recorded. The step lineage records the same
information: `namespace` (the catalogue's name), `local_name` (the entry key) and, when a mapping
chose the catalogue, `mapping` with `target` and `origin`.

## Development catalogue pins

A server with `development_server: true` also accepts pins that serve steps nobody released. Use
them to try a catalogue change before it is released.

- A `file://` catalogue: a working tree on the server's machine, read again at every step lookup.
- A **branch pin**: a `catalogues:` entry with `branch:` and no `version` or `commit`
  (`gb catalogue add space.yaml acme --uri git+https://... --branch my-change`). The server reads
  the branch head once per build, so every step of a build comes from the same commit, and fetches
  that commit into the store like a release commit. The host allowlist and `credential` apply as
  for a release pin. `gb catalogue update` refuses a branch pin; `gb catalogue add --version`
  replaces it with a release pin.

  The first run of a build records the commit each branch pin and `@<branch>` override resolved
  to in server-side storage, on the stored build itself, written once and never overwritten. A
  restart or automatic retry of that build serves the recorded commits, so every run of one build
  sees the same trees; a new build follows the branch to its current head. For display, the
  server also writes a `gb-resolved-commits.yaml` to the stored build archive; nothing reads it
  back — a copy found in an extracted archive, including one a client put there, is always
  deleted. A record is used only for an entry with the same URI and branch. Build validation
  (`gb build start` before submitting, `POST /builds/validate`) resolves the branch head on its
  own, so the build that runs can see a later commit than the validation did if the branch moved
  in between.
- A **per-build override**: `gb build start --with-step <step-name>=<catalogue-uri>` (repeatable)
  makes `space://steps/<step-name>` resolve from that catalogue for this build only, before the
  space's `catalogues:` list, and leaves every other step alone. The catalogue URI is a
  `file:///abs/path` working tree, or a `git+...` URI ending in `@<branch>` or `@<40-hex commit>`.
  The overrides travel in the build archive, so a restart of the build uses them again. A step the
  override catalogue does not have fails the build.

  Whoever submits the build chooses the override URI, so the server fetches a `git+https` or
  `git+ssh` override anonymously over https: it uses neither its service token, nor a space
  secret, nor an ssh key or git credential helper. A private repo cannot be used as an override.
  The fetched tree is stored under the space's own store scope, not the shared one.

  A `file://` override and a `git+file://` override read a path on the server host, with the
  server's file permissions. Any build submitter can name any path the server process can read.
  That is acceptable only on a development server, which runs on the developer's own machine for
  the developer's own builds; it is one more reason a production server refuses overrides.

No record source is read and no signature is checked for these pins. Lineage records
`signer: unreleased`, an empty `version`, the commit that was served (none for `file://`), the
`branch` of a branch pin, and `override: true` for a `--with-step` override.

A server with `development_server: false` refuses all of them: a space with a branch pin fails to
load, and a build carrying `--with-step` overrides is refused when it is submitted, validated or
created. The error names the catalogue and the reason. A production build must run steps whose
content a trusted signer released, so that its lineage names a verified release; a branch head or
a working tree is neither released nor signed, and can change between two runs of the same build.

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
- [`gbserver` CLI reference](../cli/gbserver-cli-reference.md) — the `standalone` command
- [`gb` CLI contexts](../cli/gb-cli-reference.md#contexts) — choosing which deployment the CLI talks to
