#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Channel steps through the real BuildRunner: one version per build (U-2),
a withdrawal during the run (U-4), and a lock that must be recordable (U-18).

A build that uses a channel step resolves each reference once, on its first
attempt: the release it picked is stored with the build and served to every
later attempt, so a retry or a restart of one build runs one version of each
channel step, also after the channel offers a newer one.  A version withdrawn
while the build runs refuses the targets that have not started yet, naming
the withdrawal, without stopping the targets that are running.  A recipe lock
that cannot be written fails the run.
"""

import json
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from typing import Self

import pytest
import yaml
from libgbtest.buildrunner.buildtest import (
    AbstractBuildTest,
    BuildTestSpecification,
)
from libgbtest.buildrunner.utils import ExceptionRaisingThread
from libgbtest.catalogue import release_channel, release_step
from libgbtest.constants import GBTEST_USER_NAME

from gbcommon.catalogue.signing import public_key_fingerprint
from gbserver.buildrunner.buildrunner import BuildRunner
from gbserver.catalogue.channel_cache import ChannelCache
from gbserver.catalogue.channels_config import (
    SpaceChannel,
    parse_accepted_channels,
)
from gbserver.catalogue.recipe import lock_file_name
from gbserver.catalogue.settings import override_catalogue_settings
from gbserver.storage.stored_build import (
    StoredBuild,
    reopen_finished_build,
)
from gbserver.storage.stored_step_run import StoredStepRun
from gbserver.storage.stored_target_run import StoredTargetRun
from gbserver.types.deployment import GBServerDeploymentSettings
from gbserver.types.status import Status

# The Bash environment refuses to start outside STANDALONE.
pytestmark = [
    pytest.mark.standalone,
    pytest.mark.usefixtures("allow_bash_environment"),
]

_REPO_ROOT = Path(__file__).resolve().parents[3]
STEP = "eval/score"
SPACE = "chanbuild"
REF = f"acme:{STEP}@2"
STEP_URI = f"space://steps/{REF}"
WITHDRAWAL_REASON = "a security hold: the minor is pulled"


class _Channel:
    """A released channel a space subscribes to, and the space itself."""

    def __init__(self, tmp_path: Path) -> None:
        self.step = self._step_repo(tmp_path)
        self.channel = release_channel(tmp_path)
        self._publish(["2.3.0"])
        entry = {
            "name": self.channel.name,
            "uri": self.channel.uri,
            "keys": [self.channel.fingerprint],
            "gate": {"auto_admit": ">=2"},
        }
        self.accepted = parse_accepted_channels([entry])[0]
        self.cache = ChannelCache(tmp_path / "store")
        self.cache.refresh(self.accepted, [self.accepted])
        self.cache.update_space(SPACE, self.channel.name)
        self.settings = GBServerDeploymentSettings(
            catalogue_store_dir=str(tmp_path / "store"),
            accepted_channels=[entry],
        )
        self.space_dir = self._space_dir(tmp_path)

    @staticmethod
    def _step_repo(tmp_path: Path):
        """A step repo whose release carries a runnable bash implementation."""
        released = release_step(tmp_path, step=STEP, versions=())
        major = 2
        impl = released.work / STEP / f"bash-v{major}"
        impl.mkdir(parents=True, exist_ok=True)
        (impl / "step.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": STEP.rsplit("/", 1)[-1],
                    "version": "v1",
                    "type": "custom",
                    "implements": f"{STEP}@{major}",
                    "inputs": {"allow_unknown": True},
                    "environment_configs": {
                        "Bash": {
                            "launchers": {
                                "score": {
                                    "type": "nohup",
                                    "monitors": ["log_monitor"],
                                }
                            },
                            "monitors": {
                                "log_monitor": {"ref": "space://monitors/bash"}
                            },
                        }
                    },
                }
            )
        )
        scripts = impl / "bash_scripts" / "score"
        scripts.mkdir(parents=True)
        command = scripts / "command.sh"
        command.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'd="/tmp/gbchr_${GB_BUILD_ID}"\n'
            'mkdir -p "$d"\n'
            "# The t1 target of the withdrawal test waits until the test has\n"
            "# withdrawn the version, so the withdrawal lands while it runs.\n"
            'if [ "${LLMB_BASH_TARGET_NAME}" = "t1" ] && [ -f "$d/wait" ]; then\n'
            '  touch "$d/t1_running"\n'
            "i=0\n"
            'while [ ! -f "$d/release" ] && [ $i -lt 120 ]; do\n'
            "  sleep 1\n"
            "  i=$((i+1))\n"
            "done\n"
            "fi\n"
            "# Without the wait marker, the first execution of the t1 target\n"
            "# fails, so the build has a failed attempt whose later attempt\n"
            "# must reuse the recorded resolution.\n"
            'if [ "${LLMB_BASH_TARGET_NAME}" = "t1" ] && [ ! -f "$d/wait" ] && [ ! -f "$d/failed_once" ]; then\n'
            '  touch "$d/failed_once"\n'
            "  exit 1\n"
            "fi\n"
            'echo "${LLMB_BASH_TARGET_NAME}" >> "$d/runs"\n'
            'echo "GB_ARTIFACT_ID:results GB_ARTIFACT_PATH:$d/out_${LLMB_BASH_TARGET_NAME}"\n'
        )
        command.chmod(0o755)
        (impl / "marker.txt").write_text(f"{STEP}:2.3.0")
        released.release("2.3.0")
        return released

    def _publish(self, versions: list) -> None:
        self.channel.publish(
            self.channel.index(
                [self.step.repository_entry(steps={STEP: {"versions": versions}})]
            ),
            keys={
                public_key_fingerprint(
                    self.step.public_key.read_bytes()
                ): self.step.public_key
            },
        )

    @staticmethod
    def _space_dir(tmp_path: Path) -> Path:
        space_dir = tmp_path / "space"
        space_dir.mkdir(exist_ok=True)
        (space_dir / "space.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": SPACE,
                    "secret_manager": {"type": "local", "config": {}},
                    "base_uris": [(_REPO_ROOT / "configurations" / "assets").as_uri()],
                    "channels": [{"name": "acme"}],
                }
            )
        )
        return space_dir

    def offer(self, version: str) -> None:
        """Release ``version`` and move the space's accepted index to it."""
        self.step.release(version)
        self._publish(["2.3.0", version])
        self.cache.refresh(self.accepted, [self.accepted])
        self.cache.update_space(SPACE, self.channel.name)


def _target(name: str, binding: str = None) -> dict:
    """A target running the channel step, optionally binding another's output."""
    target = {
        "environment_uri": "space://environments/bash",
        "outputs": {"results": {"uri": "env://{{ binding.path }}", "type": "fileset"}},
        "steps": [{"step_uri": STEP_URI}],
    }
    if binding is not None:
        target["inputs"] = {"src": {"binding": binding}}
    return {name: target}


def _build_yaml(targets: dict) -> dict:
    return {
        "granite.build": {
            "name": "chan-resolution-build",
            # No target reuse: an env:// output of an earlier attempt is not
            # reusable across a restart (the env store is per-run), so every
            # target re-runs under the recorded resolution instead.
            "retries": {"max_retries": 0, "target_reuse_enabled": False},
            "targets": targets,
        }
    }


@pytest.mark.xdist_group(name="buildrunner_bash_channel_resolution")
class TestChannelResolutionBuilds(AbstractBuildTest):
    """Channel steps through the real BuildRunner on the Bash environment."""

    def setup_method(self, method):
        self.run_locally = True
        super().setup_method(method)

    def _run_build(
        self: Self,
        tmp_path: Path,
        targets: dict,
        space_uri: str,
        files: dict = None,
    ):
        """Store the build of ``targets``; return (build_id, stored build).

        ``files`` maps extra file names to content, written next to the
        build.yaml before the archive is taken (a recipe and its lock).
        """
        build_yaml = tmp_path / "build.yaml"
        build_yaml.write_text(yaml.safe_dump(_build_yaml(targets), sort_keys=False))
        for name, text in (files or {}).items():
            (tmp_path / name).write_text(text)
        spec = BuildTestSpecification(
            build_yaml=str(build_yaml),
            space_uri=space_uri,
            target_expectations=[],
            simulate_step_failure=False,
            space_name=SPACE,
        )
        space = self._check_and_setup_space(spec)
        stored_build = StoredBuild.create(
            name="test-channel-resolution",
            space_name=space.name,
            source_uri="",
            username=GBTEST_USER_NAME,
            build_yaml_path=spec.build_yaml,
            status=Status.PENDING,
        )
        build_id = stored_build.uuid
        self.storage.build_storage.add(stored_build)
        return build_id, stored_build

    def _start_runner(self: Self, stored_build: StoredBuild, space_uri: str):
        """Run a BuildRunner on ``stored_build`` in a thread; join it after."""
        runner = BuildRunner(stored_build, space_uri=space_uri, create_pr=False)
        thread = ExceptionRaisingThread(
            name="channel resolution build", target=runner.start_and_wait, args=()
        )
        thread.start()
        return thread

    def _step_catalogues(self: Self, build_id: str, target_name: str) -> list[dict]:
        """The channel lineage records of one target's step runs."""
        records = []
        for target in self.storage.target_storage.get_by_where(
            {"build_id": build_id, "name": target_name}
        ):
            assert isinstance(target, StoredTargetRun)
            for step in self.storage.step_storage.get_by_where(
                {"target_id": target.uuid}
            ):
                assert isinstance(step, StoredStepRun)
                raw = step.metadata.get("catalogue")
                if raw:
                    records.append(json.loads(raw))
        return records

    def test_a_restart_runs_the_resolution_the_first_attempt_picked(self, tmp_path):
        """A restart of a build runs the channel version its first run picked.

        The first attempt records the resolution with the build; the channel
        then offers a newer version, and the space moves to the new index.
        The restart serves the recorded resolution, so the re-run target
        runs 2.3.0, not the newer 2.4.0, and the record is not marked as
        locked.
        """
        channel = _Channel(tmp_path)
        build_id, stored_build = self._run_build(
            tmp_path,
            _target("t0") | _target("t1", binding="t0.results"),
            channel.space_dir.resolve().as_uri(),
        )

        with override_catalogue_settings(channel.settings):
            thread = self._start_runner(
                stored_build, channel.space_dir.resolve().as_uri()
            )
            try:
                # t0 succeeds, t1 fails on its first execution.
                self._wait_for_build_status(build_id, [Status.FAILED], 300)
            finally:
                thread.join(timeout=60)

        failed = self.storage.build_storage.get_by_uuid(build_id)
        assert isinstance(failed, StoredBuild)
        record = failed.channel_resolution
        assert list(record) == [REF], record
        entry = record[REF]
        assert set(entry) == {"version", "commit", "content_hash", "repository"}
        assert entry["version"] == "2.3.0"
        assert entry["repository"] == channel.step.uri

        # The channel gains 2.4.0 and the space moves to the new index.
        channel.offer("2.4.0")

        restarted = reopen_finished_build(self.storage.build_storage, failed)
        assert restarted is not None
        # A restart reopens the build as SUBMITTED for the BuildWatcher to
        # dispatch; this test drives the runner directly, so hand it over as
        # PENDING, the status a dispatched runner starts from.
        restarted = self.storage.build_storage.update_fields(
            build_id, {"status": Status.PENDING}
        )
        assert restarted is not None

        with override_catalogue_settings(channel.settings):
            thread = self._start_runner(restarted, channel.space_dir.resolve().as_uri())
            try:
                self._wait_for_build_status(build_id, [Status.SUCCESS], 300)
            finally:
                thread.join(timeout=60)

        records = self._step_catalogues(build_id, "t1") + self._step_catalogues(
            build_id, "t0"
        )
        assert records, "the re-run targets recorded no channel lineage"
        versions = {record["version"] for record in records}
        assert versions == {"2.3.0"}, versions
        # The recorded resolution pins without marking the build as locked.
        assert all(record["locked"] is False for record in records), records

    def test_a_withdrawn_stored_version_still_refuses_the_build(self, tmp_path):
        """A version withdrawn after the first attempt refuses the restart."""
        channel = _Channel(tmp_path)
        build_id, stored_build = self._run_build(
            tmp_path,
            _target("t0") | _target("t1", binding="t0.results"),
            channel.space_dir.resolve().as_uri(),
        )

        with override_catalogue_settings(channel.settings):
            thread = self._start_runner(
                stored_build, channel.space_dir.resolve().as_uri()
            )
            try:
                self._wait_for_build_status(build_id, [Status.FAILED], 300)
            finally:
                thread.join(timeout=60)

        channel.cache.withdraw(channel.channel.name, STEP, "2.3.0", WITHDRAWAL_REASON)
        restarted = reopen_finished_build(
            self.storage.build_storage,
            self.storage.build_storage.get_by_uuid(build_id),
        )
        assert restarted is not None
        # A restarted build has its PR, so the runner skips re-validation
        # and the build itself refuses the withdrawn stored version.  This
        # test drives the runner directly, so hand it over as PENDING, the
        # status a dispatched runner starts from.
        restarted = self.storage.build_storage.update_fields(
            build_id,
            {
                "status": Status.PENDING,
                "source_uri": "https://github.com/acme/eval/pull/1",
            },
        )
        assert restarted is not None

        with override_catalogue_settings(channel.settings):
            thread = self._start_runner(restarted, channel.space_dir.resolve().as_uri())
            try:
                self._wait_for_build_status(build_id, [Status.FAILED], 300)
            finally:
                thread.join(timeout=60)

        failed = self.storage.build_storage.get_by_uuid(build_id)
        assert isinstance(failed, StoredBuild)
        assert "withdrawn" in failed.failure_reason, failed.failure_reason
        assert WITHDRAWAL_REASON in failed.failure_reason, failed.failure_reason
        assert "start a new build" in failed.failure_reason, failed.failure_reason
        assert "update the lock" not in failed.failure_reason

    def test_a_version_withdrawn_while_the_build_runs_refuses_the_next_target(
        self, tmp_path
    ):
        """A withdrawal between two targets refuses the one that did not start.

        t0 finishes, t1 runs (and waits for the test), the version is
        withdrawn, and t2, which waits for t1's output, is then refused
        with the withdrawal reason.  t1, already running, is not stopped.
        """
        channel = _Channel(tmp_path)
        targets = (
            _target("t0")
            | _target("t1", binding="t0.results")
            | _target("t2", binding="t1.results")
        )
        build_id, stored_build = self._run_build(
            tmp_path, targets, channel.space_dir.resolve().as_uri()
        )
        work = Path(f"/tmp/gbchr_{build_id}")
        # Ask the t1 command to wait for the release file before it ends.
        work.mkdir(parents=True, exist_ok=True)
        (work / "wait").write_text("")

        with override_catalogue_settings(channel.settings):
            thread = self._start_runner(
                stored_build, channel.space_dir.resolve().as_uri()
            )
            try:
                # t1 is running: it waits for the release file below.
                self._wait_for_file(work / "t1_running", 300)
                channel.cache.withdraw(
                    channel.channel.name, STEP, "2.3.0", WITHDRAWAL_REASON
                )
                (work / "release").write_text("go\n")
                self._wait_for_build_status(build_id, [Status.FAILED], 300)
            finally:
                thread.join(timeout=60)

        failed = self.storage.build_storage.get_by_uuid(build_id)
        assert isinstance(failed, StoredBuild)
        assert "withdrew" in failed.failure_reason, failed.failure_reason
        assert WITHDRAWAL_REASON in failed.failure_reason, failed.failure_reason
        # t1, already running when the withdrawal landed, was not stopped.
        runs = {
            target.name: target.status
            for target in self.storage.target_storage.get_by_where(
                {"build_id": build_id}
            )
        }
        assert runs.get("t0") == Status.SUCCESS, runs
        assert runs.get("t1") == Status.SUCCESS, runs
        # t2 never started.
        assert "t2" not in runs, runs
        assert not (work / "out_t2").exists()

    def test_a_recipe_lock_that_cannot_be_written_fails_the_run(self, tmp_path):
        """A recipe lock the runner cannot record fails the run (U-18).

        The lock a restart serves comes from server-side storage; when it
        cannot be written, the run fails instead of continuing and trusting
        the client-controlled archive again on a restart.
        """
        from unittest.mock import patch

        from gbcommon.catalogue.lockfile import LockEntry, LockFile, dump_lock
        from gbserver.catalogue.channel_pool import ChannelPool

        channel = _Channel(tmp_path)
        pool = ChannelPool(
            SPACE, [SpaceChannel(name=channel.channel.name)], channel.cache
        )
        hit = pool.lookup(channel.channel.name, STEP, 2, "==2.3.0")
        entry = LockEntry(
            version=hit.version,
            commit=hit.commit,
            content_hash=hit.content_hash,
            repository=hit.repository,
        )
        build_id, stored_build = self._run_build(
            tmp_path,
            _target("t0"),
            channel.space_dir.resolve().as_uri(),
            files={
                "recipe.yaml": yaml.safe_dump(
                    {"name": "chan-smoke", "steps": {REF: "==2.3.0"}}
                ),
                lock_file_name("chan-smoke"): dump_lock(LockFile(steps={REF: entry})),
            },
        )

        with (
            override_catalogue_settings(channel.settings),
            patch(
                "gbserver.buildrunner.buildrunner.lock_record",
                side_effect=RuntimeError("the store is read-only"),
            ),
        ):
            thread = self._start_runner(
                stored_build, channel.space_dir.resolve().as_uri()
            )
            try:
                self._wait_for_build_status(build_id, [Status.FAILED], 300)
            finally:
                thread.join(timeout=60)

        failed = self.storage.build_storage.get_by_uuid(build_id)
        assert isinstance(failed, StoredBuild)
        assert failed.status == Status.FAILED, failed.status
        assert "the store is read-only" in failed.failure_reason

    def test_a_run_that_resolved_other_versions_than_a_concurrent_one_stops(
        self, tmp_path
    ):
        """Two runs of one build never go on with different versions."""
        channel = _Channel(tmp_path)
        build_id, stale = self._run_build(
            tmp_path, _target("t0"), channel.space_dir.resolve().as_uri()
        )
        runner = BuildRunner(
            stale, space_uri=channel.space_dir.resolve().as_uri(), create_pr=False
        )
        lineage = {
            "resolution": "channel",
            "channel": "acme",
            "step": STEP,
            "major": 2,
            "version": "2.3.0",
            "commit": "c",
            "content_hash": "h",
            "repository": "r",
        }
        entry = {k: lineage[k] for k in ("version", "commit", "content_hash")}
        entry["repository"] = "r"
        build = SimpleNamespace(
            targets={
                "t0": SimpleNamespace(
                    targetsteps=[SimpleNamespace(catalogue_lineage=lineage)]
                )
            }
        )
        record = runner._BuildRunner__record_channel_resolution
        store = self.storage.build_storage

        store.update_fields(
            build_id, {"channel_resolution": {REF: entry | {"version": "2.4.0"}}}
        )
        with pytest.raises(ValueError, match="another run of build"):
            record(build)

        store.update_fields(build_id, {"channel_resolution": {REF: entry}})
        record(build)

    @staticmethod
    def _wait_for_file(path: Path, timeout: float) -> None:
        """Wait until ``path`` exists, or fail naming it."""
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            if path.exists():
                return
            sleep(1)
        pytest.fail(f"{path} was not created within {timeout}s")
