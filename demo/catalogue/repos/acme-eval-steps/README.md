# acme-eval

A demo step catalogue published by the fictional Acme evaluation team. It
carries small, dependency-free evaluation steps used to exercise catalogue
resolution in the local Granite.build demo.

## Steps

- `eval/toy-accuracy` — scores `limit` synthetic examples and writes an accuracy fileset.
- `eval/toy-latency` — measures synthetic request latencies and writes p50/p95.

## Shared code

`shared/acme_eval` holds the report helpers both steps use. Each step lists it
in its definition's `shared_files`, so it is part of both steps' content
hashes, and the server copies it next to the step when it launches it. A
change to the shared module changes both steps, which is why the catalogue is
released as a whole under one version.
