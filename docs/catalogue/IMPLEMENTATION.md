# Catalogue implementation

## What this adds

This branch adds step catalogues to Granite.build: named collections of steps that a maintainer releases as a unit and a space consumes at a pinned version and commit. A catalogue release is described by a signed release record (`gb-release-record/v2`), which lists every step with its major version and content hash. The server verifies the record's signature, the signer's scope, and the pinned commit before it serves any step from the catalogue, and records what it verified in step lineage. Spaces pin catalogues in `space.yaml`, builds can pin them per run through a `recipe.yaml`, and the CLI can publish releases as git record repositories, Python wheels, or OCI artifacts. A restricted network can serve the same releases through `catalogue_mirrors`. The feature is off by default and enabled with `catalogues_enabled`.

## Features

### Step contracts and validation

Every step in a catalogue carries a written contract, `definition.yaml`, with its inputs, outputs, config schema (types, defaults, bounds) and required resources. `gb catalogue check` validates a whole catalogue tree before a release, and `gb catalogue diff OLD NEW` compares the contracts of two release records so CI can catch a breaking change between releases. At build time the server validates each step's config against the contract: `gb build validate` and `gb build start` both report every error, naming the step and the field, and no job runs while a config value is invalid. Validated values are exported to the launched step as `GB_CONFIG_<NAME>` environment variables. A step implemented as a `step-template.yaml` is served the same way.

Before the check, under `catalogue_config_coercion: literal`, a string is converted when the field's declared type is integer, number or boolean and the string is exactly a literal of that type: `"20"` becomes 20, `"0.7"` becomes 0.7, `"true"` and `"false"` become booleans. Any other string still fails, and the converted values are what the step is launched with and what lineage records. This eases the migration from builds whose typed placeholders were quoted, since a quoted placeholder renders to a string; the validation error for a string in a typed field carries a hint to remove the quotes around the placeholder in build.yaml. The setting is a migration aid: the plan is to change the default to `off` and later remove the setting, so an unquoted typed placeholder is the recommended form. Under `off` no conversion happens.

### Signed releases

`gb catalogue release ROOT --commit C --source GIT_URI --key K --out DIR` builds a release record from a catalogue tree: it reads `catalogue.yaml`, discovers each step's `definition.yaml`, computes a content hash of each step tree (shared code included), and signs the canonical JSON of the whole record with a keyed signature. The signature format is the one `cosign sign-blob --key` produces and `cosign verify-blob --key` accepts: ECDSA P-256 with SHA-256, DER encoded, then base64. The record names its `source`, the git repo the release was cut from, stored in canonical form; the signature covers it, so the source cannot change after signing. `gb catalogue keygen` creates a key pair, and `gb catalogue verify` checks a record and signature against a released tree. A catalogue's release record is never read from the catalogue's own repo: it comes from the sources the server lists for that catalogue in `catalogue_record_sources`.

### Trusted signers and approvers scoped by catalogue and source

`catalogue_trusted_signers` lists the signers whose release signatures the server accepts: `{name, public_key_file, catalogues, sources}`. A signer's `catalogues` list limits the catalogue URIs it may sign; its `sources` list limits the git repos it may sign releases of, matched against the record's signed `source` after canonicalising both, so `git+ssh://git@github.com/acme/eval-steps.git` matches `https://github.com/acme/eval-steps`. A record no listed signer may sign fails with `no trusted signer for source <source>`. `catalogue_approvers` has the same shape and scopes approvals the same way (`no trusted approver for source <source>`). The scoping applies to every release channel: git record sources, wheels and OCI artifacts.

### Approvals

With `catalogue_require_approval: true`, a release that verifies is served only if a second party approved it. An approval (`gb-approval/v1`) is canonical JSON naming the record's catalogue, version and commit, the sha256 of the signed record bytes, and `approved_by`; `gb catalogue approve --record R --signature S --key K --approver NAME --out DIR` writes one. Approvals are read from the `approval_sources` of the catalogue's `catalogue_record_sources` entry, or from OCI approval referrers. The first approval that verifies is used: it must be signed by a configured approver, match the release record, and be signed with a key other than the one that verified the release. Lineage records `approval` (`approved`, `missing`, `failed` or `not-required`), `approver` and `approval_source`.

### Space pins and catalogue entries

A space lists its catalogues under `catalogues:` in `space.yaml`, each entry with a local key (`name:`), a `uri`, a `version` and a `commit` (`digest` for wheels and OCI artifacts). `gb catalogue add space.yaml NAME --uri URI` writes a release pin and `gb catalogue update` moves it to a newer release; both verify the release before writing and refuse edits that would change anything but the `catalogues:` block. An entry may also carry `catalogue:` (the namespace it serves, when it differs from the local key) and `credential:` (a space secret holding a git token; such a pin is private, fetched with only that secret, and stored in a scope invisible to other spaces). Pins are resolved only when `catalogues_enabled` is on; `catalogue_allowed_hosts` limits which hosts catalogues, record sources, approval sources, redirects, wheel links and token realms may come from.

### Development pins and --with-step overrides

A server with `development_server: true` also accepts pins that serve steps nobody released: a `file://` catalogue read from a working tree at every step lookup, and a branch pin (`gb catalogue add space.yaml NAME --uri URI --branch BRANCH`, an entry with `branch:` and no version or commit) that reads the branch head once per build. `gb build start --with-step <step>=<catalogue-uri>` (repeatable) serves one step from another catalogue for a single build; the URI is a `file:///abs/path` working tree or a `git+...` URI ending in `@<branch>` or `@<40-hex commit>`. The first run of a build records the commit each branch pin resolved to in server-side storage on the stored build, so a restart serves the same trees; the `gb-resolved-commits.yaml` in the build archive is a display copy only, never read back. Lineage records `signer: unreleased`, an empty `version`, the branch and `override: true`. A server with `development_server: false` refuses all of these: a space with a branch pin fails to load, and a build carrying an override is refused at validation.

### Recipes

A build directory may carry a `recipe.yaml` next to `build.yaml` that pins some `space://steps/...` references to catalogue releases for that build only. A step resolves from, in order: a `--with-step` override of it, the release the recipe pins it to, then the space's `catalogues:`. Every `uri` the recipe pins must be listed in the space's `catalogues:`, so allowlists, record sources, signers, policy, approvals, credentials and store scopes apply as for the space's own pin. A recipe cannot name a `credential` or a `branch`. Lineage records `pinned_by: space` or `pinned_by: recipe`, and a recipe pin adds `recipe: {name, source, uri, commit, path, sha256}` plus `space_version`/`space_commit` (or `space_branch`) when the space pins another release of the same URI. The `sha256` is the digest of the `recipe.yaml` bytes the server read, for a local and a pinned recipe alike, so two local recipes of the same name are told apart by their content. A server can turn local recipes off with `catalogue_local_recipes: refuse`: a build that carries an unpinned `recipe.yaml` is refused when the build is validated, with a message that asks for a recipe pinned from a repository. A build without a recipe is not affected. Recipes are not signed.

### Step namespaces

An unqualified `space://steps/<step>` resolves the space's own steps only (legacy resolution): the space's own `steps/`, its `base_uris` and the builtins, unverified; its lineage records `resolution: space` with `verified: false`, a step referenced outside the space (a `file://` path or a direct git URI) records `resolution: file`, also with `verified: false`, and a builtin records `resolution: builtin`. Pinning a catalogue never changes what an unqualified reference means. A step from a pinned catalogue is named in the qualified form `space://steps/<catalogue>:<step>@<major>`, where the namespace is the `catalogue` name in the release record and `@<major>` is optional (the highest major is used without it); a qualified reference always means a pinned catalogue, records `resolution: catalogue` in lineage, and never falls back to the space's own steps. The namespace `gb` is reserved for a catalogue published by the Granite.build project, so `space://steps/gb:<step>` is refused with a hint at the unqualified form. With `catalogue_space_steps: refuse` the server refuses, at build validation, an unqualified reference to a step that is not a builtin; the migration path is to move a space's `steps/` into a catalogue (a `file://` or branch pin while developing, a release once stable), switch the references to the qualified form, then turn space steps off. When several of a space's entries name one namespace, the reference is refused until a mapping chooses one: `gb build start --catalogue NS=TARGET` maps it for that run, `gb catalogue map space.yaml NS TARGET` saves a default in the space's `catalogue_mappings:`, and `gb catalogue unmap space.yaml NS` removes it. `--disambiguate-by-commit` lets a recipe-pinned step pick the candidate whose commit equals the recipe's pinned commit. With `catalogue_mappings_locked: true` a run mapping that differs from the space default is refused. The CLI writes the build's mappings to `gb-catalogue-mappings.yaml` in the build archive and the server writes `gb-resolved-mappings.yaml` after the steps resolve.

### Release channels and mirrors

Beside git, a catalogue can be pinned and released as a wheel or an OCI artifact: `pypi+https://<host>/<simple path>/<package>==<version>` (the wheel's `sha256:` digest required) or `oci://<host>/<repository>@sha256:<hex>` (pinned by manifest digest). `gb catalogue package` builds a wheel or OCI layout from a release, `gb catalogue publish-pypi` and `gb catalogue push-oci` upload them, `gb catalogue push-release-referrer` attaches a record to an artifact, `gb catalogue mirror` copies an OCI artifact between registries, and `gb catalogue fetch` downloads a pinned release for inspection. Lineage records the `channel` (`git`, `pypi` or `oci`) and `digest`. For restricted networks, `catalogue_mirrors` maps a `source` repo to a list of `locations`: a pin whose uri names that source is fetched only from the mirror's locations, in order, never from its own uri, while signers, record sources, approvals and the store key stay those of the pin. A location of the pin's own scheme is fetched by the pinned commit or digest; one of another scheme (PyPI, OCI) is fetched by the pinned version and must carry the signed release record naming the commit. A private pin is never mirrored. A `git+http` location is allowed only on a loopback host.

### Lineage fields

Each catalogue step's lineage records where the step came from and what was verified about it: `catalogue`, `version`, `commit`, `major`, `content_hash`, `signer`, `verification`, `access` (public or private), `record_source`, `channel`, `digest`, `namespace`, `local_name`, `resolution` (`catalogue`, `space`, `file` or `builtin`; a space or file step adds `verified: false`), and `mapping` with `target` and `origin` when a mapping chose the catalogue, plus the pin, override, approval and recipe fields described above. `gb build lineage` prints it for a build.

## Security model

What is verified, and when:

- The release record's bytes are verified against a trusted signer's public key, at space load and again whenever the signers, record sources, approvers, approval sources or policy settings change. A stored, verified release makes no new fetch.
- The signer's `catalogues` and `sources` scopes are checked against the pin's identity URI and the record's signed `source`.
- The pinned `commit` is compared with the record's; a tree fetched by digest (wheel or artifact) is checked against the declared digest before it is stored.
- With `catalogue_require_approval: true`, a verified approval of the exact record bytes, by a different key, is required before the release is served.
- The record's name and source are checked against the space entry on every open of the catalogue.

What is refused:

- A catalogue, record source, approval source, redirect, wheel link or token realm on a host not in `catalogue_allowed_hosts`.
- A release no configured signer may sign (`no trusted signer for source`), or, with approvals on, no configured approver may approve (`no trusted approver for source`).
- A pin whose commit is not the one the release record names.
- A record without a `source` under `catalogue_policy: fail` (served with the error in lineage's `verification_errors` under `warn`).
- An unapproved release under `fail`; a bundle that does not verify under `fail` is not stored.
- A private catalogue whose `credential` secret the space does not have; the server never falls back to its service token or anonymous access for it.
- A git record source with the catalogue's own URI.
- URLs with a backslash, whitespace, a control character or user information; git redirects; downloads that exceed the manifest's declared size; a wheel whose sha256 does not match the pin.
- Plain-HTTP fetches (`pypi+http`, plain-`http` OCI registries, `git+http` pins and mirror locations) on any host that is not loopback.
- Publishing commands aimed at public services (pypi.org, files.pythonhosted.org, docker.io, ghcr.io, quay.io, gcr.io, public.ecr.aws, mcr.microsoft.com and their subdomains).
- On a production server (`development_server: false`): `file://` catalogues, branch pins and `--with-step` overrides, at space load or build validation.
- Under `catalogue_space_steps: refuse`: an unqualified `space://steps/<step>` that is not a builtin, at build validation — checked on the rendered reference (a template cannot hide the `steps/` prefix or supply the scheme), and equally for a step.yaml `validator_uri` or monitor `ref`.
- A recipe that pins a URI the space does not list, or a git pin without a commit.
- Under `catalogue_local_recipes: refuse`: a build that carries a local (unpinned) `recipe.yaml`, at build validation.
- A qualified reference to a namespace several entries name, until a mapping chooses one; the `gb` namespace is reserved for the Granite.build project and cannot be mapped.
- Shared-file links that point outside the catalogue tree.

Under `catalogue_policy: off` no signature is checked, but the tree is still checked against the record the bundle carries. `warn` logs and records a verification failure in lineage and continues.

## Running the demo

The demo lives under `demo/catalogue` and runs entirely on `127.0.0.1`: a public and an internal git host, a public and an internal Python index, and a public and an internal OCI registry, all under `podman compose` or `docker compose`.

```bash
cd demo/catalogue
bash bin/demo-up          # start the local services
bash bin/seed-repos       # create the demo organisations and repositories
bash bin/demo-server start  # start the demo gbserver on 127.0.0.1:8091
DEMO_SERVER_PROFILE=production bash bin/demo-server start  # a second server on :8092
bash scenarios/run-all.sh   # run every scenario in order and print a summary
```

The scenario scripts start the servers they need themselves, check every outcome they claim, and are safe to run more than once.

- **01 Contracts** (`01-contracts.sh`). A build sets `limit: -1` and misspells `threshold`; `gb build validate` and `gb build start` both report the two errors and no job runs.
- **02 Development pins** (`02-dev-pins.sh`). A branch pin serves a step from the branch head; a second local name for the same catalogue forces a mapping (`--catalogue`, then `gb catalogue map`); a `--with-step` override serves a step from a local working tree; a production server refuses the override and the branch pin.
- **03 Release** (`03-release.sh`). A maintainer merges a version bump and `bin/release-job` signs a release record with the CI key; the script shows the record and verifies it against the released tree with `gb catalogue verify`. Run this first.
- **04 Pin and run** (`04-pin-and-run.sh`). The space pins the latest release by version and commit; a build runs a catalogue step and the script shows the config values in `results.json` and the step's catalogue lineage.
- **05 What is refused** (`05-refused.sh`). Four pins the server refuses at validation, each with its reason: a wrong commit, a release signed by a key the server does not trust for that catalogue and source, a host not on the allowlist, and a missing credential secret.
- **06 Restricted network** (`06-restricted.sh`). A production server with approvals and `catalogue_mirrors`: a pin is refused while its release lacks an approval, `bin/promote` mirrors the release and records a signed approval, the build then fetches through the internal git mirror, and the PyPI and OCI cross-scheme fallbacks are shown.
- **11 Shared code** (`11-shared-code.sh`). Both toy steps list a shared module; changing one constant there changes the content hash of both, so both ship in the next release under one version.

`run-all.sh` runs them in the order 03, 01, 02, 04, 05, 06, 11, since the later scenarios use the release scenario 03 cuts.

## Known limitations and open questions

- Recipe pinning and step versioning are under discussion: step-level versions may replace the catalogue-level release pins, which would change what a recipe pins and what `@<major>` selects.
- One unreachable pinned catalogue can block qualified lookups of another: opening the space's catalogue entries happens together, so a catalogue the server cannot fetch or verify can stop a build whose steps come from a different, healthy catalogue.
- Sigstore keyless signing is not in the MVP; releases are signed and verified with keyed signatures only.
- `localhost` is trusted to resolve to a loopback address, so the plain-HTTP and allowlist rules that name it can be satisfied wherever that resolution points; in production, name `127.0.0.1` or `::1` explicitly.
