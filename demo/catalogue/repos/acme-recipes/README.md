# acme-recipes

A demo recipe repo owned by the fictional Acme evaluation team. A recipe is a
build that names channel steps in its `recipe.yaml`, each with the version
range its resolution must satisfy. Recipes live in their own repo; a build of
a recipe carries its `recipe.yaml` and lock file in the build archive.

## Recipes

- `eval-channel`: runs the acme channel's `eval/toy-accuracy@1`, with a
  `steps:` requirement its resolution must satisfy and a lock file
  (`gb recipe lock`) that pins the release a build runs.

This repo is seeded to the demo git host; scenario 23 syncs `eval-channel`
into the seeded working clone and runs a build from it.
