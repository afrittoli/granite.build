# Step releases and channels

A channel is the unit of step distribution in Granite.build. It is a signed
index, maintained by channel maintainers outside any deployed system, that
lists the git repositories a channel distributes steps from and the step
versions it offers. The channel name is the namespace of every step in its
repositories, and a repository belongs to one channel. A step is released on
its own, at its own version, from a git repository that may hold many steps.

This document describes what exists in the code today. The format modules are
[`steprelease.py`](../../src/gbcommon/catalogue/steprelease.py) (step releases),
[`channel.py`](../../src/gbcommon/catalogue/channel.py) (channel indexes),
[`distribution.py`](../../src/gbcommon/catalogue/distribution.py) (OCI and
PyPI distribution),
[`lockfile.py`](../../src/gbcommon/catalogue/lockfile.py) (lock files),
[`channels_config.py`](../../src/gbserver/catalogue/channels_config.py)
(acceptance, subscriptions and mirrors) and
[`channel_cache.py`](../../src/gbserver/catalogue/channel_cache.py) (the
server's cache and admission state). Working demo indexes sit in
[`demo/catalogue/channels/`](../../demo/catalogue/channels/).

## Scope

The MVP targets **sharing steps between teams inside one organisation**: a
deployment accepts the channels its organisation maintains, pins their signing
keys, and gates what its spaces take from them. The design is deliberately
prepared for a public marketplace — signed indexes, pinned signer keys per
repository, per-version release records with content hashes, and an admission
gate with withdrawal — but the MVP runs no hosted registry of its own, and
publishing to public registries is refused. A deployment that wants to share
beyond its organisation is expected to host its own gbserver and accept
channels explicitly, until a marketplace exists.

## Roles

Four roles share the work.

- **Step authors** name their steps, write the step's `definition.yaml`, and
  cut releases with `gb step init`, `gb step check` and `gb step release`.
- **Channel maintainers** maintain a channel's `channel.yaml`, sign it, and
  publish it in a git repository that carries the channel's public keys. A
  channel maintainer is independent of any deployed system.
- **System admins** configure which channels a deployment accepts, pin the
  signing keys, set the admission gate, and run `gb channel refresh`,
  `gb channel approve`, `gb channel withdraw` and `gb channel status`.
- **Space admins** subscribe a space to accepted channels in its `space.yaml`,
  may narrow what the space takes from each channel, and run
  `gb space channels update`.

## Releasing a step

A step's contract is its `definition.yaml` (a step directory may instead hold
exactly one `definitions/*.yaml`). The contract carries the step's name, its
`major` number and its full `version`. The version is
`MAJOR.MINOR.PATCH` with no pre-release or build parts and no leading zeros in
a part. The version's MAJOR must equal the `major` field. A step release
requires a version in the definition; the catalogue code reads the version
when present.

A release is one commit plus the step's content hash, signed as canonical
JSON. The release is identified in the repository by an annotated git tag,
`<step>/v<version>`, for example `eval/unitxt/v2.3.0`. Many steps may be
released from one repository, each with its own tags.

The version a release may carry is checked against the previous release of
the same step. The release tooling diffs the two contracts and classifies the
change:

- a breaking contract change requires a **major** bump;
- a compatible addition requires a **minor** bump;
- anything else, including no change or a behaviour change with an unchanged
  contract, is a **patch** bump;
- a change of the step's `major` number is itself a major bump.

The new version must be higher than the previous release, and its bump must
not be lower than the contract requires. A higher bump than required is
allowed.

### `gb step init`

```shell
gb step init <category>/<name> [--dir DIR] [--with-workflow]
```

Scaffolds a new step at `DIR/<category>/<name>` (`DIR` defaults to the
current directory), ready to be filled in and released. It writes:

- `<category>/<name>/definition.yaml` — the step's contract at major 1,
  version 1.0.0 (a definition's major must be 1 or greater, so a first
  release cannot start at `0.x`), with one example config parameter to be
  replaced or removed;
- `<category>/<name>/bash/step.yaml` and
  `<category>/<name>/bash/bash_scripts/<name>/run.sh` — a bash
  implementation modelled on the
  [demo catalogue steps](../../demo/catalogue/repos), launched through the
  Bash environment with the shared `space://monitors/bash` monitor.

With `--with-workflow` it also writes `.github/workflows/step-release.yml`
under `DIR`, a GitHub Actions workflow that runs `gb step check` and
`gb step release` when a `v*` marker tag is pushed (`v1`, `v2`, ...) or on
manual dispatch, pushes the release tag the release creates and uploads
the signed record as an artifact. The trigger is deliberately the plain
`v*` form, never the release tags themselves: `gb step release` creates
`<step>/v<version>` tags, and a run on one of those would fail
`gb step check` with "tag already exists" (the check requires the release
tag not to exist yet). The workflow holds no secret itself: it reads the
PEM private key that signs the record from the repository's
`GB_STEP_RELEASE_KEY` secret.

The command refuses to overwrite anything that already exists, and runs
without a gbserver.

### `gb step check`

```shell
gb step check REPO_ROOT STEP_DIR
```

Checks that the step at `STEP_DIR` is ready to release. It loads the step's
definition, requires its version, finds the previous release of the same
major in the local git repository, checks the version bump the contract
change requires, and checks that the release tag does not exist yet. A new
major with no release yet is compared against the highest lower major, and a
release of a higher major is ignored, so an older major can keep receiving
patch releases. This command runs without a gbserver.

The checks run on the committed tree at HEAD. They require at least one
implementation of the released step and major; every implementation either
names this step at this major, names another major of this step and is
ignored, or is refused for naming another step. No two implementations may
admit the same environment class and subtype, and every config key an
implementation sets by default must exist in the definition. A release that
drops an environment the previous release admitted requires a major bump.

### `gb step release`

```shell
gb step release REPO_ROOT STEP_DIR --key KEY --out OUT [--source SOURCE] [--image REF]
```

Runs the same checks as `gb step check`, then builds and signs the step
release record at the HEAD commit. It writes the record to
`<out>/<step>/<version>.json` with its signature next to it as `.sig`, and
creates the local annotated tag `<step>/v<version>`. Nothing is pushed.

Options:

- `--key` (required): the PEM private key, ECDSA P-256 in PKCS#8 form, used to
  sign the record.
- `--out` (required): the directory to write the record and signature into.
- `--source`: the git URI of the repository the release is cut from. It
  defaults to the `origin` remote and is stored in canonical form in the
  signed record.
- `--image`: the step's image by digest, `<reference>@sha256:<64 hex
  characters>`. It is stored in the signed record and its content hash, and
  it fills a template's `${IMAGE_REF}` placeholder. Give it at most once.

The record hashes the committed tree at HEAD, never the working tree, so an
ignored file is neither signed nor shipped. The command refuses a modification
or an untracked file in the step directory or any of the step's declared shared
files, so a file the author forgot to add stops the release. Names the content
hash skips, such as `__pycache__`, do not stop a release while they are
uncommitted, and are refused once committed.

A release is refused when a `step.yaml` in the step directory cannot be used.
A release is refused when a template includes a file outside the step
directory that the definition does not list in `shared_files`.

The signed record holds the step name, version, source URI, commit, step
directory, content hash (`sha256` over the step tree, shared files included),
the image references by digest the step runs, and a description of the step:

```json
{
  "schema": "gb-step-release/v1",
  "step": "eval/unitxt",
  "version": "1.2.0",
  "source": "https://git.example.com/acme/eval-steps",
  "commit": "<40 hex characters>",
  "dir": "eval/unitxt",
  "content_hash": "sha256:<64 hex characters>",
  "images": [],
  "description": {
    "contract": {
      "config": {"type": "object", "properties": {}},
      "inputs": {"model": {"type": "model", "required": false, "description": ""}},
      "outputs": {"results": {"type": "dataset", "required": false, "description": ""}}
    },
    "implementations": [
      {
        "dir": "skypilot",
        "environments": {"Skypilot": ["slurm", "kubernetes", "aws"]},
        "requires_environment_variables": ["CPU_PARTITION", "GPU_TYPE"]
      }
    ]
  }
}
```

The description is derived from the step tree the release is cut from, so a
recipe author, or a tool that composes recipes, reads which environments a
step supports from the record alone, without fetching the tree. Its parts:

- `contract` holds the step definition's `config` JSON Schema and its `inputs`
  and `outputs` (each entry: `type`, `required`, `description`).
- `implementations` lists every implementation of the step, sorted by its
  directory name under the step directory. `environments` maps each
  environment class name the implementation declares to the list of subtypes
  it admits; an empty list means every subtype.
  `requires_environment_variables` lists the environment variables the
  implementation requires, sorted.

Whenever the record is verified against a tree (on every channel refresh),
the description is derived again from the tree and compared with the
record's; a difference refuses the record, as a content hash difference does.
Verification also refuses a tree that holds, inside the step directory or a
shared path, a name the content hash skips (such as `__pycache__` or
`*.pyc`), so an archive cannot plant code the hash does not cover. Build and
packaging skip those names, so a developer's local cache does not block a
release.

## Channel index

A channel's index is a `channel.yaml` at the channel repository's root:

```yaml
channel: acme
repositories:
  - uri: https://github.com/acme/eval-steps.git
    signer: <public key fingerprint that signs this repo's step releases>
    records: <URI of the step release records location>   # optional
    distributions:                        # optional, in order
      - type: oci
        base: https://registry.acme.io/acme
      - type: pypi
        base: https://index.acme.io/simple
    steps:
      eval/score:
        versions: ["2.3.0", "2.4.1"]     # exact list, or
      eval/judge:
        range: ">=1.2,<2"                # a range; one of the two
        withdrawn: ["1.3.0"]             # optional
```

Fields:

- `channel`: the channel name, the namespace of every step the channel
  distributes. It matches `[a-z0-9][a-z0-9-]*`.
- `repositories`: the repositories the channel distributes from. Each entry
  holds:
  - `uri`: the repository URI.
  - `signer`: the fingerprint (64 lowercase hex characters) of the public key
    that signs this repository's step release records.
  - `records`: an optional URI where the step release records live, one of the
    `https`, `http`, `ssh` or `file` schemes. The server fetches it through
    the matching `git+` transport, with the same transport policy as a
    catalogue pin (plain-HTTP git is loopback-only); the native `git://`
    protocol has no transport the server allows. When it is absent, the
    records are read from the repository itself. The server reads each
    version's record as `<step>/<version>.json` with its `.sig` next to it.
  - `distributions`: an optional list of OCI and PyPI locations the
    repository's step releases are also published to (see
    [Distribution](#distribution)). Each entry holds a `type` (`oci` or
    `pypi`) and a `base` URI, and the server tries them in order when git
    cannot be reached.
  - `steps`: the steps distributed from this repository. Each step entry holds
    either `versions`, an exact list of `MAJOR.MINOR.PATCH` versions, or
    `range`, and exactly one of the two. A range is comma-separated clauses,
    each one of `>=`, `>`, `<=`, `<`, `==` followed by a version of one to
    three numeric parts. A partial version is padded with zeros, so `<2` is
    `<2.0.0`.
  - `withdrawn`: an optional list of versions that are listed or in range but
    not distributed. A withdrawn version is never distributed. Every version
    in the list becomes `withdrawn` in the server's admission state at the
    next refresh, whether or not the entry still offers it: a maintainer
    withdraws a version by moving it from `versions:` to `withdrawn:` (or
    deleting its tag), and the withdrawal reaches the state either way.

The index refuses a duplicate repository URI within the channel, and refuses a
step distributed from two repositories of the same channel.

The channel repository carries its public keys as `keys/<fingerprint>.pem`:
the keys allowed to sign the `channel.yaml` itself, and every repository's
step release signer named by the index.

### Initialising a channel repository

```shell
gb channel init NAME [--dir DIR]
```

Initialises the channel `NAME`'s repository at `DIR` (default: the current
directory). It refuses to overwrite an existing `channel.yaml`, then writes:

- `channel.yaml`: the index skeleton — the channel name and an empty
  `repositories` list — carrying the signing key's fingerprint in a comment.
  It parses with `gb channel check` as it stands.
- `.keys/NAME.pem`: a freshly generated ECDSA P-256 private signing key, mode
  `0600`. A `.gitignore` excluding `.keys/` is written (or extended), so the
  private key is never committed.
- `keys/<fingerprint>.pem`: the matching public key, published with the index
  as every channel repository does.
- `README.md`: a skeleton explaining how to add a repository and release a
  step.

The command runs without a gbserver; it is what a channel maintainer starts
from.

### Signing

The signature covers the canonical JSON form of the parsed index, so a
reformatted `channel.yaml` that parses to the same index still verifies. The
signature is written to `channel.yaml.sig` next to the index.

- `gb channel check DIRECTORY` parses and validates the `channel.yaml` at
  `DIRECTORY`.
- `gb channel sign DIRECTORY --key KEY` signs it, writing `channel.yaml.sig`
  next to it. `--key` is the PEM private key, ECDSA P-256 in PKCS#8 form.
- `gb channel verify DIRECTORY --trust TRUST_FILE` verifies the signature
  against the PEM public key in `TRUST_FILE`.

These three commands run without a gbserver; they are what a channel
maintainer runs. The demo indexes under
[`demo/catalogue/channels/`](../../demo/catalogue/channels/) follow this
format, and [`demo/catalogue/bin/step-release-job`](../../demo/catalogue/bin/step-release-job)
checks and signs a copy of them with the demo keys.

## Distribution

Steps and channel indexes are authored in git, but a release may also be
published to an OCI registry and a Python package index, so a server that
cannot reach git still resolves the same steps. Both are transport only:
every copy carries the same signed release record and the same tree, and a
server verifies every copy the same way before using it — the record's
signature under the repository's signer key, and the tree's content hash
against the record. A copy that does not verify is refused and the next
location tried. The format module is
[`distribution.py`](../../src/gbcommon/catalogue/distribution.py).

A channel's index lists, per repository, the `distributions:` the releases
are published to. The naming rule ties a release to its location:

- OCI: `<base>/<step-path-with-dashes>:<version>` — the base's scheme and
  host name the registry, its path prefixes the repository, the step's path
  with `/` replaced by `-` names the repository's last segment, and the
  version is the tag. `eval/score` `2.3.0` under
  `https://registry.acme.io/acme` is the repository `acme/eval-score`, tag
  `2.3.0`.
- PyPI: package `<channel>-<step-path-with-dashes>`, version `<version>` —
  `acme-eval-score` `2.3.0` on the base's simple index.

The channel's own signed index is publishable the same way: package
`gb-channel-<channel>` (versioned `MAJOR.MINOR.PATCH`, the maintainer's
choice, ordered by an index server) and OCI repository of the maintainer's
choice under the moving tag `index`.

### Packaging and publishing a step release

```shell
gb step package REPO_ROOT STEP_DIR --record RECORD --signature SIG \
    --channel CHANNEL --out OUT [--wheel/--no-wheel] [--oci/--no-oci]
gb step push-oci LAYOUT --registry REGISTRY --repository REPOSITORY --tag TAG
gb step publish-pypi WHEEL --upload-url URL --username USER --password-env VAR
```

`gb step package` exports the release commit named by the signed record and
verifies that tree first (the step directory and the shared files its
definition declares must hash to the record's content hash), then builds
artifacts carrying that tree, the record and its signature: a wheel
(`<channel>-<step-with-dashes>` at the release's version) and an OCI image
layout (a config blob and three layers: the deterministic tree tar+gzip, the
signed record, the base64 signature). Ignored and untracked working-tree
files are never shipped.
Nothing in the tree is imported or executed; the archives only extract
regular files, and absolute paths, `..` components, links and device nodes
are rejected before anything is written.

`gb step push-oci` and `gb step publish-pypi` upload what `package` built,
to the registry and index the channel's `distributions:` name. Publishing
commands refuse the public registries and indexes (`pypi.org`,
`upload.pypi.org`, `test.pypi.org`, `docker.io`, `ghcr.io`, `quay.io`,
`gcr.io`, `public.ecr.aws`, `mcr.microsoft.com`) and their subdomains, so a
release is only ever pushed to a registry or index the publisher names.
Plain HTTP is only accepted for `localhost` and `127.0.0.1`. A link or
redirect a remote index or registry supplies is followed to a loopback host
only when the configured base is itself loopback, and an HTTP error reports
the status, never the remote response body.

### Publishing a channel index

```shell
gb channel package DIRECTORY --version VERSION --out OUT \
    [--wheel/--no-wheel] [--oci/--no-oci]
gb channel push-oci LAYOUT --registry REGISTRY --repository REPOSITORY [--tag TAG]
gb channel publish-pypi WHEEL --upload-url URL --username USER --password-env VAR
```

`gb channel package` builds the same artifacts for a fixed list of the
channel repository's files: `channel.yaml`, `channel.yaml.sig`, the public
keys under `keys/`, and the root's `README*` and `LICENSE*` files. Nothing
else is packaged, so git metadata, the maintainer's private `.keys/` and any
stray file stay out; a PEM under `keys/` that holds a private key is refused.
A server that cannot reach git accepts the channel from an OCI registry or a
package index and verifies the index exactly as it does a git checkout.
`gb channel push-oci`
defaults its tag to `index`, the convention a server reads. The commands
require a signed index (`gb channel sign` first).

### How a server fetches

The server tries locations in order and verifies every copy:

1. git: the repository's records location (or the repository itself), then
   the repository tree at the commit the record names;
2. each distribution the channel index lists, in index order — an OCI
   artifact pulled by its version tag, or a wheel fetched by version from
   the simple index, each unpacked and checked against the record's
   signature and content hash before use.

The first verifiable copy wins. A git copy's tree lands in the shared
catalogue store under the `(repository, commit)` key a git fetch would have
used; a distribution copy installs only the files the record's content hash
covers (the step directory and the shared files its definition declares),
under a store key of that one release, so two steps released at one commit
never share a stored tree and a file a copy carries beside the covered ones
is never installed. The installed tree is verified before it is used, and a
stored tree that no longer verifies is replaced from a good source,
atomically, at refresh and at resolution; a reader of a tree sees the old
tree or the new one, never a partial one. A version no location serves a
verifiable copy of is left out of the admission state and retried on the
next refresh. A step's lineage records which location served the copy
(`location=git ...`, `location=oci ...`, `location=pypi ...`), and
`gb build lineage` prints it.

An accepted channel may itself live at an OCI or PyPI location: the
`accepted_channels:` entry's `uri` is then `oci+<registry-base>/<repository>`
(the tag read is `index`) or `pypi+<simple-index-base>` (the newest
`gb-channel-<name>` wheel). The refresh pulls or downloads the index, checks
its signature exactly as a git checkout's, and records the artifact's digest
(the OCI manifest digest, or the wheel's sha256) as the index's identity
where a git channel records its commit — a space accepts and resolves
through it the same way.

### Mirrors

A deployment behind a firewall can serve channels and releases from
internal mirrors with the `channel_mirrors:` server setting (YAML only):

```yaml
channel_mirrors:
  - from: https://github.com/acme            # a git URI prefix
    to: https://git.internal.acme
  - from: https://registry.acme.io           # or a distribution base
    to: https://registry.internal.acme:5000
```

Each rule maps a `from` prefix — the start of a git URI, an OCI registry
base, a PyPI index base or a channel's `oci+`/`pypi+` location — to a `to`
prefix it is rewritten to. A git URI matches in either spelling, `git+`
transport form or plain: the prefix is normalised away before matching.
Every location the server fetches (a channel
index, a records location, a repository tree, a distribution) is tried
through its matching mirror rewrites first, the listed location last; the
rewrites change only where the bytes come from, never what verifies them.
A `to` target follows the same URL policy as any fetch: plain HTTP is
accepted only for `localhost` and `127.0.0.1`, so an internal mirror must
be served over `https` (or `git+file`, for a git mirror on the same
machine).

## Accepting channels

A deployment lists the channels it accepts in the `accepted_channels:` server
setting (part of the deployment settings, see
[`deployment.py`](../../src/gbserver/types/deployment.py)):

```yaml
accepted_channels:
  - name: acme                      # channel namespace
    uri: git+https://github.com/acme/channel.git
    keys: [<public key fingerprint>, ...]
    gate:
      auto_admit: ">=2,<3"          # versions in range admitted on refresh
      manual_approval: false        # versions outside the range wait
      checks: [trivy, licence]      # required checks (stub registry)
      hold_majors: true             # a new major is never auto-admitted
```

Each entry holds a `name`, a `uri`, a `keys` list of at least one public key
fingerprint allowed to sign the channel's `channel.yaml`, and a `gate`.
Channel names and URIs are unique across the setting. The reserved name `gb`
may only be configured for the project channel. The `uri` names the
channel's git repository, or — when the signed index is published to an OCI
registry or a package index instead — an `oci+<registry-base>/<repository>`
or `pypi+<simple-index-base>` location (see
[Distribution](#distribution)); the refresh verifies the index the same way
whatever the location.

The `keys` list is the deployment's **pinned signer** for the channel, and
pinning one is required: accepting a channel without a pinned signer public
key or fingerprint is refused on a production server. A development server
(a standalone server, or one whose deployment name is a development one — the
same rule the `step_sources` policy follows) accepts it instead, logging a
warning, and verifies the channel's index against the keys its own repository
carries: a trust-on-first-use arrangement for local experimentation, never
for a shared deployment. `gb channel status` prints `signer not pinned` for
such a channel, so the relaxation never reads as a configured pin.

### The gate

The gate decides how a new step version of the channel is admitted on
refresh. Its four rules:

1. **`auto_admit`** is a version range. A version inside the range is admitted
   automatically, subject to the other rules. Without a range, every new
   version waits for an approval or is rejected.
2. **`hold_majors`** (default true) holds back a version whose major is
   greater than every major already admitted. With nothing admitted yet, the
   baseline is the major of the range's lower bound, or 1 when the range has
   no lower bound, so a channel cannot be initialised at an arbitrary high
   major.
3. **`checks`** names required checks. A version the range admits but whose
   gate names checks is pending until the checks pass. The checks are a stub
   registry for now.
4. **`manual_approval`** (default false) decides what happens to a version the
   range does not admit, or that `hold_majors` holds back: with it set the
   version waits for an approval, without it the version is rejected.

The rules combine: a version is admitted only when the range admits it, no
rule holds it back, and no check is pending.

### Refresh

`gb channel refresh NAME` (admin) refreshes the server's cache of the channel.
The refresh fetches the channel repository's tip, verifies its `channel.yaml`
against the accepted key fingerprints, checks that the index names the
channel, and checks the index against every other accepted channel's cached
index. A repository URI or channel name claimed by two accepted channels is
refused. Only then is the index recorded and every new step version run
through the gate.

Each new version is verified against its step release record first: the
record is fetched from the repository's records location, verified with the
repository's signer key, and checked against the step repository's tree at the
commit the record names — or, when git cannot be reached, from the
distributions the index lists for the repository, in order (see
[Distribution](#distribution)). A version no location serves a verifiable
copy of gets no state, is reported as `not judged` with the reason, and is
retried on the next refresh. A version already in the
admission state keeps its state, so a pending version stays pending until
approved — unless the gate changed since the state was decided: pending and
rejected versions are then judged again with the new gate, while admitted,
held and withdrawn ones are not changed by a gate change (a version an admin
approved stays admitted). The gate that decided is stored beside the state,
as canonical JSON of its fields.

Every refresh also re-checks what it already admitted: each `admitted`
version's release record is fetched and verified again, against the keys the
freshly verified index trusts for its repository. Trust changes — a signer
key rotated, a record rewritten, a key the channel repo no longer carries —
and a version that no longer verifies moves to the `held` state, with the
reason recorded beside the admission state. A version whose repository or
step the refreshed index no longer lists is held the same way, and an
approval of it is refused while the index does not list it. The refresh
reports every held version (`gb channel refresh` prints each one with its
reason), and `gb channel status` shows them. A held version is not admitted
(no step resolution serves it) and not withdrawn (a withdrawal is terminal):
it stays held until an approval re-verifies it. A version held only because
the index stopped listing its step is the exception: when the index lists the
step again from the same repository and the release still verifies, the refresh
admits it again.

A step the index moves to another signer keeps every state: the admitted
versions are re-verified against the new signer and held when they do not
verify, and pending, rejected, held and withdrawn states are untouched. A
step the index moves to another repository has every admitted version held
for an approval, even when its release verifies from there. A channel
re-accepted under the same name at another uri starts over: the refresh
keeps the withdrawals and judges every other version again, and until it
runs, resolution of the channel refuses.

The refresh stores each verified release record with its signature. A build
resolves an admitted version from the stored record and the step tree in the
store, and verifies both again, so it does not need the step repository to be
reachable. The signer and repository a resolution verifies against come from
the server's current cached index, whatever index the space accepted, so a
key the current index removed is never used. When a refresh can read no
location of an admitted version, the version stays admitted as long as its
stored record still verifies against the current index and keys; the server
logs a warning. This holds even when the step tree is missing from the store:
a build then fetches the tree and verifies it, or fails. When a location serves another record under the same
version, the version is held and the reason names both commits and content
hashes; an approval accepts the new record.

The channel's state lives in JSON files beside the cached index (the
admission state, the sources, the held reasons, the withdrawal reasons, the
recorded index commit and uri, the pinned offered lists). A state file that
does not exist means the empty state. A state file that exists but cannot be
read or parsed, or holds the wrong shape, stops the channel's refresh,
approvals, withdrawals and resolutions. The error names the file. Restore it
from a backup, or delete it and refresh the channel; deleting it loses the
approvals and withdrawals it held. The stored release
records are the exception: they are verified at each use, so an unreadable
one is only skipped. State files are written atomically, with the file and
its directory flushed to disk, so a crash of the host cannot leave a
truncated state behind.

The cached index commit is read before the refresh fetches and compared
under the channel's lock: when another refresh landed a different index
meanwhile, the refresh starts again from the new cached commit (at most
three runs, then an error), so a slow refresh never replaces a newer index
with an older one.

Any failure before the index is recorded keeps the previous cached index,
admission state and commit. The verified step trees land in the shared
catalogue store, where step resolution finds them. Versions are ordered as
versions, not as text, everywhere the server lists or judges them: the gate
judges them in ascending order, and `1.2.0` precedes `1.10.0` in every list
and message.

A `range:` step entry is resolved to a concrete version list once, at the
refresh of the index commit it belongs to: the list is pinned as server
state keyed by that commit (`offered/<commit>.json` under the channel's
cache directory, outside the fetched index tree) and a later refresh of the
same commit keeps it, so a tag pushed after the channel published the index
changes nothing until the channel publishes a new one. The tags are listed
through the `channel_mirrors:` rewrites like every other fetch; a repository
no location can list keeps the versions the previous index offered, as far as
the entry's range has them. The refresh reports it, and the next one lists the
tags again. An
`offered.json`
inside a fetched index tree — a git checkout, an OCI artifact or a wheel —
is ignored (and excluded when a channel is packaged): the pinned list is
the server's own record of what it resolved against the signed index, not
something a repository or mirror supplies. A space's step
resolution reads the pinned list of the index commit the space accepted and
never contacts the step repository to list tags.

### Approve, withdraw, status

A version ends in one of five states: `admitted`, `pending`, `rejected`,
`withdrawn` or `held`.

- `gb channel approve NAME STEP VERSION` (admin) moves a pending, rejected or
  held version to `admitted`. It verifies the release first, against the
  channel's cached index and the keys it carries, and refuses with the reason
  while the release does not verify. An approval is the only way back from
  `held`. It is refused while the cached index no longer distributes the step.
- `gb channel withdraw NAME STEP VERSION --reason REASON` (admin) withdraws a
  version, recording the reason. The version must be one the channel offered,
  spelled canonically (`1.2.3`, not `01.2.3`): a withdrawal that would
  silently miss its version is refused. A version the index offers but that
  was never processed (its release could not be fetched or verified, so it
  never resolved) can be withdrawn all the same, so an operator can tombstone
  a known-bad version they can see in the index. A withdrawn version never
  comes back: approval of a withdrawn version is refused. After withdrawing,
  the command prints the builds on the server that used the withdrawn version
  (see below).
- `gb channel status NAME` (admin) prints the channel's cached index commit
  and every step version with its state, the reason a version is held for,
  and `signer not pinned` when the deployment accepted the channel without a
  pinned signer (a development server only).

These commands call the server's admin REST API and need a super-admin token.

### Withdrawal and past builds

Stored lineage is never modified. A step resolved from a channel records its
origin — channel, version, commit, content hash — in the build's step
lineage when it runs, and a later withdrawal changes the channel's state,
not that record: a past build keeps saying exactly what it ran, even once
the channel refuses to hand that version out again. The question a
withdrawal raises — which builds ran what is now withdrawn? — is answered by
reading the stored records against the channel's current state, never by
rewriting them.

Two read-only server APIs answer it:

- `GET /channels/step-lineage/builds` finds the builds whose step lineage
  matches a `content_hash` (the hash of the step tree a build verified, with
  or without its `sha256:` prefix), optionally narrowed by `channel`,
  `step`, `version` and `space_name`; the three version fields may also name
  the target outright. At least one filter is required. The results are
  scoped by the caller's space access, like the build listing APIs: a
  caller sees a matching build only in a space they may list builds of, and
  a super admin sees every match. Each build appears once, with the lineage
  record that matched it.
- `GET /channels/{name}/withdrawn` returns the channel's currently withdrawn
  step versions with their reasons, as any authenticated caller. The state
  it reports is public by construction — a channel index is a signed public
  document, and the withdrawn versions are the ones its own `withdrawn:`
  lists or the server's cache refuse to distribute.

On top of these:

- `gb channel withdraw` prints, after the withdrawal, the builds that used
  the withdrawn version (via the step-lineage API above). The listing is
  informational: if it fails, the withdrawal has still happened and only a
  warning is printed.
- `gb build lineage --show-withdrawn` (off by default) decorates the channel
  steps of a build whose version is now withdrawn — `withdrawn=True` and,
  when recorded, the reason in the simple and full formats; `withdrawn:
  true` (and `withdrawn_reason`) on the record in the json format. The
  decoration reads the channel's current state; the stored record is
  unchanged, and without the flag the output is exactly what it was.

### Scan evidence on release records

The gate's `checks` name required checks, but the evidence of a check is not
part of any record yet. The plan is to attach scan evidence (a vulnerability
or licence scan of the step tree) to the step release record as a signed
referrer: the scan result, or a verifiable reference to it, is signed by the
scanner and linked to the release the same way the channel index links its
repositories, so the admission gate can one day admit a version only with
passing evidence attached. In the MVP, scanning runs upstream of the
release: the step author scans before cutting the release, and the gate's
`checks` remain a stub registry recording that a check is required, not its
outcome.
## Spaces

A space subscribes to accepted channels with a `channels:` list in its
`space.yaml`:

```yaml
channels:                           # a space.yaml
  - name: acme
    schedule: "@daily"
    narrow:
      steps: [train, evaluate]
      caps:
        train: "<3"
```

Each subscription names an accepted channel and may hold:

- `schedule`: when the channel is refreshed for the space. Without a cron
  library only the `@hourly`, `@daily` and `@weekly` names are understood;
  any other schedule is refused. A subscription without a schedule is always
  due.
- `narrow`: what the space takes from the channel. `steps` lists the step
  names subscribed to; without it the space takes every step. `caps` maps a
  step to a version range cap, and a resolution above the cap is refused,
  whatever the gate admitted. Either may be given alone. Without `narrow` the
  subscription takes the whole channel.

### Updating

```shell
gb space channels update SPACE_NAME [NAME]
```

Moves the space's subscriptions to the server's cached indexes. No channel
is refreshed by the update: a space only moves to an index a server refresh
(an admin's `gb channel refresh`, or the schedule's) already verified, so a
space admin cannot trigger the deployment-wide gate. With `NAME`, only that
channel is updated — and only when
the space's `space.yaml` subscribes to it; without it, every subscription
whose schedule is due. The command needs an admin of the space or a
super-admin. The space records the accepted index commit and the time of the
update for each channel.

### References in a build

A build names a channel step as `space://steps/<channel>:<step>@<major>`. The
major is required, and a reference without it is refused. The build takes the
newest version of that major that the channel offers the space, the gate
admitted and the space's `narrow` allows.

The server stores the versions with the build at its first run. A retry or a
restart runs the same versions, so a release admitted in between does not
change it. If one of them can no longer run, for example because it was
withdrawn, the build fails, and a new build resolves the step again.

The server checks for withdrawals again before each target starts. A target
whose version was withdrawn while the build ran does not start. A target that
is already running is not stopped.

## Step sources

The `step_sources` policy decides where a build's steps may come from:

- `channels-only`: a step URI must be a channel reference
  (`space://steps/<channel>:<step>@<major>`, the default `gb` channel
  included) or a builtin step (the `command` step, the default gbstep).
  Anything else — the space's own steps, a `file://` path, a direct
  `git://` URI — is refused at build validation, before it is fetched, with
  an error naming the URI and the policy. A step name without a channel is
  looked up in the builtins only.
- `any`: no restriction beyond the other settings.

The server sets it with the `step_sources` deployment setting (env
`GBSERVER_STEP_SOURCES`). Left unset, the default follows the deployment:
`any` on a development, standalone or local deployment, `channels-only`
otherwise (a shared or production server).

A space may narrow the policy with a `step_sources: channels-only` setting
in its `space.yaml`; a space setting `any` under a `channels-only` system
is refused when the space is loaded, with an error naming the policy.
Every step's lineage records the policy that was in force when it
resolved (`step_sources: any` or `channels-only`).

Production deployments should use `channels-only`: every step a build
runs then comes from a channel the deployment accepted (verified against
its release record) or from the builtins the server ships. Unreleased
steps — one still being developed, not yet cut as a release — are tested
on a development server, where the `any` policy admits them by `git://`
URI or by `file://` path.

A `file://` step is the path of an implementation in a clone of its repository,
for example `file:///work/eval-steps/eval/score/bash`. When its `step.yaml`
names the step it `implements`, the step runs as its release will: the config
is checked against the definition and exported, and the `shared_files` are
copied. It carries no version and no channel in the build record.

## Lock files

A recipe refers to steps by reference, `<namespace>:<step>@<major>`, where the
namespace is a channel name. Resolution picks a concrete release for each
reference. A lock file records that choice so a later run can reuse it
instead of resolving again. It is a `<recipe-name>.lock.yaml` written next to
the recipe:

```yaml
version: 1
steps:
  acme:eval/score@2: {version: 2.4.1, commit: <sha>, content_hash: <hash>, repository: <uri>}
```

The `version` key is the lock file format version, currently `1`. Each entry
under `steps` pins the release's `version` (its major equals the major number
of the reference it is locked for), the git `commit`, the `content_hash` of
the step tree, and the `repository` the release was resolved from. Entries
with the same content always serialise to the same bytes.

The `commit` and `repository` fields are informational. The server checks
the locked `version` and its `content_hash` against the release record; it
does not compare the commit or the repository.

### Recipes: requirements and locks

A recipe names the channel steps it uses in its `recipe.yaml` `steps:`
mapping, keyed by reference, each with the version range its resolution
must satisfy:

```yaml
name: eval-smoke
steps:
  acme:eval/score@2: ">=2.3"
```

`gb recipe lock` writes and updates the lock:

```shell
gb recipe lock <recipe-dir> --space SPACE
```

It asks the server to resolve every reference the recipe's `steps:` names,
through the channels that space subscribes to and narrowed by each
requirement, and folds the releases into `<recipe-name>.lock.yaml` with the
lock format's `update`. An entry the recipe's `steps:` no longer names is
dropped and printed. The endpoint it calls is read-only and needs a member
or an admin of the space. With `--check` nothing is written and the exit
code is 1 when the lock file would change, including when it holds an entry
the recipe no longer names or a version outside the requirement.

When a build of the recipe runs, each `space://steps/<channel>:<step>@<major>`
reference resolves through the channel pool with the recipe's requirement,
and a lock entry for the reference pins the release exactly — the locked
version must still be one the channel offers the space, and its content
hash must still match the release record, or the build fails asking for a
lock update. A build with a recipe may use only the channel steps its recipe names under
`steps:`. A reference without a lock entry resolves inside the requirement and
gives a warning. A lock file with a name that does not match the recipe's is
refused, because the build would run without the pins it holds. The recipe and
its lock file travel with the build archive; a
restart of the build serves the lock copy the server stored on the first
run, never one read from the archive again.

`gb build status` prints the version each channel reference of the build ran,
and the reason when the build failed. `gb build lineage` prints a channel step's record — its channel, version,
commit, content hash, that it verified, whether a lock entry pinned it, and
which location served the verified copy; `--show-withdrawn` decorates a
record whose version the channel has since withdrawn (see
[Withdrawal and past builds](#withdrawal-and-past-builds)). The command does
not run in standalone mode; there, read the stored lineage through the REST
API (`GET /builds/{id}` and the step-lineage endpoints):

```
eval/score@2: resolution=channel channel=acme version=2.4.1 commit=<sha> content_hash=deadbeef verified=True locked=True location=git https://github.com/acme/eval-steps.git
```
