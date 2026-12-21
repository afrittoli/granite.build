<!-- Exported from the Claude Doc on 2026-12-21 (rev 287). Suggestions not yet accepted are not included. Diagrams: SVG rendered from the doc widgets; mermaid versions written from them. -->

# Proposal: versioned steps distributed through channels

Dec 21, 2026 · @Andrea

# Part 1: Overview

granite.build runs training, evaluation and data workloads for teams across IBM, and as an open source project it also runs on clusters outside IBM. The steps and recipes these teams write are often useful beyond the team that wrote them, and the ways they get shared follow the familiar split between inner source and open source. Within IBM, or any other organisation that adopts granite.build, a team writes steps for its clusters, storage and data, and recipes for its models; other teams in the organisation can reuse them and help maintain them, while they stay inside the organisation. In the open, communities, companies and open source projects can publish steps and recipes that other organisations can adopt, fix and extend. Today both kinds of sharing go through a pull request to this repo. An organisation’s internal steps either become public or stay in a repo added to its spaces’ `base_uris`, where other teams cannot find them. A step has no version, so when its author changes it every build that uses it picks up the change at its next run, tested or not. Nothing records who published a step, so a space has no way to decide whose code it runs on its clusters.

This proposal lets teams and projects release steps from git repos they own, and lets each organisation decide which releases its servers may run. A step carries its own version in its definition and is released on its own, as a signed record of one commit and the step’s content, identified in the repo by a path-prefixed tag. Steps are distributed through **channels**: signed indexes, maintained by channel maintainers independent of any deployed system, that list the git repositories a channel distributes steps from and the step versions it offers. The channel name is the namespace of every step it distributes. A system admin accepts a channel, pins its signing keys and sets the admission gate that decides which versions the deployment takes; a space admin subscribes the space to accepted channels and may narrow what it takes from each. A build names a step as `space://steps/<channel>:<step>@<major>`, with the project’s `gb` channel as the default. A recipe names the steps it uses the same way, each with the version range its resolution must satisfy, and a lock file next to the recipe pins the exact release each run uses.

## The problem

- **Steps and recipes are shared by adding them to granite.build.** This repo holds the 35 framework steps, 106 recipe `build.yaml` files and 4 build templates. A step kept in another repo can be used by adding that repo to a space’s `base_uris`, but there is no list of such repos to search, and no version to pin.
- **Steps have no typed contract and no version.** Each implementation’s `step-template.yaml` lists config defaults and typed inputs and outputs. Config fields have no types or descriptions, and nothing checks that the implementations of one step for different environments accept the same config. A build gets whichever copy of a step its space’s `base_uris` hold at the time.
- **Users cannot search for shared steps and recipes, or check whether a step fits their cluster before running it.** Recipes have no URI. `gb step list` shows each step’s name, description and URI. It does not show the contract, the supported environments, a version or a maintainer.
- **Builds record which step ran, not where it came from.** A build keeps the `step_uri` it was given and a copy of the resolved step files in its workspace. It does not record which `base_uris` entry the step came from or that entry’s commit, and nothing checks who published the step.
- **Framework steps are kept in two places.** `make publish-step` copies each step, its tests and fixtures into `configurations/assets`, and a change has to be published to both. `check-published` and a unit test check that the copies match.

Detail: [Background](#background) and [Problems](#problems) in Part 2.

## The proposal

![A build runs only steps a channel offers, the system admitted and the space takes](diagrams/01-overview.svg)

<details><summary>Mermaid source</summary>

```mermaid
---
title: A build runs only steps a channel offers, the system admitted and the space takes
---
flowchart LR
  repo["<b>Step repository</b><br/>definition with its version<br/>implementations per environment<br/>one repo, many steps"]
  rel["<b>gb step release</b><br/>checks the bump for the diff<br/>record: commit, content hash<br/>signed; tag eval/unitxt/v2.3.0"]
  chan["<b>Channel repository</b><br/>signed channel.yaml<br/>repos, offered versions<br/>public keys, withdrawals"]
  build["<b>Build</b><br/>names channel, step, major:<br/>space://steps/acme:eval/score@2"]
  srv["<b>gbserver (system admin)</b><br/>accepts channels, pins keys<br/>refresh verifies index, records<br/>admission gate admits versions<br/>resolves from cached trees"]
  space["<b>Space</b><br/>subscribes to channels<br/>narrows steps, caps versions<br/>recipe lock pins the release"]
  lin["Lineage: channel, version, commit, content hash, verified, locked, policy"]
  repo --> rel --> chan
  rel -- "refresh: index, records" --> srv
  chan -- subscribes --> space
  build --> srv
  space --> srv
  srv --> lin
  classDef main fill:#e5edff,stroke:#0f62fe,stroke-width:2px
  class rel main
```

</details>

Step repository · definition with its version · implementations per environment · one repo, many steps\
gb step release · checks the bump for the diff · record: commit, content hash · signed; tag eval/unitxt/v2.3.0\
Channel repository · signed channel.yaml · repos, offered versions · public keys, withdrawals\
Build · names channel, step, major: · space://steps/acme:eval/score@2\
gbserver (system admin) · accepts channels, pins keys · refresh verifies index, records · admission gate admits versions · resolves from cached trees\
Space · subscribes to channels · narrows steps, caps versions · recipe lock pins the release\
subscribes\
refresh: index, records\
Lineage: channel, version, commit, content hash, verified, locked, policy

An author’s repo holds many steps, each with a definition and its implementations. The author releases a step with `gb step release`, which checks the version bump the contract change requires and writes a signed record of one commit and the step’s content hash; the release is identified in the repo by an annotated tag such as `eval/unitxt/v2.3.0`. A channel maintainer lists the repo and the versions the channel offers in a `channel.yaml`, signs it and publishes it in a channel repository that carries the channel’s public keys. A system admin accepts the channel with the key fingerprints to trust and the admission gate, and runs `gb channel refresh`, which verifies the index and every new version’s record and runs the gate. A space admin subscribes the space and may narrow what it takes from the channel. At build time the server resolves a reference from the cached, verified step trees, and a lock file next to a recipe pins the exact release. Signatures and conflicts are checked when a channel is accepted, refreshed or subscribed to, never at build time.

- **Step release**: one step, one version, one commit, one content hash, signed. [Step definition](#step-definition), [Versioning and releases](#versioning-and-releases)
- **Channel**: a signed index of repositories and versions, maintained independently of any deployed system. [Channel](#channel)
- **Gate**: the admission rules a system admin sets for an accepted channel. [Accepting, caching and the admission gate](#accepting-caching-and-the-admission-gate)
- **Space subscription**: which accepted channels a space uses, and what it takes from each. [Space binding](#space-binding)
- **Recipe and lock file**: a recipe states a version range per step; the lock file pins the release. [Recipes](#recipes)

## How a change ships

![One PR, one per-step release; the contract diff sets the minimum bump](diagrams/02-change-flow.svg)

<details><summary>Mermaid source</summary>

```mermaid
---
title: One PR, one per-step release; the contract diff sets the minimum bump
---
flowchart LR
  pr["<b>Pull request</b><br/>changes a step and sets its new version"]
  chk{"bump covers<br/>the diff?"}
  refused["<b>Bump refused</b><br/>breaking diff needs a major<br/>additions need a minor<br/>raise the version"]
  merge["<b>Merge</b><br/>tests ran for every step<br/>whose content hash changed"]
  rel["<b>Step release</b><br/>gb step release signs record<br/>tag eval/unitxt/v2.3.0"]
  gate["<b>Channel lists, gate admits</b><br/>spaces take it on update<br/>gb recipe lock moves locks"]
  builds["<b>Builds run it</b><br/>same references, no edits<br/>lineage records the release"]
  pr --> chk
  chk -- yes --> merge --> rel --> gate --> builds
  chk -- no --> refused -- revise --> pr
  classDef main fill:#e5edff,stroke:#0f62fe,stroke-width:2px
  class rel main
```

</details>

Pull request · changes a step and sets · its new version\
bump covers · the diff?\
yes\
no\
revise\
Merge · tests ran for every step · whose content hash changed\
Bump refused · breaking diff needs a major · additions need a minor · raise the version\
Step release · gb step release signs record · tag eval/unitxt/v2.3.0\
Channel lists, gate admits · spaces take it on update · gb recipe lock moves locks\
Builds run it · same references, no edits · lineage records the release

A contributor opens one PR with the change and the step’s new version in its definition. The release tooling diffs the contract with the previous release of the same step and enforces the minimum bump: a breaking change needs a major, a compatible addition a minor, anything else a patch. A release covers one step; the other steps in the repo keep their versions and their test results. The channel lists the new version, exactly or through a range it already carries. The gate admits it under its rules, and spaces take it when their subscriptions update. A security fix is a patch release of the one step with nothing else in it. A bad version is withdrawn, which blocks the new builds and restarts that would use it.

None of this slows down development. On a development server a build may name a step by a `file://` path or a direct git URI with a commit pin, and a build can replace any step of a recipe with a local copy, so an author changes and runs as many steps as they need without releasing anything. The `step_sources` policy keeps this off shared and production servers. Detail: [Developing without a release](#developing-without-a-release), [Contract changes](#contract-changes-capture-check-convey-break), [Change scenarios](#change-scenarios).

## What changes for whom

| Who | Today | With channels |
| --- | --- | --- |
| Build authors | Name steps as `space://steps/<name>`; run recipes by path from a clone | The same names with a channel and a major (`acme:eval/score@2`, the `gb` channel implied when none is named); recipes by name, each step a reference with a range, a lock file pinning the release; validation errors name the step, the requirement, what is offered and which channel to update |
| Step and recipe authors | A PR to granite.build, `make publish-step`, copies and drift checks | A PR to any step repo: definition, implementations, tests, version. `gb step release` checks the bump and signs the record; `gb step init` writes a stub that passes `gb step check` |
| Channel maintainers | No role | Maintain and sign a `channel.yaml`, publish it with the channel’s public keys; `gb channel init` starts a channel repository |
| System admins | A `base_uris` chain; builds do not record which commit a step came from | Accept channels with pinned keys and a gate; run `gb channel refresh`, `approve`, `withdraw` and `status`; the system cache of admitted indexes and step trees |
| Space admins | No role beyond editing `base_uris` | Subscribe in `space.yaml`, narrow by step and version cap, run `gb space channels update` |
| Downstream teams | Link or embed a granite.build clone (granite.build.internal, #864, #866) | Subscribe to the `gb` channel and their own; their steps in their own channel |

## Key decisions

1. **Steps are the unit of versioning.** Each step carries its own `MAJOR.MINOR.PATCH` in its definition and is released on its own, with a path-prefixed tag and a signed record of one commit and its content hash. Why: a repo holding many steps changes too often as a whole for recipes to pin, and a consumer that needs one step fixed should not take a new version of every step beside it. [Versioning and releases](#versioning-and-releases)
2. **The release tooling enforces the bump.** A breaking contract change requires a major, a compatible addition a minor, anything else a patch. Why: a version that must go up on every change is a rule every contributor meets on every PR and every reviewer checks; the contract diff decides. [Contract changes](#contract-changes-capture-check-convey-break)
3. **Channels are the unit of distribution and trust.** A channel is a signed index, maintained by channel maintainers independent of any deployed system, listing the repos it distributes and the signer of each; the channel name is the namespace of every step it distributes, and a repo belongs to one channel. Why: a version says what changed, and says nothing about who stands behind the code or whether a deployment may run it; distribution and trust need a unit of their own. [Channel](#channel)
4. **System admins accept channels and run the admission gate; space admins subscribe and may narrow.** A version is available to a build when the channel offers it, the system admitted it and the space’s narrowing permits it. Why: which code a deployment may run is the operator’s decision, and which of that a team uses is the team’s; one gate per deployment, one subscription per space. [Accepting, caching and the admission gate](#accepting-caching-and-the-admission-gate)
5. **A reference names the channel and the major.** `space://steps/<channel>:<step>@<major>`, with the project’s `gb` channel as the default; recipes always qualify step names with the channel, except the project channel. Why: the major is the compatibility promise, and the channel is the namespace, so a reference states both where the step comes from and what contract it may carry. [Resolution](#resolution)
6. **Recipes state requirements; the lock file pins releases.** A recipe maps each reference to a version range, and a lock file next to the recipe records the exact release: version, commit, content hash, repository. Why: ranges express compatibility, locks give reproducibility; the build runs the lock, the author writes the range. [Recipes](#recipes)

7) **Signatures and conflicts are checked at accept, refresh and update time, never at build time.** The space records the accepted index commit, and a range in an index is resolved to a version list once, at refresh. Why: builds stay fast and offline, and a tag pushed after the channel published an index changes nothing until the channel publishes a new one. [Accepting, caching and the admission gate](#accepting-caching-and-the-admission-gate)
8) **Withdrawal is permanent and reaches locked builds.** A withdrawn version is skipped by new resolutions, a locked build that would use it fails naming the withdrawal, and lineage and the cache keep it. Why: a bad version has to be stoppable on every system that admitted it, without rewriting what past builds recorded. [Withdrawal](#withdrawal)
9) **Development needs no release.** The `step_sources` policy is `any` on local, standalone and development servers, where a build may name a step by `file://` path or a direct git URI with a commit pin, and `--with-step` replaces a recipe’s step for one build. Elsewhere the default is `channels-only`, and production docs recommend it. Why: if every edit needed a release, authors would avoid changing shared steps. [Developing without a release](#developing-without-a-release)
10) **Git is the authoring backend; OCI and PyPI are distribution backends; mirrors serve air-gapped sites.** The channel definition lists distributions per repository, system admins may add mirror rules, and the server verifies every copy against the signed record and the content hash. Why: the signature covers content, not location, so where a release came from does not change what verifies. [Restricted networks](#restricted-networks)
11) **Keyed signing first.** Step records and channel indexes are signed with ECDSA P-256 keys; the project channel signs with a keyed signer, Sigstore keyless signing is follow-up work, and secret management for signing keys is pluggable. Why: keyed signing works everywhere, on git and CI, with no external service to run first. [Signing and verification](#signing-and-verification)
12) **No migration.** The earlier design of this proposal exists only as a demo, with no deployment using it; channels replace it and the demo is converted. Why: nothing outside the demo has to move. [Implementation plan](#implementation-plan)

## Plan at a glance

![Six phases build channels on step releases; follow-up work comes after](diagrams/03-plan.svg)

<details><summary>Mermaid source</summary>

```mermaid
---
title: Six phases build channels on step releases; follow-up work comes after
---
flowchart LR
  ch1["<b>CH-1 Releases</b><br/>version, bump check<br/>signed record<br/>path-prefixed tag"]
  ch2["<b>CH-2 Accept, gate</b><br/>accepted channels<br/>refresh verifies<br/>space subscriptions"]
  ch3["<b>CH-3 Resolution</b><br/>offered, admitted, narrowed<br/>lock file format"]
  ch4["<b>CH-4 Recipes</b><br/>requirements<br/>gb recipe lock<br/>gb build lineage"]
  ch5["<b>CH-5 Demo</b><br/>demo on channels;<br/>earlier demo code removed"]
  ch6["<b>CH-6 Backends</b><br/>OCI and PyPI<br/>mirror rules<br/>every copy verified<br/><i>then prod: switch, verify</i>"]
  fu["<b>Follow-up work</b><br/>recipe signing<br/>Sigstore, scans<br/>public marketplace"]
  ch1 --> ch2
  ch1 --> ch3
  ch3 --> ch4
  ch3 --> ch5
  ch4 --> fu
  ch4 --> ch6
  ch5 --> ch6
  note["Any phase: legacy steps (#736) move into the gb channel; the LSF template's steps stay until #741"]
  classDef main fill:#e5edff,stroke:#0f62fe,stroke-width:2px
  classDef ref fill:#f2f4f8,stroke:#6f6f6f
  class ch1 main
  class note ref
```

</details>

CH-1 Releases · version, bump check · signed record · path-prefixed tag\
CH-2 Accept, gate · accepted channels · refresh verifies · space subscriptions\
CH-3 Resolution · offered, admitted, · narrowed · lock file format\
CH-4 Recipes · requirements · gb recipe lock · gb build lineage\
CH-5 Demo · demo on channels; · earlier demo code · removed\
Follow-up work · recipe signing · Sigstore, scans · public marketplace\
CH-6 Backends · OCI and PyPI · mirror rules · every copy verified\
then prod: switch, verify\
Any phase: legacy steps (#736) move into the gb channel; the LSF template's steps stay until #741

1. CH-1 · Step release and bump checks · version in the definition · contract diff · signed records · path-prefixed tags
2. CH-2 · Accept, cache and gate · accepted channels · index and record verification · admission states · space subscriptions
3. CH-3 · Resolution and lock file · reference form · offered ∩ admitted ∩ narrowed · lock format
4. CH-4 · Recipes and lineage · requirements · `gb recipe lock` · `gb build lineage`
5. CH-5 · Demo conversion and removal · the demo converts · the earlier demo code goes
6. CH-6 · Backends · OCI and PyPI distributions · mirror rules
7. CH-7 · Policy and follow-ups · `step_sources` · `gb step init`, `gb channel init` · withdrawal lists past builds · gate recheck
8. Next · Framework steps and prod · definitions for the 35 framework steps · released through the `gb` channel · prod switched (not started)

CH-1 to CH-7 are done in the MVP. Follow-up work: `--with-step`, `requires_environment_variables`, release notes from contract diffs, recipe signing, Sigstore keyless signing, scan evidence as signed referrers, `gb step init` for other environments, a public marketplace.

Detail: [Implementation plan](#implementation-plan).

# Part 2: Detailed design

The current state, the design of each part, the implementation plan, and the alternatives, prior art and scenarios behind the decisions in Part 1.

## Background

Today the generic name exists, but the set of implementations behind it is whatever a directory search of the space chain finds. References are to `origin/main` at `bdeec1a1`.

**Resolution.** `SpaceURI` resolves `space://steps/<name>` (`src/gbcommon/uri/space.py:114-121`, about 1,300 lines in all):

- Only copies whose `step.yaml` `environment_configs` admit the active environment class and subtype are candidates.
- The space root’s `steps/<name>` wins outright. Otherwise the first base in `base_uris` order that holds a candidate wins.
- Within a base, a copy next to the environment’s own `environment.yaml` beats a shared copy, and among shared copies the one declaring the fewest classes wins. A tie fails with `Ambiguous space uri`.
- Validation resolves steps inside `SpaceURI.with_current_env_class_name(...)` (`src/gbserver/build/build.py:485-492`), so the same name gives different implementations on different environments.

**Layering.** A space lists `base_uris`, searched after the space itself and before the builtins (`src/gbserver/build/space.py:276-292`). A base can be a `file://` path or a git URI, and a `file://` base may start with `$GB_HOME` (#879). `configurations/spaces/local/space.yaml` layers `file://../../assets`, then `file://$GB_HOME/local-space/overlay`, where `make templated-envs` renders each developer’s environments.

**Publishing.** Framework steps live in `steps/<category>/<name>/<env>/`. `make publish-step` (`steps/common.mk`) renders `step-template.yaml`, binds the image reference, and copies the step into `configurations/assets/`, its tests into `test/steps/` and its fixtures into `test-data/steps/`, rewriting each fixture’s `space_uri`. `make check-published` and `test/unit/asset/test_published_steps_match_their_templates.py` fail when the copies drift. Prod reads the committed copies through the `gbspace-public` space.

**Size.** `configurations/assets` and `src/gbserver/builtins` hold 92 `step.yaml` files for 84 step names. Six names have more than one implementation: `hello` (4), `sage-eval`, `sage`, `bfcl-eval`, `digit`, `train/fm-tune` (2 each). Most of these are legacy per-cluster copies.

**Templated environments.** Since #879, `configurations/templates/environments/` holds environment templates (`skypilot-slurm`, `skypilot-lsf`), rendered from private parameter files into the home overlay as `space://home/environments/<name>`. Anything beside a template is copied with it: the `skypilot-lsf` template carries five steps (`openinstruct-sft`, `openinstruct-rl`, `bcb-server`, `code-server`, `rm-server`), which resolve as that environment’s own copies. Since #906, an environment can define `variables:`, and a step config reads them as `{{ environment.variables.NAME }}`. The SLURM build tests use `CPU_PARTITION`, `GPU_PARTITION` and `GPU_TYPE` this way, so one fixture runs on any SLURM cluster whose environment defines them.

**Downstream repos.** granite.build.internal links a granite.build clone (`GB_CHECKOUT`) and lists its `configurations/assets` in its own spaces’ `base_uris`, after the internal repo’s assets and before the home overlay. It hosts the IBM integration build tests this way (granite.build.internal #19), and its BlueVela `skypilot-slurm` parameter file defines `GPU_TYPE` for the #906 variables (granite.build.internal #23). #864 (PR #868) adds `steps/downstream.mk` and a YAML-only fixture runner for a repo that has granite.build as a git submodule. #866 makes `steps/common.mk`’s roots overridable, so a downstream repo can author steps and publish them into its own `configurations/assets`.

## Problems

For people who write steps and recipes:

1. **Sharing means a pull request to granite.build.** Everything another user can run by name ships in this repo: 35 framework steps under `steps/`, 106 recipe `build.yaml` files under `recipes/`, and 4 build templates under `configurations/assets/templates`. Each is reviewed by this repo’s maintainers and released with the server. A team’s eval step, or a fine-tuning recipe for one model family, has no place to live unless the maintainers take it on.
2. **A step outside this repo cannot be named or versioned.** A user’s own step (a `file://` step directory, as the create-step skill writes it) is referenced by a path from their `build.yaml`. To reuse it, someone else copies the directory, or adds the author’s repo to their space’s `base_uris` at whatever commit it is on. Nothing states its version or what it needs from the environment.
3. **Recipes have no address.** A recipe is a `build.yaml` with a `parameters.yaml` and a site example, run by path from a clone of this repo. It has no URI, no version and no listing. `gb template list` shows only the build templates of the active space.
4. **There is no way to find shared work.** `gb step list` lists the steps of one space or one GitHub repo (`--step-repo`). There is no place to look for steps and recipes others have published, and a listing shows no inputs, outputs, supported environments, version or maintainer.
5. **A user cannot judge a shared step before running it.** They cannot see what config it takes, which environment classes it was tested on, which site values it reads from the environment, or who maintains it. They find out when a build fails on their cluster. Running it also runs the author’s code and image there, with nothing recorded about which revision ran.

These follow from how resolution and publishing work today:

1. **No step contract.** No file states what `eval/unitxt` takes and produces. Each implementation carries its own `step.yaml`, and the resolver groups them only by path. When two implementations drift, a build passes on one environment and fails on another, and nothing reports it until the build runs.
2. **Variant choice follows directory layout.** Whether a copy counts as an environment’s own or as shared depends on where it sits in the tree. `publish-step` exists largely to put files where the search finds them, and every new feature has to handle both the source and the published copy (#805 spends part of its diff keeping `site-env/` out of publishing and drift checks).
3. **No explicit version per deployment.** “k8s prod runs v3, the SLURM staging cluster runs v4-rc” can only be expressed by giving each server a different space chain. Neither the build nor the space names the version a step resolves to, so a result cannot be traced to a step revision without inspecting the server’s files.
4. **A new source means changing the space chain or the repo.** A team with a private cluster gets the public steps by linking or embedding a granite.build checkout: granite.build.internal links a clone, and #864 (PR #868) and #866 build on a git submodule. The public steps it runs are whatever commit that checkout is at, and steps it authors need their own `publish-step` copy and drift checks in the downstream repo.
5. **Two copies and two test modes.** Step tests run against the generated local space and against the published copy. The drift checks, the `space_uri` rewriting and the duplicated fixtures exist only because of the copy.

## Goals and non-goals

Goals:

- Anyone can release steps from a git repo they own, and recipes from any git repo, and have others use them by name with no change to granite.build.
- Users find released steps through channels, with their contract, supported environments, version and maintainers.
- Before a build runs, a user can tell whether a shared step or recipe fits their environment.
- A server runs no shared step unless its admin has accepted the channel and admitted the version, and every build records which release of each step ran and that it verified.
- On a development server, an author can change one step or many and run them in a build or a recipe without a release.
- A deployment whose server cannot reach public git hosts or registries can still use shared steps, through mirrors of the same signed content.
- A build names a step by an infrastructure-independent name, and gets the right implementation for the target’s environment and the space it runs in.
- Each step has one written contract, and every implementation is checked against it.
- A space states, in one file, which channels it subscribes to and what it takes from each.
- A channel can live in any git repo, signed, with no copy into this repo. The server gets a release from that repo, from an internal mirror of it, from a Python package index, or from a registry that holds it as an OCI artifact.
- Site values (partitions, accounts, paths, GPU model) stay in environments, rendered from parameter files (#879) and exposed to step configs as environment variables (#906), so one implementation and one fixture serve every cluster of its kind.

Non-goals:

- Changing the build.yaml schema beyond the channel reference form on `step_uri`.
- Replacing site files or the environment templates (#540, #757, #824, #879, #906).
- Removing `space://` names. They stay the way builds refer to steps.
- A hosted registry service. Channels are git repos, publishable to OCI and PyPI as well; a public marketplace can be built on them later.
- Sharing environment templates. A template per cluster kind (`skypilot-slurm`, `skypilot-lsf`) could be shared across organisations, with site values kept in each site’s parameter file, and could later be distributed next to the steps that run on it. For now templates stay in `configurations/assets`.
- Recipe signing in the MVP. Recipes stay unsigned; private recipe repos are allowed with space credentials. Signing is follow-up work.
- Scanning in the MVP. Scanning happens upstream; the plan is to attach scan evidence to release records as signed referrers.

## Design

Four objects, each in its own file, replace the directory search: a definition with its version, its implementations, the channel that distributes them, and the space that subscribes to channels.

![Gate and space pick the version, the environment picks the implementation](diagrams/04-resolution.svg)

<details><summary>Mermaid source</summary>

```mermaid
---
title: Gate and space pick the version, the environment picks the implementation
---
flowchart LR
  build["<b>Build</b><br/>step_uri, channel acme:<br/>acme:eval/unitxt@1"]
  prod["<b>Space: prod</b><br/>gate admitted 1.8.0, 1.9.0<br/>lock pins 1.9.0, commit, hash"]
  staging["<b>Space: staging</b><br/>gate also admitted 1.10.0<br/>no lock: newest in range"]
  env["<b>Target environment</b><br/>Skypilot, subtype slurm"]
  subgraph acme["Channel acme, verified"]
    rel["<b>eval/unitxt 1.x release</b><br/>config, inputs, outputs"]
    bash["Bash (local)"]
    k8s["K8s"]
    sky["<b>Skypilot: slurm, k8s, aws</b>"]
  end
  build --> prod --> rel
  build --> staging --> rel
  env -- "selects by class and subtype" --> sky
  classDef main fill:#e5edff,stroke:#0f62fe,stroke-width:2px
  class sky main
```

</details>

Build · step\_uri, channel acme: · acme:eval/unitxt@1\
Space: prod · gate admitted 1.8.0, 1.9.0 · lock pins 1.9.0, commit, hash\
Space: staging · gate also admitted 1.10.0 · no lock: newest in range\
Channel acme, verified\
eval/unitxt 1.x release · config, inputs, outputs\
implementations\
Bash (local)\
K8s\
Skypilot: slurm, k8s, aws\
Target environment · Skypilot, subtype slurm\
selects by class and subtype

The build carries only the reference. The channel offers versions, the system admits some of them, the space narrows, and the target environment picks the implementation.

### Step definition

One per step name and major version. It holds the contract, the step’s major number and its full version, and nothing about infrastructure.

```yaml
# steps/eval/unitxt/definition.yaml, in any step repository
kind: StepDefinition
name: eval/unitxt
major: 2             # must equal the MAJOR part of version
version: 2.3.0       # the version the next release carries
description: Run a unitxt card against a model.
config:              # JSON Schema for the step's config block
  type: object
  required: [card, model_args]
  properties:
    card: {type: string, description: unitxt card name}
    model_args: {type: string, description: model arguments for the harness}
    limit: {type: integer, default: 10, description: examples per task}
inputs:
  model: {type: model, required: false}
outputs:
  results: {type: dataset}
```

The version is `MAJOR.MINOR.PATCH` with no pre-release or build parts and no leading zeros in a part, and its MAJOR must equal the `major` field. A step directory may instead hold exactly one `definitions/*.yaml` as its contract. A release requires a version in the definition.

### Implementation

One per environment class (and subtype where it matters). It declares what it implements and keeps today’s `step.yaml` launch contract, so existing launchers need no change.

```yaml
# steps/eval/unitxt/skypilot/step.yaml
kind: StepImplementation
implements: eval/unitxt@2
environments:
  - class: Skypilot
    subtypes: [slurm, kubernetes, aws]
image: quay.io/granitebuild/steps/eval/unitxt:<digest>
# ... the current step.yaml body: launch, bash_scripts, config defaults
```

The image references a step runs are recorded by digest in the signed release record.

An implementation may read environment variables (#906) such as `{{ environment.variables.CPU_PARTITION }}`. It lists the ones it needs, `requires_environment_variables: [CPU_PARTITION, GPU_TYPE]`, so resolution can drop it for an environment that does not define them, and report why.

Steps that ship beside an environment (today the five in the `skypilot-lsf` template) are not channel content. They keep resolving as that environment’s own copies through `base_uris`. They are LSF steps, and LSF is being retired (#741), so this proposal does not move them.

### Channel

A channel is a signed index in a git repository. The author names the step; the channel definition assigns its namespace, the channel name. A channel aggregates several git repositories, and a repository belongs to one channel. A non-authoritative copy of a channel’s index may sit at a repository root; verification follows the signature, not the location.

```yaml
# channel.yaml, at the channel repository's root
channel: acme
repositories:
  - uri: https://github.com/acme/eval-steps.git
    signer: <public key fingerprint that signs this repo's step releases>
    records: <URI of the step release records location>   # optional
    steps:
      eval/score:
        versions: ["2.3.0", "2.4.1"]     # exact list, or
      eval/judge:
        range: ">=1.2,<2"                # a range; one of the two
        withdrawn: ["1.3.0"]             # optional
```

- `channel` is the channel name, the namespace of every step the channel distributes. It matches `[a-z0-9][a-z0-9-]*`.
- Each entry under `repositories` holds the repository `uri`; the `signer`, a fingerprint (64 lowercase hex characters) of the public key that signs that repository’s step release records; an optional `records` URI, of the `https`, `http`, `ssh` or `file` schemes, where the release records live (the server fetches it through the matching `git+` transport, with plain-HTTP git loopback-only; when it is absent, the records are read from the repository itself, each version’s record as `<step>/<version>.json` with its `.sig` next to it); and the `steps` distributed from that repository.
- Each step entry holds either `versions`, an exact list, or `range`, and exactly one of the two. A range is comma-separated clauses, each one of `>=`, `>`, `<=`, `<`, `==` followed by a version of one to three numeric parts; a partial version is padded with zeros, so `<2` is `<2.0.0`.
- `withdrawn` lists versions that are listed or in range but not distributed. A withdrawn version is never distributed.
- The index refuses a duplicate repository URI within the channel, and refuses a step distributed from two repositories of the same channel.

The channel repository carries its public keys as `keys/<fingerprint>.pem`: the keys allowed to sign the `channel.yaml` itself, and every repository’s step release signer named by the index. The signature covers the canonical JSON form of the parsed index, so a reformatted `channel.yaml` that parses to the same index still verifies; it is written to `channel.yaml.sig` next to the index. `gb channel check`, `gb channel sign` and `gb channel verify` run without a gbserver; they are what a channel maintainer runs. A channel maintainer is independent of any deployed system, so one channel can serve many deployments.

### Recipes

A recipe names the channel steps it uses in its `recipe.yaml` `steps:` mapping, keyed by reference, each with the version range its resolution must satisfy. Recipes always qualify step names with the channel, except for the project channel. A recipe lives in any git repo: a team’s space repo, a project repo, or a repo of recipes. Private recipe repos are allowed, fetched with space credentials. Recipes stay unsigned in the MVP; recipe signing is follow-up work.

```yaml
# recipe.yaml
name: eval-smoke
steps:
  acme:eval/score@2: ">=2.3"
```

Resolution picks a release for each reference. A lock file records that choice so a later run reuses it. It is a `<recipe-name>.lock.yaml` written next to the recipe:

```yaml
version: 1
steps:
  acme:eval/score@2: {version: 2.4.1, commit: <sha>, content_hash: <hash>, repository: <uri>}
```

The `version` key is the lock file format version, currently `1`. Each entry pins the release’s `version` (its major equals the major of the reference it is locked for), the git `commit`, the `content_hash` of the step tree, and the `repository` the release was resolved from. Entries with the same content always serialise to the same bytes.

`gb recipe lock <recipe-dir> --space SPACE` writes and updates the lock: it asks the server to resolve every reference the recipe’s `steps:` names, through the channels that space subscribes to and narrowed by each requirement. The endpoint it calls is read-only and needs a member or an admin of the space. With `--check` nothing is written and the exit code is 1 when the lock file would change.

When a build of the recipe runs, each `space://steps/<channel>:<step>@<major>` reference resolves through the channel pool with the recipe’s requirement, and a lock entry for the reference pins the release exactly. The locked version must still be one the channel offers the space, its content hash must still match the release record, and the entry must satisfy the recipe’s range, or the build fails asking for a lock update. The recipe and its lock file travel with the build archive; a restart of the build serves the lock copy the server stored on the first run, never one read from the archive again.

`gb build lineage` prints a channel step’s record:

```
eval/score@2: resolution=channel channel=acme version=2.4.1 commit=<sha> content_hash=deadbeef verified=True locked=True
```

### Space binding

A space subscribes to accepted channels with a `channels:` list in its `space.yaml`:

```yaml
channels:                           # a space.yaml
  - name: acme
    priority: 10
    schedule: "@daily"
    narrow:
      steps: [train, evaluate]
      caps:
        train: "<3"
```

Each subscription names an accepted channel and may hold:

- `priority`: an integer, unique among the space’s subscriptions.
- `schedule`: when the channel is refreshed for the space. Without a cron library only the `@hourly`, `@daily` and `@weekly` names are understood; any other schedule is refused. A subscription without a schedule is always due.
- `narrow`: what the space takes from the channel. `steps` lists the step names subscribed to; `caps` maps a step to a version range cap, and a resolution above the cap is refused, whatever the gate admitted. Without `narrow` the subscription takes the whole channel.

```shell
gb space channels update SPACE_NAME [NAME]
```

Moves the space’s subscriptions to the server’s cached indexes. No channel is refreshed by the update: a space only moves to an index a server refresh (an admin’s `gb channel refresh`, or the schedule’s) already verified, so a space admin cannot trigger the deployment-wide gate. With `NAME`, only that channel is updated, and only when the space’s `space.yaml` subscribes to it; without it, every subscription whose schedule is due. The command needs an admin of the space or a super-admin. The space records the accepted index commit and the time of the update for each channel.

### Versioning and releases

A step is released on its own, from a repository that may hold many steps. The version is the author’s, set in the definition with the change; the release is one commit plus the step’s content hash, signed.

|  | Step version | Channel index |
| --- | --- | --- |
| Example | `eval/unitxt` 2.3.0, tag `eval/unitxt/v2.3.0` | channel `acme`, index at commit `<sha>` |
| Declared in | the step’s `definition.yaml` (`version:`) | `channel.yaml` |
| Set by | the author, with the change | the channel maintainer |
| Checked by | the release tooling: the bump must cover what the contract diff requires | the server at refresh: signature, keys, conflicts |
| Changes when | a release is cut | the channel maintainer publishes a new index |
| Pinned by | the lock file (version, commit, content hash) | the system (accepted keys and gate), the space (accepted index commit) |
| Promises | no breaking change within a major | every listed version is signed and verified |

**A release is a commit plus a signed record, identified by a tag.**

1. The author sets the new `version` in the definition and merges the change.
2. `gb step release REPO_ROOT STEP_DIR --key KEY --out OUT` runs the same checks as `gb step check`, then builds and signs the step release record at the HEAD commit: step name, version, source URI, commit, step directory, content hash (`sha256` over the step tree, shared files included) and the image references by digest the step runs. The record is signed as canonical JSON with the repository’s signing key (a PEM private key, ECDSA P-256 in PKCS#8 form) and written to `<out>/<step>/<version>.json` with its `.sig` next to it. The command also creates the local annotated tag `<step>/v<version>`. Nothing is pushed.
3. `gb step check REPO_ROOT STEP_DIR` runs the same checks without signing: it loads the definition, requires its version, finds the highest previous release tag of the step in the local repository, checks the required bump, and checks that the release tag does not exist yet. It runs without a gbserver.

The command refuses a working tree that is dirty for the step directory or any of the step’s declared shared files, because the record names the HEAD commit but hashes the tree as it stands. `--source` overrides the recorded source URI; it defaults to the `origin` remote and is stored in canonical form in the signed record.

The release workflow can also publish the record, its signature and the step tree to the distributions the channel definition lists for the repository, as a Python package and as an OCI artifact, for servers that reach only internal mirrors (see [Restricted networks](#restricted-networks)).

**Why a tag is safe here.** A tag can be moved or deleted, and a repository’s tag namespace is shared with everything else the repo releases. Here the tag is a label: the signed record names the commit, the refresh checks the tree at that commit against the record’s content hash, and a `range:` entry is resolved to a version list once, at refresh, so a tag pushed or moved after the channel published its index changes nothing until the channel publishes a new one. A moved tag cannot change what a build runs.

**Bump checks.** The tooling diffs the contract with the previous release of the same step and classifies the change:

- a breaking contract change requires a **major** bump;
- a compatible addition requires a **minor** bump;
- anything else, including no change or a behaviour change with an unchanged contract, is a **patch** bump;
- a change of the step’s `major` number is itself a major bump.

The new version must be higher than the previous release, and its bump must not be lower than the contract requires. A higher bump than required is allowed.

**Choosing a version.** A version is available to a build when the channel offers it, the system admitted it and the space’s narrowing permits it. The channel offers the versions its index lists; a `range:` entry is resolved to a version list once, at refresh, and pinned beside that index commit’s cached tree. The system admits what the gate passed. The space narrows by subscribed steps and caps. A recipe requirement picks the newest satisfying version; the lock file overrides once written. A missing version fails at validation with a clear error naming the step, the requirement, what is offered, and which channel to update.

**Incompatible changes sit on the next major.** A breaking change is a major bump: a new version line of the same step in the same repo, distributed beside the old. A build that names `@1` keeps major 1 for as long as the channel offers it, and an old major can keep receiving patch releases. A version the channel stops distributing, or a system admin stops trusting, is withdrawn (see [Withdrawal](#withdrawal)).

### Developing without a release

Releases exist so that a step shared across teams changes only when its consumers decide. While someone is writing or changing steps, that control gets in the way: a release for every edit would make each change slow, and a change across many steps slower still. The `step_sources` policy decides where a build’s steps may come from, and on development servers it admits unreleased work.

- `channels-only`: a step URI must be a channel reference (`space://steps/<channel>:<step>@<major>`, the default `gb` channel included) or a builtin step (the `command` step, the default gbstep). Anything else, the space’s own steps, a `file://` path, a direct git URI, is refused at build validation, with an error naming the URI and the policy.
- `any`: no restriction beyond the other settings.

The server sets the policy with the `step_sources` deployment setting (env `GBSERVER_STEP_SOURCES`). Left unset, the default follows the deployment: `any` on a development, standalone or local deployment, `channels-only` otherwise, on a shared or production server. A space may narrow the policy with a `step_sources: channels-only` setting in its `space.yaml`; a space setting `any` under a `channels-only` system is refused when the space is loaded, with an error naming the policy. Every step’s lineage records the policy that was in force when it resolved. Production deployments should use `channels-only`.

**Edit and run.** On a development server a build names a step by a `file://` path, or by a direct git URI, which is a supported development path, allowed only under `any` and required to carry a commit pin, for example `git+https://github.com/me/my-steps@<commit>#steps/eval/my-eval`. The CLI sends a local tree in the build archive, as for today’s `file:` steps.

**Try a step in a recipe.** `gb build start --recipe <recipe> --with-step eval/unitxt=./steps/eval/unitxt` replaces one or more of the recipe’s steps for that build only, with a working tree or a branch. The recipe file and its lock file do not change, and nothing is released.

**Promote when ready.** The same changes then go through one pull request, one `gb step release` per step and one channel index update, however many steps they touch. `gb recipe lock` refreshes the locks, and a space admin moves the space with `gb space channels update`.

**Kept apart from prod.** Unreleased steps run only under `any`, so a shared or production server refuses them at validation. Lineage records the policy that was in force, so results from unreleased steps can be told apart from results on admitted releases.

### Contract changes: capture, check, convey, break

The contract carries the change, because the version and the contract travel together in the definition. Today the contract carries little. `steps/eval/unitxt/skypilot/step-template.yaml` lists config defaults only (`limit: 0`, `batch_size: 1`), so types are implied and nothing is described. Inputs and outputs have types and a required or optional flag. The definition replaces this with a JSON Schema for config, with a type, a default and a description per field, plus typed inputs and outputs.

**Capture.** The API change is the diff of `definition.yaml` in the PR. The release tooling classifies the contract diff, for example “adds optional config field `limit` (integer, default 10)”, as additive, breaking or behaviour-only, and the PR title, a conventional commit as this repo already uses, goes into the release notes. There is no changelog file.

**Check.** The tooling compares the definition at the release with the one in the previous release of the same step, by rules in the style of `buf breaking` for protobuf and `oasdiff` for OpenAPI:

| Change | Class | Required bump |
| --- | --- | --- |
| New optional config field with a default; new optional input; new output; new enum value; wider type (integer to number); looser bound; new or changed description | Additive | minor |
| Removed or renamed field, input or output; optional made required; new required field without a default; narrower type or bound; removed enum value; output type change | Breaking | major |
| Changed default value; implementation, script or image change with an unchanged contract | Behaviour change | patch, needs a reviewer to approve and a line in the PR title |
| Change of the step’s `major` number | Breaking | major |

A schema diff cannot see behaviour inside an implementation, such as a different layout inside the `results` dataset. Build tests catch some of it. A definition may also give a schema for the files inside an output, for example `results.json`, and the tooling then checks that schema like the config schema.

**Convey.** Release notes are generated per step from the contract diffs since the previous release: added, deprecated, removed and behaviour changes, each with its PR. Validation uses the same data, computed from release history and not written by the author: a build that sets a field a step’s offered versions do not carry fails with an error naming the step, the requirement, what is offered and which channel to update, so the build author learns what to move without asking anyone.

**Breaking changes.**

1. The release tooling refuses a bump lower than the contract requires, so a breaking diff cannot ship as a minor or a patch.
2. A new major is a new version line of the same step in the same repo, with the definition’s `major` raised to match; the channel may distribute both.
3. A build names a major with `@2`. A recipe’s reference carries the major it was written for, and `gb build generate` (#825) writes the major into the builds it generates.
4. A new major changes no recipe: the requirement and the lock keep their major until the author updates them.
5. An old major keeps receiving patches for as long as the channel offers it. A version no longer distributed is withdrawn.

### Resolution

For `space://steps/<channel>:<step>[@<major>]` on target environment `E` in space `S`:

1. If the build comes from a recipe with a lock entry for the reference, use the locked release: the locked version must still be one the channel offers the space, its content hash must still match the release record, and the entry must satisfy the recipe’s range. Otherwise the build fails asking for a lock update.
2. Otherwise collect the versions available to the reference: what the channel offers at the index commit the space accepted, intersected with what the system admitted, intersected with the space’s narrowing (subscribed steps, caps).
3. If a recipe requirement names the reference, keep the versions that satisfy it and take the newest.
4. None left: fail at validation naming the step, the requirement, what is offered, and which channel to update.
5. Among that version’s implementations, keep those whose `environments` admit `E`’s class and subtype and whose required environment variables `E` defines.
6. One left: use it. None: fail with the definition, `E`, and the implementations that exist. More than one: fail with the list, as `Ambiguous space uri` does today.
7. Validate the build’s config, inputs and outputs against the definition before any launch.
8. Record the channel, version, commit, content hash, that it verified, whether a lock entry pinned it, and the `step_sources` policy in force, in the build’s metadata and lineage.

A reference without a channel name resolves from the `gb` project channel. The builtin steps resolve as today. Resolution reads only the server’s cached, verified trees: it never contacts a git host, an OCI registry or a package index.

### Accepting, caching and the admission gate

A deployment lists the channels it accepts in the `accepted_channels:` server setting (part of the deployment settings):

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

Each entry holds a `name`, a `uri`, a `keys` list of at least one public key fingerprint allowed to sign the channel’s `channel.yaml`, and a `gate`. Channel names and URIs are unique across the setting. The reserved name `gb` may only be configured for the project channel. A system refuses to accept a channel that lists a repository or namespace already owned by an accepted channel. Accepting a channel without a pinned signer key is allowed on development servers only, with a warning. The setting is the allowlist: a system takes no channel, and so no step, that an admin has not accepted.

**The gate.** The gate decides how a new step version of the channel is admitted on refresh. Its four rules:

1. `auto_admit` is a version range. A version inside the range is admitted automatically, subject to the other rules. Without a range, every new version waits for an approval or is rejected.
2. `hold_majors` (default true) holds back a version whose major is greater than every major already admitted. With nothing admitted yet, the baseline is the major of the range’s lower bound, so a channel cannot be initialised at an arbitrary high major.
3. `checks` names required checks. A version the range admits but whose gate names checks is pending until the checks pass. The checks are a stub registry for now; scanning happens upstream, and the plan is to attach scan evidence to release records as signed referrers.
4. `manual_approval` (default false) decides what happens to a version the range does not admit, or that `hold_majors` holds back: with it set the version waits for an approval, without it the version is rejected.

The rules combine: a version is admitted only when the range admits it, no rule holds it back, and no check is pending.

**Refresh.** `gb channel refresh NAME` (admin) refreshes the server’s cache of the channel. The refresh fetches the channel repository’s tip, verifies its `channel.yaml` against the accepted key fingerprints, checks that the index names the channel, and checks the index against every other accepted channel’s cached index. A repository URI or channel name claimed by two accepted channels is refused. Only then is the index recorded and every new step version run through the gate.

Each new version is verified against its step release record first: the record is fetched from the repository’s records location, verified with the repository’s signer key, and checked against the step repository’s tree at the commit the record names. A version whose record cannot be fetched or verified is left out and retried on the next refresh. A version already in the admission state keeps its state, so a pending version stays pending until approved. Any failure before the index is recorded keeps the previous cached index, admission state and commit. The verified step trees land in the shared step store, where step resolution finds them.

A `range:` step entry is resolved to a version list once, at the refresh of the index commit it belongs to: the list is pinned beside that commit’s cached index tree (`offered.json`) and a later refresh of the same commit keeps it, so a tag pushed after the channel published the index changes nothing until the channel publishes a new one. A space’s step resolution reads the pinned list of the index commit the space accepted and never contacts the step repository to list tags.

**States and commands.** A version ends in one of four states: `admitted`, `pending`, `rejected` or `withdrawn`.

- `gb channel approve NAME STEP VERSION` (admin) approves a pending or rejected version, moving it to `admitted`.
- `gb channel withdraw NAME STEP VERSION --reason REASON` (admin) withdraws a version, recording the reason (see [Withdrawal](#withdrawal)).
- `gb channel status NAME` (admin) prints the channel’s cached index commit and every step version with its state.

These commands call the server’s admin REST API and need a super-admin token.

**Cache.** The cache is keyed by the commit each record names and shared across spaces; a commit cannot change, so a stored tree never needs fetching again. The refresh fills it, so the first build after a space subscribes does not wait for a clone. The system cache of accepted channel indexes and step sources is also the air-gap mirror. Vetting may also happen upstream, in a mirror or a cache; the server keeps its own rules, so what it admitted appears in lineage. Every refresh rechecks admitted versions against the current trusted keys: a version whose signer is no longer trusted moves to held and is reported.

### Withdrawal

A withdrawn version is marked, in the channel’s index (`withdrawn:`) or by a system admin with `gb channel withdraw`, which requires the version spelled canonically (`1.2.3`, not `01.2.3`): a withdrawal that would silently miss its version is refused. The command records a reason and lists the builds that used the version, by content hash, through a lineage search.

New resolutions skip a withdrawn version. A locked build that would use it fails, naming the withdrawal, so withdrawal blocks new builds and restarts. Lineage and the cache keep it: stored lineage never changes, and commands that show lineage may decorate it with the current withdrawal state, off by default, so the lineage of past builds can show the version as withdrawn. A withdrawn version never comes back: approval of a withdrawn version is refused.

### Signing and verification

Keyed signing comes first.

- **What is signed.** The step release record (name, version, source URI, commit, step directory, content hash, image digests) and the channel index. The step files are not changed: signatures stored inside the files break when a tool rewrites them. The signature covers the canonical JSON form of the record or the parsed index, so a reformatted file that parses the same still verifies.
- **Who signs.** The step author, or their release workflow, with the repository’s signer key, a PEM private key, ECDSA P-256 in PKCS#8 form (`gb step release --key`, `gb channel sign --key`). The channel maintainers sign the index with a channel key. The channel repository publishes the matching public keys as `keys/<fingerprint>.pem`. Keys never travel through workflows triggered by a pull request.
- **Verification.** At refresh and update time, never at build time. The server verifies the channel index against the accepted key fingerprints, each new version’s record against the repository’s signer key, and the step tree against the record’s commit and content hash. A channel listing attests distribution only; signed check results in the index are future exploration.
- **When a key changes.** Every refresh rechecks admitted versions against the current trusted keys; a version whose signer is no longer trusted moves to held and is reported.
- **The project channel.** The `gb` channel signs with a keyed signer. Sigstore keyless signing is follow-up work, and secret management for signing keys is pluggable.
- **Lineage.** A build records that each step verified, next to channel, version, commit and content hash.

### The gb project channel

The name `gb` is reserved for the project channel, and may only be configured for it. It distributes this repo’s steps: `steps/` is the repository its index lists, released per step. A reference without a channel name, `space://steps/eval/unitxt`, resolves from `gb`, so builds written today keep their meaning. A recipe may name the project channel’s steps without a qualifier (`eval/unitxt@1: ">=1.2"`) or with it. The `gb` channel is accepted like any other channel, with pinned keys and a gate; under `step_sources: channels-only` it is included in what a channel reference may name, next to the builtins. A space subscribes to it as to any other channel, and may narrow what it takes from it. Which steps it distributes is open: only `hello` and the steps that quick starts and build tests use, or all of `steps/`. The answer sets how many releases the channel carries and how large its index grows.

### Sharing and discovery

Publishing is a signed release from a repo the author owns, listed by a signed channel index. Finding, checking and trusting what others published works as follows.

- **Author tooling.** `gb step init` and `gb channel init` (see [Scaffolding](#scaffolding)). The release commands run without a gbserver, so a release workflow in the step repository’s CI can run them.
- **Discovery.** A channel repository is the finding surface: its README, its signed index and its published keys. A team finds steps by finding the channel. `gb channel status` shows what a system holds, every step version with its state, and validation errors name what is offered and which channel to update, which is the discovery a build author needs.
- **Describe before running.** The definition’s contract (config schema, inputs, outputs), the implementations’ declared environments and required environment variables, and the release record’s image digests all sit in the channel’s content, and validation checks them before anything launches.
- **Attestation.** A channel listing attests distribution only. Signed check results in the index are future exploration. Scans happen upstream in the MVP; the plan is to attach scan evidence to release records as signed referrers.
- **Feedback to authors.** Lineage records channel, version, commit and content hash for each build, so an author can be told which revision a failing build ran, and `gb channel withdraw` can list the builds that used a version.

### Scaffolding

**`gb step init`** writes a bash step stub that passes `gb step check`: a definition with a name, major and version, one bash implementation with the launch contract, and space for config defaults. It can also write a GitHub Actions release workflow that runs the check and the release. The create-step skill uses it. Other environments are future scope.

**`gb channel init NAME [--dir DIR]`** initialises the channel `NAME`’s repository at `DIR` (default: the current directory). It refuses to overwrite an existing `channel.yaml`, then writes:

- `channel.yaml`: the index skeleton, the channel name and an empty `repositories` list, carrying the signing key’s fingerprint in a comment. It parses with `gb channel check` as it stands.
- `.keys/NAME.pem`: a freshly generated ECDSA P-256 private signing key, mode `0600`. A `.gitignore` excluding `.keys/` is written or extended, so the private key is never committed.
- `keys/<fingerprint>.pem`: the matching public key, published with the index as every channel repository does.
- `README.md`: a skeleton explaining how to add a repository and release a step.

Both commands run without a gbserver; they are what a step author and a channel maintainer start from.

## Activities, connectivity and access

Channels move work between authoring, release, distribution, admission, subscription and run time, and change who does it and with which tool. “Today” refers to upstream `main` at `1a1517c8` (2026-12-11).

### Activities by persona, tool and stage

| Stage | Activity | Today: who, tool, where | With channels: who, tool, where |
| --- | --- | --- | --- |
| Author | Write a step | Step author; the `steps/` framework and `make` targets, in granite.build | Step author; `gb step init`, in any step repository |
| Author | Check a step’s config, inputs and outputs | `step-template.yaml` has config defaults and typed inputs and outputs; no schema for config | `gb step check` on every release: the contract diff and the required bump. Editors can complete `config:` from the JSON Schema |
| Author | Test a step on clusters | granite.build maintainers; build tests in this repo’s CI, with its cluster credentials. Downstream repos use the #864 runner | The step repository’s CI, with its own cluster credentials; only the steps whose content hash changed |
| Release | Publish a step | Maintainer runs `make publish-step` and merges the copy into `configurations/assets`; prod reads it through `gbspace-public` | Author runs `gb step release`, which checks the bump, signs the record and tags the commit; the channel lists the version |
| Distribute | List and sign a channel | Not modelled | Channel maintainer; `channel.yaml`, `gb channel sign`, published with the channel’s public keys |
| Admit | Accept a channel | Not modelled: any repo the space repo lists in `base_uris` | System admin; `accepted_channels` in deployment settings, with pinned keys and a gate |
| Admit | Refresh and gate | Not modelled | System admin; `gb channel refresh`, `approve`, `withdraw`, `status`, with a super-admin token |
| Subscribe | Add a channel to a space | Space repo writer edits `base_uris` in `space.yaml` | Space admin; `channels:` in `space.yaml`, with priority, schedule and narrowing |
| Subscribe | Take newer versions | Implicit: the next space load gets the branch head of each git `base_uris` entry | `gb space channels update` moves the space to the server’s verified index when a space admin runs it; a subscription’s schedule picks which subscriptions it moves |
| Subscribe | Use a shared recipe | User runs a recipe by path from a clone of its repo. It uses whichever steps the space resolves at that time | A recipe lives in any git repo, fetched with space credentials when private; a build from it resolves each reference through the space’s subscriptions and runs the releases the lock file pins |
| Subscribe | Bring a step for one build | Space member puts the step directory beside `build.yaml`. The CLI sends it in the build archive, and a relative `file:` `step_uri` resolves inside it. Only that build sees the step | The same, where the `step_sources` policy admits it. The step is not shared with the space, and has no version or signature; a step shared with a space is released and distributed through a channel |
| Discover | Find and inspect steps | User; `gb step list` reads the space and assets repos from GitHub on the client, with the user’s GitHub token | User; the channel repositories and their indexes, and `gb channel status`; validation errors name what is offered |
| Validate | Fetch step files | Server and build runner, on every space load: clone or pull each git `base_uris` entry with the service token, then the build’s token (a user secret overrides a space secret); or unpack a #698 snapshot | Server, at refresh: the channel repository, its step repositories and their records locations, with the service token. Validation and builds read the cached, verified trees |
| Validate | Check a build | Server, at `gb build validate` and build start: the step URI exists | Server: resolves the reference from cached verified trees, picks the implementation, checks config, inputs and outputs against the definition, and applies `step_sources` |
| Run | Run a step | Build runner renders the step (sandboxed Jinja), copies its files to the cluster, and the cluster pulls the image | Unchanged. The image is referenced by the digest in the release record |
| Run | Record what ran | Build keeps `step_uri` and a copy of the step in its workspace | Also channel, version, commit, content hash, verified, locked, and the policy in force; `gb build lineage` prints it |
| Operate | Respond to a vulnerable step | No mechanism; spaces get the fix when their `base_uris` branch moves | System admin withdraws the version, which blocks new builds and restarts and lists past builds; the author ships a patch release; the gate admits it |

The largest shifts: config checking moves from run time to authoring and validation; fetching moves from every space load to refresh time; choosing a step version moves from implicit (branch head) to an explicit, gated and narrowed resolution; trust moves from whatever the space chain holds to keys the system pinned; and discovery moves from the client reading GitHub with the user’s token to the channel repositories and the server.

### Connectivity

![Channel content moves at release and refresh time; builds read the stored copy](diagrams/05-connectivity.svg)

<details><summary>Mermaid source</summary>

```mermaid
---
title: Channel content moves at release and refresh time; builds read the stored copy
---
flowchart TB
  key["<b>Signing key</b><br/>ECDSA key per repository<br/>Sigstore is follow-up work"]
  ci["<b>Step repository CI</b><br/>build tests on its clusters<br/>gb step release, record"]
  chan["<b>Channel repository</b><br/>signed channel.yaml, keys<br/>also on OCI and PyPI"]
  reg["<b>Container registries</b><br/>step images<br/>referenced by digest"]
  git["<b>Git hosts</b><br/>step and channel repos<br/>release records"]
  cl["<b>Clusters</b><br/>run step scripts<br/>no git access needed"]
  srv["<b>gbserver, build runner</b><br/>refresh: fetch, verify<br/>gate, store verified trees<br/>validate, launch builds"]
  cli["<b>CLI (users)</b><br/>gb channel, gb recipe<br/>lock, gb build"]
  ci -. sign .-> key
  ci -. list .-> chan
  ci -- "push images" --> reg
  ci -- "push record" --> git
  srv -- "fetch at refresh" --> git
  srv -. "read signed index" .-> chan
  cli -- API --> srv
  srv -- "step files" --> cl
  cl -- "pull images" --> reg
  classDef main fill:#e5edff,stroke:#0f62fe,stroke-width:2px
  class srv main
```

</details>

Signing key · ECDSA key per repository · Sigstore is follow-up work\
Step repository CI · build tests on its clusters · gb step release, record\
Channel repository · signed channel.yaml, keys · also on OCI and PyPI\
Container registries · step images · referenced by digest\
Git hosts · step and channel repos · release records\
Clusters · run step scripts · no git access needed\
gbserver, build runner · refresh: fetch, verify · gate, store verified trees · validate, launch builds\
CLI (users) · gb channel, gb recipe · lock, gb build\
sign\
list\
push record\
push images\
fetch at refresh\
read signed index\
API\
step files\
pull images\
new connection · exists today; the git fetch moves from every space load to refresh time

| From | To | Today | With channels | When |
| --- | --- | --- | --- | --- |
| CLI | gbserver | Builds, validation, spaces | Also `gb channel refresh`, `approve`, `withdraw`, `status`, `gb space channels update`, `gb recipe lock`, `gb build lineage` | User or admin action |
| CLI | Git hosts | `gb step list` reads repos with the user’s GitHub token | Not needed for resolution; `gb step check` and `gb step release` run on a local clone | Release time |
| gbserver | Git hosts | Each space load clones the space repo and every git `base_uris` entry | The space repo as today. The channel repository, its step repositories and their records locations, only when a refresh runs; direct git step references at validation, on development servers where the `step_sources` policy is `any`; on a restricted network, the mirrors and distributions the admin configured | Refresh time; validation for direct references |
| gbserver | OCI registries, package indexes | None | The distributions a channel’s definition lists, tried in order, every copy verified against the signed record and content hash | Refresh time |
| gbserver | Signing service | None | None: verification is offline, against the public keys pinned in `accepted_channels` | None |
| Step CI | Clusters | granite.build CI only | Every step repository that runs build tests, on the clusters it chooses | Each PR |
| Step CI | Signing service | None | None in the MVP: the release workflow signs with the repository’s key (`gb step release --key`). Sigstore keyless signing, which would call an OIDC issuer, Fulcio and Rekor, is follow-up work | Each release |
| Step CI | Registries | Pushes step images | Unchanged; digests go into the release record | Each release |
| Clusters | Registries | Pull step images | Unchanged for the project’s steps, by digest. A channel’s images may sit on other registries, which the cluster has to reach and may need pull secrets for | Each run |
| Clusters | Git hosts | None for step files: the build runner copies them | None | None |

### Restricted networks

Many organisations do not let servers reach public git hosts or registries. Software from outside comes in through internal mirrors, where a security team scans and approves it before anything inside can use it. Which mirrors an organisation runs, and which it trusts, differs from one organisation to the next.

A release is a signed record of one commit and the step’s content hash. The signature covers the content, not the location, so the server verifies a release the same way whichever distribution the tree came through. Steps and channels are authored in git; releases may be published to several places. The channel definition lists distributions per repository, and system admins may add mirror rules for air-gapped sites. The server tries the locations in order and verifies every copy against the signed record and the content hash, so location does not change what verifies. The signed channel index is publishable to git, OCI and PyPI; a system may accept a channel at any of them. The system cache of accepted indexes and step sources is also the air-gap mirror: a site can fill it from a mirror or an upstream cache, and the server still runs its own checks, so what it admitted appears in lineage.

**Distributions.** The server supports three besides git itself:

| Distribution | How a release gets there | How it is vetted |
| --- | --- | --- |
| Internal git mirror | A sync job mirrors the public step repository, or the channel repository, to an internal git host | The security team reviews the diff since the last approved release and merges the release commit into the mirror’s approved branch |
| Python package | The release workflow builds a package per release, holding the step tree, the release record and the signature, and publishes it to PyPI or a private index | The organisation’s PyPI proxy (Artifactory, Nexus, devpi) scans it and admits approved versions |
| OCI artifact | The release workflow pushes the same content to a registry as an OCI artifact tagged with the version, with the signature attached | The release and its images are copied into an incoming repository of the internal registry, scanned, and promoted to an approved one |

**Python packages.** PyPI never lets a file be replaced once it has been uploaded, so a package version keeps its content. The server downloads the package and unpacks it into its store; it never installs it, so no code from the package runs on the server. Many security teams already vet PyPI packages. The package carries no images, so step images go through the organisation’s registry intake as they do today.

**OCI artifacts.** One layer holds the step tree and another the release record, and the signature is attached to the artifact. A machine that can reach both sides copies a release and every image its record lists with standard copy tools (`oras cp`, `crane copy`, `skopeo copy`), which keep digests. This is the one distribution that brings step content and images in together.

Every distribution carries the same record bytes, so an upstream vetting of the record’s hash holds whichever source the record came from.

Other projects keep the signed record next to the artifact, outside the source repo:

- Helm: a `.prov` file, a PGP-clearsigned copy of `Chart.yaml` with SHA-256 checksums of the chart archive, served at the chart’s URL with `.prov` appended ([Helm provenance](https://helm.sh/docs/topics/provenance/)).
- Debian: the archive’s signed `Release` file lists the hashes of the package indexes, which list the hash of each package.
- Tekton trusted resources: the signature sits in a `tekton.dev/signature` annotation on each Task or Pipeline and is checked against VerificationPolicy resources, for resources fetched from git, an OCI registry or Artifact Hub ([Tekton docs](https://tekton.dev/docs/pipelines/trusted-resources/)). Each resource is signed on its own, so nothing ties the steps of one release together, and the signature breaks when a tool rewrites the file. This design keeps a separate record for both reasons.
- Sigstore Rekor: the `dsse` entry type stores the hash of the payload and the signatures, not the payload ([Rekor types](https://github.com/sigstore/rekor/blob/main/types.md)), which is why the record needs a distribution of its own.

**Mirror rules.** A mirror rule in server config sends a public URI to an internal location, for example `git+https://github.com/acme/eval-steps` to `git+https://git.internal/mirrors/acme/eval-steps`, or to the package distribution that carries it. The channel repository is mirrored like any git repo, and the mirror rules point the server at the copy. A recipe repo is mirrored like any git repo too, and the references it names resolve through the space’s subscriptions, so a recipe written against public channels runs unchanged on a restricted server once its locked releases are admitted.

The distribution backends are ported into the MVP as phase CH-6, from the earlier distribution code; the public-registry refusal stays. Production reachability, for git, OCI and PyPI from the production server, is agreed with the CISO, not tested by us.

Vetting may also happen upstream, in a mirror or a cache, before content reaches the server. An approval means “admitted on this system”, not a content review; a separate security role may come later.

**Images.** The release record lists image references by digest, so a cluster runtime configured with a registry mirror (containerd and CRI-O both support one) pulls the same image from the internal registry. Environment types where something other than the cluster runtime pulls the image may have no such setting (see [Risks and open questions](#risks-and-open-questions)).

**Distributions not chosen.** An archive in a generic artifact repository works with any artifact store, but there is no standard way to copy a release together with its signature, which the Python package and the OCI artifact both provide. Keeping a vetted copy of each release in the space repo needs no new connection, but it brings back the per-space copies the system cache replaces. An egress proxy with a host allowlist needs no new process, but it lets releases in without review.

db-backed spaces (#698) exist so that builds run with no git access; serving step trees from the system cache at refresh time keeps that property for channel content.

### Authentication and authorization

- **Accepting a channel is a deployment change.** `accepted_channels` is a deployment setting; the people who can accept a channel, pin keys and set the gate are the system admins. The admin commands call the server’s admin REST API and need a super-admin token.
- **Subscribing is changing the space.** `channels:` lives in `space.yaml`, so the people who can subscribe or narrow are the space’s admins; `gb space channels update` needs an admin of the space or a super-admin. A space admin cannot trigger the deployment-wide gate: an update only moves to an index a refresh already verified. gbserver’s space roles (`admin`, member) keep their meaning: admins manage members, members run builds.
- **An approval means “admitted on this system”, not a content review.** The system admin owns the admission gate in the MVP. Withdrawal blocks new builds and restarts, and the lineage of past builds can show the version as withdrawn. A separate security role may come later.
- **A step for one build.** A member who wants a step for one build sends it in the build archive, as today, through a `file:` `step_uri` relative to `build.yaml`. That step is not shared with the space, and has no version or signature; the `step_sources` policy decides whether a server accepts it.
- **Fetches use system credentials, never user secrets.** Today a git `base_uris` fetch tries the service token for the host, then the build’s token, in which a user secret overrides a space secret, so two members can load different content for the same space. A refresh fetches the channel repository and the step repositories with the service token (`GBSERVER_GIT_TOKEN_<HOST>`) or none, never a user secret, and it runs at refresh time. Validation and builds read the stored trees and contact nothing, so every member of a space gets the same content. Private recipe repositories are fetched with space credentials.
- **Who can read a stored release.** Space endpoints check space membership (`has_space_access`), as other space endpoints do. Verified trees sit in the system’s shared store, available to the spaces whose subscriptions can name them.
- **Who can add trust.** Keys are pinned system-wide, in `accepted_channels`: a space admin cannot accept a channel or add a key, so a step from a repository whose signer the admin has not pinned resolves to nothing. Trust set per space is a possible later feature.
- **A signature is one control among several.** A signature says which key released which commit; it does not by itself make a step safe to run. What a server runs is limited by the channels and keys the admin accepted, the gate, the space’s narrowing, the `step_sources` policy, and withdrawal. At run time the build runner renders a step’s templates in a sandboxed Jinja environment, and outside standalone mode refuses `file_mounts` sources outside the step directory. The step’s scripts and images then run on the cluster with the access of the space’s environment, as steps do today.
- **Images.** A release record lists image digests, so a moved tag cannot change what runs. Clusters pull with the image pull secrets they use today (environment pull secrets, user pull secrets for Helm).
- **The channel index.** The index is signed by the channel maintainers and verified against the keys the admin pinned. A listing attests distribution only, and grants no trust by itself: the server runs a version only after the gate admitted it. Withdrawal changes nothing that a past build recorded; new builds skip a withdrawn version.
- **Signing keys.** Each step repository and each channel holds its own cluster, registry and signing keys; one repository’s credentials are not shared with another. The project channel signs with a keyed signer, and secret management for signing keys is pluggable. Keys never travel through workflows triggered by a pull request.
- **The CLI needs no git token for steps.** It uses its gbserver token for every channel, space and recipe command; `gb step check` and `gb step release` run on a local clone.

## What it removes, and the downstream case

| Today | After |
| --- | --- |
| `make publish-step` copies each framework step, its tests and fixtures | A per-step release: a version, a signed record and a path-prefixed tag |
| `check-published` and the drift unit test | Removed: there is one copy |
| Two test modes (local space, published copy) and `space_uri` rewriting | One mode: tests resolve the step from the repository |
| Variant chosen by where a file sits in the space tree | Variant chosen by the `environments` an implementation declares |
| Step version on a server = whatever its space chain holds | Per-step versions, admitted by the gate, narrowed by the space, recorded in lineage |
| No contract; config errors show up at launch | Config, inputs and outputs validated against the definition before launch |

**#864, #866 and granite.build.internal (downstream repos).** A team with a private cluster writes a space that subscribes to the `gb` channel and its own channel, with its own environment rendered from a parameter file. It runs the public fixtures with that space. The fixtures read site values as environment variables (#906), so they run unchanged and no downstream copy of `build.yaml` is needed. granite.build.internal would replace its `granite.build/` link with channel subscriptions, and a downstream step is released from the downstream repository into the team’s channel, so #866’s overridable `common.mk` roots and a second `publish-step` are not needed.

**#805 (site-file build tests).** `site-env/` stays a local, git-ignored render. The exclusions #805 adds to `publish-step` and the drift checks go away with the copy.

## Implementation plan

Seven phases are built in the MVP, on the `channels-mvp` branch; the framework steps and prod come next. Each phase leaves the repo working.

| Phase | Delivers | Done when | Status |
| --- | --- | --- | --- |
| CH-1. Step release and bump checks | The definition format with `version`; the contract-diff tool and the bump rules; `gb step check` and `gb step release`; the signed record format (canonical JSON, ECDSA P-256); path-prefixed annotated tags; the content hash over the step tree and declared shared files | A step in a scratch repo is checked, released and signed, and a bump lower than the contract requires is refused | Done in the MVP |
| CH-2. Accept, cache and gate, space subscriptions | The `channel.yaml` format with `gb channel check`, `sign` and `verify`; the `accepted_channels` setting; `gb channel refresh` (index verification, record verification, tree checks, conflict checks); the gate with its rules and the admission states; `gb channel approve`, `withdraw`, `status`; the range pinning (`offered.json`); space subscriptions (`channels:` in `space.yaml`, priority, schedule, narrowing) and `gb space channels update` | A dev system accepts a demo channel, refreshes it, gates a version, and a space subscribes, narrows and updates | Done in the MVP |
| CH-3. Resolution and lock file | The reference form `space://steps/<channel>:<step>@<major>` with the `gb` default; resolution as offered ∩ admitted ∩ narrowed, reading only cached trees; the missing-version error; the lock file format with its deterministic serialisation; the read-only resolve endpoint | A build in a subscribed space resolves a channel step, and a lock entry pins it across runs | Done in the MVP |
| CH-4. Recipes and lineage | `recipe.yaml` requirements; `gb recipe lock` with `--check`; recipe builds carrying the recipe and lock in the archive, restarts serving the stored lock; the lineage fields and `gb build lineage` | A recipe with two channel steps runs from a lock file, and lineage prints channel, version, commit, content hash, verified, locked | Done in the MVP |
| CH-5. Demo conversion and removal | The demo converts to channels: step releases, a signed channel index, acceptance, subscriptions, resolution from the cache; the earlier demo code is removed | The demo runs on channels alone, and the old demo code is gone | Done in the MVP |
| CH-6. Backends | OCI and PyPI distributions, ported from the earlier distribution code; the fixed naming rule for package distributions; mirror rules for air-gapped sites; the public-registry refusal stays | A system accepts a channel from an OCI distribution and from a package index, each copy verified against the same record | Done in the MVP |
| CH-7. Policy, scaffolding, withdrawal, recheck | The `step_sources` policy; a lock entry must satisfy the recipe’s range; `gb step init` and `gb channel init`; withdrawal listing past builds through a lineage search, and `gb build lineage --show-withdrawn`; the gate rechecking admitted versions against the current trusted keys on every refresh, and a pinned signer required outside development servers | A production server refuses a `file://` step, a withdrawal names the builds that used the version, and a version whose signer is no longer trusted is held | Done in the MVP |
| Next. Framework steps and prod | A definition with a version for each of the 35 framework steps and a drift unit test; selective CI by content hash; the framework steps released through the `gb` channel; prod switched to it, then the `configurations/assets` copies removed | Prod resolves the framework steps from the `gb` channel, and `make publish-step` is gone | Not started |

The Next phase helps today’s repo before any other channel exists: a definition with a version for each of the 35 framework steps, and a unit test that each implementation’s defaults, inputs and outputs match its definition, catch drift that today shows up only when a build runs on another environment. The content hash over the step tree and its declared shared files also lets the repo’s CI run build tests only for the steps whose hash changed, with results kept per (hash, environment class), so a step that did not change keeps its test results into the next release.

**Prod safety.** Prod keeps reading `configurations/assets` through `gbspace-public` until the framework steps are released through the `gb` channel and the copies are removed, so nothing it reads is removed before then. The move follows the order copy, switch, verify on STAGING, remove. No Makefile target that the SPS pipelines call is renamed.

**Agreed follow-ups, outside the MVP:**

- Recipe signing: recipes are signed like step releases. In the MVP they are unsigned.
- Sigstore keyless signing for the `gb` project channel. The MVP signs with keys.
- Scan evidence attached to release records as a signed referrer. In the MVP scanning happens upstream.
- Gate checks that run: a scanner or licence check whose result admits a version. In the MVP the `checks` rule names checks, and no check runs.
- Signed check results in the channel index, beyond the distribution a listing attests today.
- A security role beside the system admin for the admission gate.
- `gb step init` for environments other than bash.
- A public marketplace of channels and steps. The MVP serves teams inside one organisation; the design is prepared for the marketplace.

**Described in this design and not built in the MVP:**

- Image digests in the release record: the record format carries them, `gb step release` does not fill them.
- Scheduled updates: a subscription’s `schedule` decides which subscriptions `gb space channels update` moves, and the server does not run refreshes or updates on a schedule by itself.
- `--with-step`, to replace a recipe’s step for one build. On development servers a `file://` path or a pinned git URI runs unreleased steps.
- `requires_environment_variables`, so resolution drops an implementation whose environment lacks a variable. Without it, the step fails at launch.
- Release notes generated from contract diffs. The bump check uses the diff.
- Discovery beyond the channel repositories and `gb channel status`: `gb step list` and `gb step describe` do not read channels.

## Change scenarios

Three common changes, walked through the channels design. Each ships with one pull request and one release per step.

A step’s **content hash** covers its directory, the shared files it declares, and the digests of its images. In granite.build, shared runtime code reaches steps mostly through images: `steps/eval/src/core` (the `granite_evals` core) is built into 19 eval images, 11 GPU and 8 CPU. A content hash that covered only the step’s directory would miss a change there.

### Security patch to one or two steps

- **Contribute:** one PR per step, with the patch version in the definition.
- **Check:** the release tooling confirms a patch bump is allowed; the contract is unchanged. A fix that must remove an option is a contract break and needs a major bump, with the field removed in the definition and the release notes explaining why; builds that used the field fail validation with that message, before anything launches. Builds that name the old major keep it for as long as the channel offers it.
- **Release:** `gb step release` per step; each record names its own commit and content hash, and the release contains nothing else.
- **Distribute:** the channel lists the patch version, exactly or through a range it already carries.
- **Admit:** the gate admits it if the range covers it and no rule holds it back.
- **Adopt:** spaces take it on their next update, and take only the fix, because the release contains nothing else. A lock file keeps the old version until `gb recipe lock` runs, so a recipe author tests before moving.
- **Contain:** if the version is bad, the system admin withdraws it. New builds and restarts that would use it fail naming the withdrawal, and the builds that used it are listed by content hash.

### New feature in one step

- **Contribute:** one PR with a minor bump; the contract diff confirms the addition is compatible.
- **Adopt:** a recipe whose requirement covers the new version picks it up on the next unlocked resolution. A build that uses the new field on a space offered only older versions fails at validation naming the step, the requirement, what is offered and which channel to update, for example: unknown field `limit` in `eval/unitxt`; the requirement needs at least 2.3.0; the space offers up to 2.2.1; update the `acme` channel. The build author learns which version they need without asking anyone.
- **Try before release:** a development space names the step by a direct git URI with a commit pin, or `--with-step` for one build.

### Fix to a script shared across steps

Three kinds of shared code behave differently:

- **Built into images** (`steps/eval/src/core`): the fix rebuilds the images, so every step using them gets a new content hash.
- **Shared files a step reads** (`steps/eval/shared/output_dir.j2`): every step that declares the file gets a new content hash.
- **Build and test tooling** (`steps/common.mk`, `steps/scripts/render_step_template.py`): what runs on a cluster does not change, and neither do content hashes, unless the tooling’s output changes.

Every step whose content hash changes needs its own release: one PR may bump and release each affected step, and the channel distributes each. For a fix to `steps/eval/src/core` every eval step is affected, so the core’s unit tests run first and each affected step gets a smoke test before its release. The fix reaches a space when its subscription updates, and a lock file moves when its author runs `gb recipe lock`.

### What the scenarios add to the design

- **Content hash over declared inputs.** A step declares the shared files it reads. Its content hash covers its directory, those files and its image digests. CI derives the affected steps from it, and test results are kept per content hash.
- **Per-step patch releases that carry nothing else**, so a fix reaches consumers without unrelated changes. An old major keeps receiving patch releases for as long as the channel offers it, and withdrawal can stop a bad one on every system that admitted it.
- **Withdrawal that reaches locked builds**, keyed by version and listing the past builds that used it by content hash, so the affected spaces can be told.
- **Lock updates as an explicit, testable step**, so a recipe author moves a pin by running one command and reviewing its diff.
- **Release notes generated from contract diffs**, grouped as fixes, additions and new majors.

## Alternatives and prior art

**Why the step is the unit of versioning.** The first MVP of this proposal used versioned catalogues: a whole repository of steps released as one unit. A repository holding many steps changes too often for recipes to pin it: any step’s edit moved the release, so a consumer that wanted one step fixed had to take a new version of every step beside it, and per-step overrides and patch-release exceptions grew to work around the grouping. Three refinements of that model keep the problem. Step versions recorded inside a pinned snapshot still resolve one pin for many steps, and which step changed becomes a lookup against the release record. Small one-step repositories give each step its own release, but each needs its own CI, cluster credentials and release setup, and a fix to shared code becomes one pull request per repository. Major tags only, with a lock, drop the minor and patch signal, so a compatible addition and a security fix look the same to every consumer. A per-step semver with path-prefixed tags gives each consumer one knob per step, which is what a recipe pins.

**Why channels, and why this shape.** A version says what changed. It says nothing about who stands behind the code or whether a deployment may run it. Distribution and trust need a unit of their own, and that unit is the channel: a signed index, maintained by channel maintainers independent of any deployed system, naming the repositories it distributes, the versions it offers and the key that signs each repository’s releases.

Each shape choice has a precedent. Homebrew separates trust from version the same way: a tap is the grouping and trust boundary, and each formula carries its own version. Red Hat repositories and module streams, conda channels with strict priority, and Debian suites let an organisation choose which streams it admits while each package inside keeps its own versions; conda’s corporate mirrors show the same air-gap pattern this design’s mirrors serve. The channel name as a namespace, with one repository belonging to one channel and a system refusing two accepted channels that claim the same repository or namespace, keeps one step name meaning one thing on a system, the way a tap name or a Go module path does.

Channel maintainers sit outside any deployed system, so one channel serves many deployments and a team can publish to all of them at once. Channels managed by system admins alone would make every listing a deployment change and give a publisher no home of their own. A central registry service would need someone to run and secure it; a channel is a git repository, publishable to OCI and PyPI as well, so starting one needs no new service, and a public marketplace can be built on top later.

The system gate and the space narrowing split the two decisions a deployment faces. The system admin decides which channels and keys are accepted and which versions the gate admits; the space admin decides which of those the team uses. GitHub Actions works the same way at the enterprise edge: actions are referenced as `owner/repo@v4` or pinned to a commit SHA, enterprises allow-list actions and versions, and Dependabot moves the pins. Of the systems compared here, Actions is the closest match to steps: a unit of someone else’s code, referenced by name and major, run inside the organisation’s compute.

**Reproducibility and compatibility.** Go modules put the major in the reference path, use path-prefixed tags in monorepos (`repo/module/v2.3.0`, the same tag shape as `eval/unitxt/v2.3.0`), record hashes in `go.sum`, share them through the checksum DB, and serve restricted networks through GOPROXY mirrors. Terraform’s registry pairs version constraints with a lock file that records hashes, and its network mirrors serve restricted sites. Helm signs its index and pairs a chart with a Chart.lock. Cargo, npm and Python combine requirement ranges in the manifest with a lock file for reproducibility, and their workspace tooling releases monorepo members on their own, each at its own version. This design takes the same split: a recipe states ranges, a lock file next to it pins versions, commits and content hashes.

**Counter-examples.** Ansible collections and Nix flake inputs pin one version for many units, and both later grew per-unit override mechanisms to work around it, which confirms the direction: the unit of versioning should be the unit of consumption.

**Five lessons**, each visible above:

1. Grouping many units under one version grows per-unit overrides.
2. The trust boundary and the version are kept apart: the channel (or tap, or repository, or suite) owns trust; the step owns the version.
3. The major belongs in the reference (`@2`, `/v2`, `@v4`), so compatibility is visible where the step is named.
4. Lock files for reproducibility, ranges for compatibility; a build runs the lock, an author writes the range.
5. Air-gap through mirrors of the same index: the signature covers content, so a mirror, an OCI distribution or a package index serves the same verified bytes.

## Risks and open questions

Risks:

- **Shared steps run on the space’s clusters.** A step’s scripts and image run with the access of the space’s environment, as steps do today. Controls: channels and keys accepted by the system admin, the admission gate, the space’s narrowing, the `step_sources` policy, withdrawal, and the channel, version, commit, content hash and verification state recorded in lineage.
- **The gate is owned by system admins in the MVP.** An approval means “admitted on this system”, not a content review. Consequence: an admin could admit unreviewed content. Mitigation: admission is a recorded, named action, every refresh rechecks admitted versions against the current trusted keys, and lineage shows what verified. A separate security role may come later.
- **Refresh cost.** A refresh fetches the channel repository and the tree of every newly offered version. On a cold system, the first refresh of a large channel delays the first available step. Mitigation: the cache is shared across spaces and filled at refresh, not per build.
- **Drift is real today.** The contract checks may show that variants of a step take different config. Those become separate definitions or a definition with a wider schema; the count is unknown until the checks run on the framework steps.
- **Recipes are unsigned in the MVP.** A private recipe repo relies on space credentials, and a recipe’s requirements and lock are checked against channel content, but nothing ties a recipe file to its author. Consequence: whoever can write the recipe repo chooses what the recipe runs, within what the space can resolve. Recipe signing is follow-up work.

Resolved by the channels work:

- **Prod depending on the current layout.** The earlier design reached no deployment outside its demo, so no layout has to keep working: channels replace it, and CH-5 converts the demo. What prod reads today, `configurations/assets` through `gbspace-public`, is covered by the prod safety note in the implementation plan.
- **Who runs the index.** Channel maintainers do, independent of any deployed system. A channel is a git repository, publishable to OCI and PyPI as well, so no hosted service has to be run, and no second release stream follows the server.
- **Where a recipe’s pins live.** In a lock file next to the recipe, GitHub Actions style: each reference pinned to an exact version, commit and content hash, written by `gb recipe lock`.
- **Steps a build carries in its own archive.** The `step_sources` policy decides: under `channels-only`, which production docs recommend, validation refuses a `file:` or direct git step URI, and development servers admit them under `any`.
- **Environment-keyed overrides.** Spaces narrow by subscribed steps and version caps, which covers the cases per-environment overrides served.
- **Image references.** The release record binds them by digest; unreleased development work is never released, so it needs no release parameter.
- **Environment variables in the definition.** Implementations list `requires_environment_variables`, and resolution drops an implementation for an environment that does not define them, with the reason reported.
- **Signing identities without OIDC.** Keyed signing comes first: each repository and channel signs with its own ECDSA P-256 key, which works in git and CI with no external service. Keyless signing is follow-up work.

Open questions:

- [ ] Scan evidence: which referrer format attaches to release records, and which scanners produce it?
- [ ] Sigstore keyless signing for the project channel: which workflow identity, and which transparency log?
- [ ] **Does the internal registry support OCI referrers?** cosign stores a signature next to an OCI artifact in one of two layouts. With the referrers API (OCI 1.1), the signature is a separate artifact that points to the release artifact’s digest, and the registry lists it on request. On a registry without referrers, cosign pushes the signature under a tag named after the digest (`sha256-<digest>.sig`), which every registry accepts. The server can verify either. With the tag layout, a registry cleanup rule that deletes old tags can delete signature tags, and verification of that release then fails until the signature is copied again. The answer decides which layout the OCI distribution writes and reads. Supporting both is possible and adds work. I do not know which registry product and version the internal intake uses; referrers support differs between them.
- [ ] **Can every environment type pull step images from an internal registry without a change to the image reference?** A release record names each image by its public reference and digest, for example `ghcr.io/acme/unitxt@sha256:…`. On a restricted network `ghcr.io` is unreachable, and the image has been copied to an internal registry. A Kubernetes cluster whose runtime is containerd or CRI-O can be configured to send pulls for `ghcr.io` to the internal mirror, and the digest makes sure it gets the same image. Environment types where something other than the cluster runtime pulls the image (for example VMs started by SkyPilot, or a Slurm cluster with a container plugin) may have no such setting. I have not checked each type. If some type has none, the server needs a map in server config from public registries to internal ones, and rewrites image references before launch. The digest does not change, so verification is unaffected, but the rewrite is new code in the launch path of every environment type that needs it.
- [ ] **Should the gate’s checks also accept evidence organisations already produce?** PyPI attestations (PEP 740) state which repository and workflow built a package. That is the same fact the release signature states. It does not say that anyone in the organisation reviewed the package, so it cannot replace an admission. Artifactory and Nexus record when a package or image is promoted to an approved repository. That is an admission, but it lives in the registry, so the server would need a client for each product and credentials to read it, and the check would no longer work offline. My suggestion is to keep the gate as the only form in the MVP, and add a reader for promotion records when an organisation asks for one.
- [ ] Do environments and asset stores move into channels too, or stay on `base_uris`?
- [ ] How do the gb CLI commands (`gb build generate`, #825; `gb environment`, #824) show which implementation a build will get?
- [ ] Do environment templates (`configurations/templates/environments`, #879) ship in channels, so a downstream space gets the template and its own parameter file from the same place?
- [ ] Does #886’s GB home layout (`$GB_HOME/configurations/assets`) also hold the system cache of channel indexes and step trees, or does the cache live with server state?
- [ ] Do recipes replace build templates (`gb template`, `gb build init --from-template`), or do both stay?
- [ ] Can a recipe use another recipe? This proposal adds no way for one build to include another.
- [ ] Should channels also distribute recipes, or are recipes found only through the repositories that hold them?
- [ ] How does a user report a problem with a released step: issues on the step repository, or a field in the channel index?
- [ ] Does a public marketplace list channels, steps, or both?
- [ ] Which steps does the `gb` project channel distribute: only `hello` and the steps that quick starts and build tests use, or all of `steps/`?

## Related

- GitHub issue: [ibm-granite/granite.build#1066](https://github.com/ibm-granite/granite.build/issues/1066)
- [#864](https://github.com/ibm-granite/granite.build/issues/864) / [#868](https://github.com/ibm-granite/granite.build/pull/868) Run step build tests from another repository against your own environment
- [#866](https://github.com/ibm-granite/granite.build/issues/866) Let a downstream repo build, test and publish its own steps
- [#879](https://github.com/ibm-granite/granite.build/pull/879) Templated environments rendered into the home space; [#886](https://github.com/ibm-granite/granite.build/issues/886) GB home layout
- [#906](https://github.com/ibm-granite/granite.build/pull/906) Environment variables in step configs
- [#805](https://github.com/ibm-granite/granite.build/pull/805) / [#767](https://github.com/ibm-granite/granite.build/issues/767) SLURM build tests on a site-file environment
- [#540](https://github.com/ibm-granite/granite.build/pull/540), [#757](https://github.com/ibm-granite/granite.build/pull/757) Site-file template mechanism
- [#824](https://github.com/ibm-granite/granite.build/issues/824) / [#831](https://github.com/ibm-granite/granite.build/pull/831) `gb environment` commands; [#825](https://github.com/ibm-granite/granite.build/issues/825) `gb build generate`
- [#562](https://github.com/ibm-granite/granite.build/pull/562) `file:` environments for build tests; [#783](https://github.com/ibm-granite/granite.build/pull/783) git ssh to https fallback
- [#698](https://github.com/ibm-granite/granite.build/issues/698) db-backed spaces
- [#736](https://github.com/ibm-granite/granite.build/issues/736) Legacy step migrations: [#569](https://github.com/ibm-granite/granite.build/issues/569), [#733](https://github.com/ibm-granite/granite.build/issues/733), [#734](https://github.com/ibm-granite/granite.build/issues/734), [#735](https://github.com/ibm-granite/granite.build/issues/735)
- [#741](https://github.com/ibm-granite/granite.build/issues/741) Remove SkyPilot LSF
- [#672](https://github.com/ibm-granite/granite.build/issues/672) Open-source readiness
- Internal [#2061](https://github.ibm.com/granite-dot-build/granite.build/issues/2061) Steps and recipes take site values from a site file; granite.build.internal #19 IBM integration build tests, #23 BlueVela environment variables
