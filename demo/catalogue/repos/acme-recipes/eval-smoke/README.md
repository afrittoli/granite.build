# eval-smoke

Runs the acme-eval accuracy and latency steps as two targets. Both steps
import the catalogue's shared `acme_eval` report module, so the recipe pins
both to the same catalogue release: the two reports then share one format.

Parameters (see `parameters.yaml`): `LIMIT`, `THRESHOLD`, `REQUESTS`,
`RESULTS_URI`.
