# acme-recipes

A demo recipe repo owned by the fictional Acme evaluation team. A recipe is a
build that combines steps from catalogues or channels: its `recipe.yaml` may
pin catalogue releases and name channel steps with the version range each
resolution must satisfy. Recipes live in their own repo: they are not part of
a catalogue; a build of a recipe carries its `recipe.yaml` and lock file in
the build archive.

## Recipes

- `eval-smoke`: runs `eval/toy-accuracy@1` and `eval/toy-latency@1` from the
  `acme-eval` catalogue against one model, as a quick check before a longer
  evaluation.
- `eval-channel`: runs the acme channel's `eval/toy-accuracy@1`, with a
  `steps:` requirement its resolution must satisfy and a lock file
  (`gb recipe lock`) that pins the release a build runs.

This repo is seeded to the demo git host; scenario 23 syncs `eval-channel`
into the seeded working clone and runs a build from it.
