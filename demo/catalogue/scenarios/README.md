# Channels scenarios

One script per scenario, each recordable as a CLI video. A script prints a
narration line (`#`) before each step, shows each command (`$`) before its
output, and checks every outcome it claims. It exits non-zero when an outcome
does not happen, including a refusal that does not happen. Scripts are safe to
run more than once.

The scenarios show the channels demo: a step released through `gb step` and
the channel, a server that accepts the channel and gates its versions, and a
recipe locked to the channel's releases.

## What they need running

- The demo services: `bash bin/demo-up`, then `bash bin/seed-repos` once.
- A demo gbserver. The scripts start it with `bin/demo-server start` when it is
  not running. It listens on `127.0.0.1:8091`, keeps its home, data and
  catalogue store under `.state/server`, and never touches another gbserver.
  Its settings trust the demo keys `acme-ci` and `granite-ci`, read release
  records from the records repositories, allow catalogues from `localhost`
  only, and fail a build whose catalogue does not verify. It is a development
  server (`development_server: true`), and it accepts the acme channel with a
  gate that auto-admits the 1.x releases and holds every new major for an
  approval.
- The CLI of this checkout (`bin/gb`) with its own config dir, `.state/cli`.
  Set `GB_PYTHON` to a Python that has the project installed, or keep a
  `.venv` at the repository root.

The server fetches the channel index over `git+file` from a git repository
under `.state/git`, which the scripts publish from the signed index the
release job leaves in `.state/channels`. The demo git host serves plain HTTP,
and the server fetches git over https, ssh or file.

The CLI's update check asks the public GitHub repository for release tags.
The demo stays local, so the scripts give the CLI a config dir that records a
recent failed lookup; the CLI then skips the check.

## Scenarios

**21. Step release** (`21-step-release.sh`). A step author tightens
eval/toy-accuracy's contract and bumps its version: `gb step check` refuses
a patch bump for a breaking contract change, the major bump the change
requires passes. The maintainer merges the bump, and `bin/step-release-job`
releases the step with a signed record in the records repository and an
annotated tag in the catalogue repository, and signs the acme channel index
(the copy under `.state/channels/acme`, verified with the acme public key).
Each run releases a new major: the previous release's major plus one, with
the limit minimum raised onto it (always a breaking change).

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
the build's lineage records the channel, the version and the lock
(`resolution=channel channel=acme ... locked=True`). Needs scenarios 21
and 22.

`run-all.sh` runs them in the order 21, 22, 23 and prints a summary.

## Known gaps

- `gb build lineage` is not available in standalone mode; the scripts read a
  build's step lineage from the REST API.
- The server cannot fetch from the demo git host directly (plain HTTP); the
  scripts publish what the server fetches as local git repositories under
  `.state/git`.
