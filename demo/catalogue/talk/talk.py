#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0

"""The short demos of the channels talk, run for real and logged as events.

    python talk.py share|today|same-change|edited|withdraw|all [--main DIR]

Each demo builds its own small world under ``.state/talk/<demo>``: the Acme
team's step repository, its records, its channel, and a standalone gbserver on
its own port.  Everything is a local git repository, so the demos need no
container and no network, and they never touch the state of the scenarios.
The world is deleted and built again at every run.

A demo runs the ``gb`` CLI, checks every outcome it claims (it exits non-zero
when one does not happen), and writes ``events.jsonl``.  The renderer draws the
recordings from that file, so a recording shows only what a run produced.

``today`` shows granite.build without channels: it needs ``--main``, a checkout
of a branch that has none.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
DEMO_DIR = HERE.parent
REPO_ROOT = DEMO_DIR.parent.parent
STATE = DEMO_DIR / ".state" / "talk"
STEP = "eval/toy-accuracy"
SPACE = "public"
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# The demo's own git identity: never the user's config, keys or signing agent.
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Acme Maintainer",
    "GIT_AUTHOR_EMAIL": "maintainer@acme.example",
    "GIT_COMMITTER_NAME": "Acme Maintainer",
    "GIT_COMMITTER_EMAIL": "maintainer@acme.example",
}
LOG_LINE = re.compile(r"^(\x1b\[[0-9;]*m)?\[\d{4}-")

sys.path.insert(0, str(REPO_ROOT / "src"))
from gbcommon.catalogue.signing import (  # noqa: E402
    generate_keypair,
    public_key_fingerprint,
)


class DemoError(RuntimeError):
    """A demo's claimed outcome did not happen."""


def expect(condition: bool, what: str) -> None:
    """Fail the demo unless ``condition`` holds."""
    if not condition:
        raise DemoError(what)
    print(f"  ok: {what}")


class World:
    """One demo's repositories, channel, server and event log."""

    def __init__(self, name: str, port: int, code: Path = REPO_ROOT) -> None:
        self.name = name
        self.code = code
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.root = STATE / name
        self.git_dir = self.root / "git"
        self.steps = self.root / "work" / "eval-steps"
        self.records = self.root / "work" / "eval-steps-releases"
        self.channel = self.root / "work" / "acme-channel"
        self.space = self.root / "space"
        self.process = None
        self.events = []
        self.started = time.time()
        if self.root.exists():
            shutil.rmtree(self.root)
        self.root.mkdir(parents=True)

    # ── events ───────────────────────────────────────────────────────────

    def event(self, kind: str, **data) -> None:
        """Log one event; local paths never reach the log."""
        text = json.dumps({"kind": kind, **data}, ensure_ascii=False)
        text = text.replace(str(self.root), "~").replace(str(REPO_ROOT), "~")
        self.events.append(text)

    def close(self) -> None:
        """Stop the server and write the event log."""
        if self.process is not None and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(20)
            except subprocess.TimeoutExpired:
                self.process.kill()
        commit = self.git(self.code, "rev-parse", "HEAD")
        head = json.dumps({"kind": "run", "demo": self.name, "commit": commit})
        (self.root / "events.jsonl").write_text(
            "\n".join([head, *self.events]) + "\n", encoding="utf-8"
        )

    # ── git ──────────────────────────────────────────────────────────────

    def git(self, cwd: Path, *args: str) -> str:
        env = {**os.environ, **GIT_ENV}
        done = subprocess.run(
            ["git", *args], cwd=cwd, env=env, capture_output=True, text=True
        )
        if done.returncode:
            raise DemoError(f"git {' '.join(args)}: {done.stderr.strip()}")
        return done.stdout.strip()

    def new_repo(self, work: Path) -> None:
        """A working clone with a bare repository as its origin."""
        bare = self.git_dir / f"{work.name}.git"
        bare.mkdir(parents=True)
        self.git(bare, "init", "-q", "--bare", "-b", "main")
        work.mkdir(parents=True, exist_ok=True)
        self.git(work, "init", "-q", "-b", "main")
        self.git(work, "remote", "add", "origin", str(bare))

    def push(self, work: Path, message: str) -> str:
        self.git(work, "add", "-A")
        self.git(work, "commit", "-q", "-m", message)
        self.git(work, "push", "-q", "origin", "main", "--tags")
        return self.git(work, "rev-parse", "HEAD")

    def uri(self, work: Path) -> str:
        return f"git+file://{self.git_dir / (work.name + '.git')}"

    # ── the Acme team ────────────────────────────────────────────────────

    def acme(self) -> None:
        """Acme's step repository, records, channel and signing key."""
        for work in (self.steps, self.records, self.channel):
            self.new_repo(work)
        shutil.copytree(
            DEMO_DIR / "repos" / "acme-eval-steps", self.steps, dirs_exist_ok=True
        )
        # The talk follows one step.
        shutil.rmtree(self.steps / "eval" / "toy-latency")
        self.push(self.steps, "eval steps")
        self.key = self.root / "acme.key"
        generate_keypair(self.key, self.root / "acme.pub")
        public = (self.root / "acme.pub").read_bytes()
        self.fingerprint = public_key_fingerprint(public)
        (self.channel / "keys").mkdir()
        (self.channel / "keys" / f"{self.fingerprint}.pem").write_bytes(public)

    def set_default(self, threshold: float, version: str = "") -> str:
        """Change the step's default pass mark (and version); returns the diff."""
        path = self.steps / STEP / "definition.yaml"
        text = path.read_text(encoding="utf-8")
        text, count = re.subn(
            r"(maximum: 1\n\s+default: )[0-9.]+", rf"\g<1>{threshold}", text
        )
        script = self.steps / STEP / "bash/bash_scripts/toy-accuracy/command.sh"
        body, used = re.subn(
            r"(GB_CONFIG_THRESHOLD:-)[0-9.]+",
            rf"\g<1>{threshold}",
            script.read_text(encoding="utf-8"),
        )
        if count != 1 or used != 1:
            raise DemoError("the step no longer has the default this demo changes")
        if version:
            text = re.sub(r"(?m)^version: .*$", f"version: {version}", text)
        path.write_text(text, encoding="utf-8")
        script.write_text(body, encoding="utf-8")
        diff = self.git(self.steps, "diff", "-U0", "--", str(path))
        self.push(self.steps, f"raise the default pass mark to {threshold}")
        return "\n".join(
            line for line in diff.splitlines() if re.match(r"^[-+](?![-+])", line)
        )

    def release(self, version: str) -> None:
        """Release the step, publish its record, offer it in the channel."""
        out = self.root / "release"
        self.gb(
            "step", "release", str(self.steps), STEP,
            "--key", str(self.key), "--out", str(out),
            "--source", self.uri(self.steps),
            shown=f"gb step release . {STEP} --key acme.key",
        )  # fmt: skip
        shutil.copytree(out, self.records, dirs_exist_ok=True)
        self.push(self.records, f"release {STEP} {version}")
        self.git(self.steps, "push", "-q", "origin", "--tags")
        self.event("state", released=version)
        index = {
            "channel": "acme",
            "repositories": [
                {
                    "uri": self.uri(self.steps),
                    # The index format takes a records location without "git+".
                    "records": self.uri(self.records).removeprefix("git+"),
                    "signer": self.fingerprint,
                    "steps": {STEP: {"versions": self.versions()}},
                }
            ],
        }
        (self.channel / "channel.yaml").write_text(
            yaml.safe_dump(index, sort_keys=False), encoding="utf-8"
        )
        self.gb(
            "channel", "sign", str(self.channel), "--key", str(self.key),
            shown="gb channel sign . --key acme.key",
        )  # fmt: skip
        self.push(self.channel, f"offer {STEP} {version}")
        self.event("state", offered=self.versions())

    def versions(self) -> list:
        files = (self.records / STEP).glob("*.json")
        return sorted(path.stem for path in files)

    # ── the server ───────────────────────────────────────────────────────

    def serve(self, base_uris=(), channels=("acme",)) -> None:
        """Start a standalone gbserver with one space."""
        self.space.mkdir()
        space = {
            "name": SPACE,
            "secret_manager": {"type": "local", "config": {}},
            "base_uris": [
                *base_uris,
                f"file://{self.code / 'configurations' / 'assets'}",
            ],
        }
        if channels:
            space["channels"] = [{"name": name} for name in channels]
        (self.space / "space.yaml").write_text(
            yaml.safe_dump(space, sort_keys=False), encoding="utf-8"
        )
        server = self.root / "server"
        for name in ("home", "data", "cli"):
            (server / name).mkdir(parents=True, exist_ok=True)
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GB")},
            "GB_HOME_DIR": str(server / "home"),
            "GBSERVER_DATA_DIR": str(server / "data"),
            "PYTHONPATH": str(self.code / "src"),
        }
        if channels:
            deployment = server / "deployment.yaml"
            deployment.write_text(
                yaml.safe_dump(
                    {
                        "catalogue_store_dir": str(server / "store"),
                        "accepted_channels": [
                            {
                                "name": "acme",
                                "uri": self.uri(self.channel),
                                "keys": [self.fingerprint],
                                "gate": {
                                    "auto_admit": ">=1,<2",
                                    "manual_approval": True,
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            env["GBSERVER_DEPLOYMENT_CONFIG"] = str(deployment)
        with urllib_quiet():
            if reachable(self.url):
                raise DemoError(f"something already listens on {self.url}")
        with open(server / "gbserver.log", "wb") as log:
            self.process = subprocess.Popen(
                [
                    sys.executable, "-m", "gbserver", "standalone",
                    "--port", str(self.port), "--host", "127.0.0.1",
                    "--space-dir", str(self.space),
                ],
                cwd=self.code, env=env, stdout=log, stderr=log,
                stdin=subprocess.DEVNULL,
            )  # fmt: skip
        deadline = time.time() + 120
        while not reachable(self.url):
            if self.process.poll() is not None or time.time() > deadline:
                raise DemoError(f"gbserver did not start; see {server}/gbserver.log")
            time.sleep(1)

    # ── the CLI ──────────────────────────────────────────────────────────

    def gb(
        self, *args: str, shown: str = "", fails: bool = False, quiet: bool = False
    ) -> str:
        """Run ``gb`` and return its output; log both unless ``quiet``."""
        config = self.root / "server" / "cli"
        config.mkdir(parents=True, exist_ok=True)
        # A recorded failed lookup keeps the CLI's update check off the network.
        (config / "version_check.json").write_text(
            json.dumps({"failed": True, "checked_at": int(time.time())})
        )
        env = {
            **os.environ,
            **GIT_ENV,
            "GB_CONFIG": str(config),
            "GBSERVER_HOST": self.url,
            "PYTHONPATH": str(self.code / "src"),
            "COLUMNS": "200",
        }
        done = subprocess.run(
            [sys.executable, "-m", "gbcli", *args],
            env=env, cwd=self.root, capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
        )  # fmt: skip
        lines = (done.stdout + done.stderr).splitlines()
        output = "\n".join(line for line in lines if not LOG_LINE.match(line)).strip()
        if (done.returncode != 0) != fails:
            raise DemoError(f"gb {' '.join(args)} exited {done.returncode}:\n{output}")
        if not quiet:
            command = shown or "gb " + " ".join(args)
            self.event("command", command=command, output=output)
            print(f"  $ {command}")
        return output

    def build_file(
        self, name: str, step_uri: str, directory: Path = None, config: dict = None
    ) -> Path:
        """A one-step build that leaves the pass mark at the step's default."""
        config = {"limit": 100} if config is None else config
        directory = directory or self.root / "builds"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / ("build.yaml" if directory.name == name else f"{name}.yaml")
        build = {
            "granite.build": {
                "name": name,
                "targets": {
                    "accuracy": {
                        "environment_uri": "space://environments/bash",
                        "outputs": {
                            "results": {
                                "uri": f"env:///{self.root}/out/{name}",
                                "type": "fileset",
                            }
                        },
                        "steps": [{"step_uri": step_uri, "config": config}],
                    }
                },
            }
        }
        path.write_text(yaml.safe_dump(build, sort_keys=False), encoding="utf-8")
        return path

    def build(self, path: Path, label: str) -> dict:
        """Run a build to its end; logs and returns score and step record."""
        output = self.gb(
            "build", "start", "-f", str(path), shown=f"gb build start -f {path.name}"
        )
        found = UUID.search(output)
        if not found:
            raise DemoError(f"no build id in:\n{output}")
        build_id = found.group(0)
        deadline = time.time() + 180
        while True:
            details = json.loads(self.status(build_id))["details"]
            if details["status"] in ("success", "failed", "invalid", "cancelled"):
                break
            if time.time() > deadline:
                raise DemoError(f"build {build_id} did not finish")
            time.sleep(1)
        if details["status"] != "success":
            raise DemoError(f"build {label} finished as {details['status']}")
        results = list(
            (self.root / "server" / "home").glob(
                f"**/llm-build-{build_id}/**/results/results.json"
            )
        )
        if not results:
            raise DemoError(f"build {label} wrote no results.json")
        report = json.loads(results[0].read_text(encoding="utf-8"))
        lineage, step_metadata = self.step_record(build_id)
        result = {
            "label": label,
            "id": build_id,
            "file": path.name,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "score": report["accuracy"],
            "threshold": report["threshold"],
            "lineage": lineage,
            "metadata_keys": step_metadata,
        }
        self.event("build", **result)
        print(f"  build {label}: {report['accuracy']:.2f} {lineage or ''}")
        return result

    def status(self, build_id: str) -> str:
        output = self.gb("build", "status", build_id, "--format", "json", quiet=True)
        return output[output.index("{") :]

    def step_record(self, build_id: str):
        """``(channel lineage, metadata keys)`` of the build's step."""
        url = f"{self.url}/api/v1/builds/{build_id}/status2"
        with urllib.request.urlopen(url, timeout=20) as reply:
            data = json.load(reply)
        lineage, keys = {}, set()

        def walk(node):
            if isinstance(node, dict):
                metadata = node.get("metadata")
                if isinstance(metadata, dict):
                    keys.update(metadata)
                    if "catalogue" in metadata:
                        lineage.update(json.loads(metadata["catalogue"]))
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(data)
        return lineage, sorted(keys)

    def admission(self) -> str:
        """Refresh the channel and move the space to the refreshed index."""
        output = self.gb("channel", "refresh", "acme")
        self.gb("space", "channels", "update", SPACE, "acme")
        self.status_event()
        return output

    def status_event(self) -> str:
        output = self.gb("channel", "status", "acme")
        states = dict(re.findall(r"(?m)^\s+(\d+\.\d+\.\d+) (\w+)", output))
        self.event("state", admission=states)
        return output


class urllib_quiet:
    """A scope in which an unreachable server is not an error."""

    def __enter__(self):
        return self

    def __exit__(self, kind, value, trace):
        return isinstance(value, OSError)


def reachable(url: str) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/api/v1", timeout=3):
            return True
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False


# ── the demos ────────────────────────────────────────────────────────────

CHANNEL_STEP = f"space://steps/acme:{STEP}@1"


def score(build: dict) -> str:
    return f"{build['score']:.2f}"


def share(world: World) -> None:
    """D0: a step goes from one team's repository to another team's build."""
    world.acme()
    world.release("1.0.0")
    world.serve(channels=("acme",))
    world.event("file", name="space.yaml", text="channels:\n  - name: acme")
    world.admission()
    path = world.build_file("their-eval", CHANNEL_STEP)
    world.event("file", name=path.name, text=f"step_uri: {CHANNEL_STEP}")
    build = world.build(path, "another team")
    expect(score(build) == "0.63", "the build scored 0.63")
    expect(build["lineage"].get("channel") == "acme", "its record names channel acme")
    expect(build["lineage"].get("version") == "1.0.0", "its record names 1.0.0")
    expect(
        not list(world.space.rglob("definition.yaml")),
        "the other team's space holds no copy of the step",
    )


def today(world: World) -> None:
    """D1: without channels, a repository change reaches a build unrecorded."""
    team = world.steps
    world.new_repo(team)
    source = DEMO_DIR / "repos" / "acme-eval-steps"
    # The step in today's layout: steps/<name>/step.yaml, no definition.
    # The step launches with its shared code beside bash_scripts/.
    step = team / "steps" / STEP
    shutil.copytree(source / STEP / "bash", step)
    shutil.copytree(source / "shared", step / "shared")
    config = yaml.safe_load((step / "step.yaml").read_text(encoding="utf-8"))
    config.pop("implements")
    defaults = {"GB_CONFIG_LIMIT": "100", "GB_CONFIG_THRESHOLD": "0.5"}
    config["config"] = {"bash": {"env": defaults}}
    (step / "step.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
    world.push(team, "toy accuracy step")
    world.serve(base_uris=[f"file://{team}"], channels=())
    path = world.build_file("nightly", f"space://steps/{STEP}", config={})
    world.event("file", name=path.name, text=f"step_uri: space://steps/{STEP}")
    first = world.build(path, "first run")
    defaults["GB_CONFIG_THRESHOLD"] = "0.7"
    (step / "step.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
    diff = world.git(team, "diff", "-U0")
    world.push(team, "raise the default pass mark")
    world.event(
        "diff",
        text="\n".join(
            line for line in diff.splitlines() if re.match(r"^[-+](?![-+])", line)
        ),
    )
    second = world.build(path, "second run")
    expect(first["sha256"] == second["sha256"], "the build file did not change")
    expect(score(first) == "0.63", "the first run scored 0.63")
    expect(score(second) == "0.39", "the second run scored 0.39")
    expect(
        not first["lineage"] and not second["lineage"],
        "neither step record names a version or a commit",
    )


def recipe(world: World, name: str) -> Path:
    """A recipe that names the step by channel, major and range."""
    directory = world.root / "recipes" / name
    directory.mkdir(parents=True)
    (directory / "recipe.yaml").write_text(
        yaml.safe_dump(
            {"name": name, "steps": {f"acme:{STEP}@1": ">=1.0"}}, sort_keys=False
        )
    )
    world.build_file(name, CHANNEL_STEP, directory)
    world.gb(
        "recipe", "lock", str(directory), "--space", SPACE,
        shown=f"gb recipe lock {name}",
    )  # fmt: skip
    return directory


def two_versions(world: World):
    """1.0.0 and 1.0.1 admitted; a recipe locked to 1.0.0, a build on @1."""
    world.acme()
    world.release("1.0.0")
    world.serve()
    world.admission()
    locked = recipe(world, "locked-eval")
    unlocked = world.build_file("nightly", CHANNEL_STEP)
    world.event("diff", text=world.set_default(0.7, "1.0.1"))
    world.release("1.0.1")
    world.admission()
    return locked, unlocked


def same_change(world: World) -> None:
    """D2: the change of D1, released as a version."""
    locked, unlocked = two_versions(world)
    first = world.build(locked / "build.yaml", "locked recipe")
    second = world.build(unlocked, "names @1")
    expect(score(first) == "0.63", "the locked recipe scored 0.63")
    expect(first["lineage"].get("version") == "1.0.0", "on 1.0.0")
    expect(first["lineage"].get("locked") is True, "and its record says locked")
    expect(score(second) == "0.39", "the unlocked build scored 0.39")
    expect(second["lineage"].get("version") == "1.0.1", "on 1.0.1")


def edited(world: World) -> None:
    """D3: a record edited after its release is held."""
    world.acme()
    world.release("1.0.0")
    world.serve()
    world.admission()
    path = world.records / STEP / "1.0.0.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    was = record["commit"]
    world.set_default(0.7)
    record["commit"] = world.git(world.steps, "rev-parse", "HEAD")
    path.write_text(json.dumps(record, sort_keys=True, separators=(",", ":")))
    world.push(world.records, "point 1.0.0 at other code")
    world.event("edit", version="1.0.0", was=was, now=record["commit"])
    output = world.gb("channel", "refresh", "acme")
    status = world.status_event()
    expect(f"held {STEP} 1.0.0" in output, "the refresh reports the held version")
    expect("signature verification failed" in output, "and names the signature")
    expect(re.search(r"1\.0\.0 held", status) is not None, "the status shows it held")


def withdraw(world: World) -> None:
    """D4: one command stops a version and lists the builds that ran it."""
    _locked, nightly = two_versions(world)
    candidate = recipe(world, "release-candidate")
    world.build(nightly, "nightly")
    world.build(candidate / "build.yaml", "release-candidate")
    output = world.gb(
        "channel", "withdraw", "acme", STEP, "1.0.1", "--reason", "wrong pass mark",
        shown=f'gb channel withdraw acme {STEP} 1.0.1 --reason "wrong pass mark"',
    )  # fmt: skip
    world.status_event()
    expect("builds that used acme" in output, "the withdrawal lists the builds")
    expect("nightly" in output, "nightly is in the list")
    expect("release-candidate" in output, "release-candidate is in the list")
    refusal = world.gb(
        "build", "validate", "-f", str(candidate / "build.yaml"),
        shown="gb build validate -f release-candidate/build.yaml", fails=True,
    )  # fmt: skip
    expect(
        "1.0.1 is withdrawn: wrong pass mark" in refusal,
        "the recipe locked to 1.0.1 is refused, with the reason",
    )
    again = world.build(nightly, "nightly, unedited")
    expect(again["lineage"].get("version") == "1.0.0", "nightly falls back to 1.0.0")
    expect(score(again) == "0.63", "and scores 0.63")


DEMOS = {
    "share": share,
    "today": today,
    "same-change": same_change,
    "edited": edited,
    "withdraw": withdraw,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("demo", choices=[*DEMOS, "all"])
    parser.add_argument(
        "--main", type=Path, help="a checkout without channels, for the demo 'today'"
    )
    parser.add_argument("--port", type=int, default=8191)
    options = parser.parse_args()
    names = list(DEMOS) if options.demo == "all" else [options.demo]
    failed = []
    for name in names:
        code = REPO_ROOT
        if name == "today":
            if options.main is None:
                parser.error("the demo 'today' needs --main DIR")
            code = options.main.resolve()
        print(f"{name}: {DEMOS[name].__doc__.splitlines()[0]}")
        world = World(name, options.port, code)
        try:
            DEMOS[name](world)
        except DemoError as exc:
            print(f"  FAILED: {exc}", file=sys.stderr)
            failed.append(name)
        finally:
            world.close()
    print("failed: " + ", ".join(failed) if failed else "all outcomes happened")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
