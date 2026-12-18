# acme-recipes

A demo recipe repo owned by the fictional Acme evaluation team. A recipe is a
build that combines steps from one or more catalogues, with each step pinned
to the release the recipe's CI tested. Recipes live in their own repo: they
are not part of a catalogue, and a space offers them by listing this repo in
its `space.yaml`, pinned to a commit.

## Recipes

- `eval-smoke`: runs `eval/toy-accuracy@1` and `eval/toy-latency@1` from the
  `acme-eval` catalogue against one model, as a quick check before a longer
  evaluation.

The server does not read recipes yet. This repo is seeded to the demo git
host so the recipe phase has content to work against.
