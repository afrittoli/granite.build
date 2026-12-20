# Demo channel indexes

Each subdirectory holds the `channel.yaml` of one demo channel: the signed
index a channel maintainer publishes outside any deployed system, listing the
repositories the channel distributes steps from and, per step, either the
exact versions or the version range it distributes. `acme` is the fictional
Acme evaluation team's channel over the `acme/eval-steps` repository; `gb` is
the project channel over `granite/core`. The repository URIs point at the
demo's public git host, and each entry's `records` URI names the
`<org>/<repo>-releases` repository its step release records are committed to.
The `signer` field is a placeholder (64 zeros) because `bin/demo-up` generates
the demo signing keys per run.

`bin/step-release-job <org>/<repo>` uses these files: after releasing every
step of the repository with `gb step release` (records to the records
repository, tags to the catalogue repository), it copies the channel's
`channel.yaml` into `.state/channels/<channel>/`, replaces the placeholder
signer with the fingerprint of the organisation's CI public key, and runs
`gb channel check` and `gb channel sign` on the copy with that key, leaving
the signed index and its `channel.yaml.sig` next to it in `.state`. Nothing in
this checkout is written to. `test/unit/catalogue/test_demo_channels.py`
parses both indexes and checks every step they name exists in the demo
repository it points at, at a version the entry distributes.
