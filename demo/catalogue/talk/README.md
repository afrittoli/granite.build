# Demos for the channels talk

Five short demos, each run for real against a standalone `gbserver` with local git repositories. They need no container and no network, and keep their state in `demo/catalogue/.state/talk/`, apart from the scenarios.

| Demo | Shows |
| --- | --- |
| `today` | Without channels, the same build file scores 0.63 and then 0.39, and the record names no version |
| `share` | One team's step runs in another team's build |
| `same-change` | The same change released as a version: a locked recipe keeps 1.0.0, a build on `@1` takes 1.0.1 |
| `edited` | A record edited after its release is held |
| `withdraw` | One command stops a version and lists the builds that used it |

```bash
python demo/catalogue/talk/talk.py all --main DIR   # DIR: a checkout without channels, for "today"
python demo/catalogue/talk/render.py OUT_DIR        # videos and pictures from the last runs
```

`talk.py` exits non-zero when an outcome it claims does not happen. `render.py` draws commands, outputs, scores and states from the log of the run. It shortens long hashes, leaves out progress bars, and shows `submitted` in place of the help that `gb build start` prints. Run both again after a change to the commands or their output. To run several demos at once, start one process for each with its own `--port`.
