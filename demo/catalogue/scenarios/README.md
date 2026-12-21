# Catalogue scenarios

One script per scenario, each recordable as a CLI video. A script prints a
narration line (`#`) before each step, shows each command (`$`) before its
output, and checks every outcome it claims. It exits non-zero when an outcome
does not happen, including a refusal that does not happen. Scripts are safe to
run more than once.

Numbers follow the scenario list in the demo design notes. Scenarios 6, 7, 8,
9 and 10 come with later work (contract diff on pull requests, restricted
networks, recipes, inner source, advisories).

## What they need running

- The demo services: `bash bin/demo-up`, then `bash bin/seed-repos` once.
- A demo gbserver. The scripts start it with `bin/demo-server start` when it is
  not running. It listens on `127.0.0.1:8091`, keeps its home, data and
  catalogue store under `.state/server`, and never touches another gbserver.
  Its settings trust the demo keys `acme-ci` and `granite-ci`, read release
  records from the records repositories, allow catalogues from `localhost`
  only, and fail a build whose catalogue does not verify. It is a development
  server (`development_server: true`), so it also accepts the unreleased pins
  scenario 2 uses. `DEMO_SERVER_PROFILE=production bin/demo-server start` runs
  a second server on `127.0.0.1:8092`, under `.state/server-production`, with
  `development_server: false`.
- The CLI of this checkout (`bin/gb`) with its own config dir, `.state/cli`.
  Set `GB_PYTHON` to a Python that has the project installed, or keep a
  `.venv` at the repository root.

The server fetches catalogues over `git+file` from bare mirrors of the demo
git host under `.state/git`, which the scripts refresh before they pin. The
demo git host serves plain HTTP, and the server fetches git over https, ssh or
file.

The CLI's update check asks the public GitHub repository for release tags.
The demo stays local, so the scripts give the CLI a config dir that records a
recent failed lookup; the CLI then skips the check.

## Scenarios

**3. Release** (`03-release.sh`). A maintainer merges a version bump into
`acme/eval-steps`, and `bin/release-job` signs a release record for the
merged commit with the acme CI key and commits it to the records repository
`acme/eval-steps-releases`. The script shows the record, shows that the
catalogue repository has no release commit, and verifies the record against
the released tree with `gb catalogue verify`. Each run releases a new version:
the next minor version when the branch's toy content differs from the hosted
repository, else the next patch version. `gb catalogue status` does not exist
yet, so the script shows the record itself. Run this first: the released
1.0.0 and 1.1.0 predate the toy scripts' executable bit and cannot run.

**1. Contracts catch bad config before launch** (`01-contracts.sh`). A build
sets `limit: -1` and misspells `threshold`. `gb build validate` and
`gb build start` both report the two errors, naming the step and each field,
and no job runs.

**2. Development pins** (`02-dev-pins.sh`). On a development server, the space
pins `acme-eval` to branch `main` with `gb catalogue add --branch main`: a
build runs `acme-eval:eval/toy-accuracy@1` from the branch head, and its lineage
records the branch, the served commit, an empty version and
`signer: unreleased`. The space then pins the same catalogue under a second
local name, `acme-eval-dev`: the qualified reference is refused until
`--catalogue acme-eval=acme-eval-dev` picks one of the two entries, and
`gb catalogue map` saves that choice as the space's default. A
second run overrides the step with a local working tree (`gb build start
--with-step eval/toy-accuracy=file:///...`) whose edit shows in `results.json`
and in lineage as `override: true`. A production server
(`development_server: false`) then refuses both: a build carrying the override
at validation, and a space pinned to the branch when it loads the space.

**4. Pin and run** (`04-pin-and-run.sh`). The space pins the latest release
by version and commit (written into `space.yaml`; `gb catalogue add` comes
with a later task). A build runs `acme-eval:eval/toy-accuracy@1`; the script
shows the config values in the step's `results.json` and the step's catalogue lineage:
catalogue, version, commit, step major, content hash, signer, verification and
access. The CLI does not print step metadata yet, so the lineage is read from
the REST API (`/api/v1/builds/<id>/status2`).

**5. What is refused** (`05-refused.sh`). Four pins that the server refuses
at validation, each with its reason: a commit that is not the one the release
record names; a release of `community/eval-steps` signed with the mallory key
where the server trusts only `acme-ci` for that catalogue and its source; a catalogue on a
host that is not on the allowlist; a private catalogue whose `credential`
secret the space does not have. The good pin is restored at the end and
validates.

**11. Shared code** (`11-shared-code.sh`). Both toy steps list
`shared/acme_eval` in their definitions. Changing one constant there and
running a dry-run `gb catalogue release` (scratch copy, throwaway key)
changes the content hash of both steps, so both ship in the next catalogue
release under one version.

**21. Step release** (`21-step-release.sh`). A step author tightens
eval/toy-accuracy's contract and bumps its version: `gb step check` refuses
a patch bump for a breaking contract change, the major bump the change
requires passes. The maintainer merges the bump, and `bin/step-release-job`
releases the step — a signed record in the records repository, an annotated
tag in the catalogue repository — and signs the acme channel index (the copy
under `.state/channels/acme`, verified with the acme public key). Each run
releases a new major: the previous release's major plus one, with the limit
minimum raised onto it (always a breaking change).

**22. Accept and gate** (`22-accept-and-gate.sh`). The demo server's
settings accept the acme channel (the index scenario 21 signed, published
as a git repository under `.state/git/channels/acme.git`), with a gate that
auto-admits the 1.x releases and holds every new major for an approval.
`gb channel refresh` caches it, `gb channel status` shows admitted and
pending per the gate, `gb channel approve` admits the pending major, and
`gb channel withdraw` withdraws it (a withdrawn version never comes back).
The space subscribes in its `space.yaml`, `gb space channels update` moves
it to the channel's index, and a build naming
`space://steps/acme:eval/toy-accuracy@1` runs. A recipe that locked the
withdrawn major is refused at validation with the withdrawal named. Run
scenario 21 first: each run of this scenario consumes the release the last
run of scenario 21 cut.

**23. Recipe lock** (`23-recipe-lock.sh`). acme-recipes carries the
eval-channel recipe: a `steps:` requirement naming
`acme:eval/toy-accuracy@1` with the range its resolution must satisfy. The
scenario syncs the recipe into the seeded working clone, `gb recipe lock`
resolves the reference through the space's subscription and writes
`eval-channel.lock.yaml`, and `--check` passes. A build of the recipe
carries its recipe and lock in the archive and runs the locked release;
`gb build lineage` records the channel, the version and the lock
(`resolution=channel channel=acme ... locked=True`). Needs scenarios 21
and 22.

`run-all.sh` runs them in the order 3, 1, 2, 4, 5, 6, 11, 21, 22, 23 and
prints a summary.

## Results

| Date | Scenario | Run 1 | Run 2 |
|---|---|---|---|
| 2026-12-18 | 3 Release | pass | pass |
| 2026-12-18 | 1 Contracts | pass | pass |
| 2026-12-18 | 4 Pin and run | pass | pass |
| 2026-12-18 | 5 What is refused | pass | pass |
| 2026-12-18 | 11 Shared code | pass | pass |

## Known gaps

- `gb build lineage` prints nothing for these builds; the scripts read step
  metadata from the REST API.
- The server cannot fetch from the demo git host directly (plain HTTP); the
  scripts use local bare mirrors.
