# acme-eval

A demo step catalogue published by the fictional Acme evaluation team. It
carries small, dependency-free evaluation steps used to exercise catalogue
resolution in the local Granite.build demo.

## Steps

- `eval/toy-accuracy` — scores `limit` synthetic examples and writes an accuracy fileset.
- `eval/toy-latency` — measures synthetic request latencies and writes p50/p95.
