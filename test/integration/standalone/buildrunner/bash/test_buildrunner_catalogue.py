# SPDX-License-Identifier: Apache-2.0

"""A build whose only copy of its step is in a released, signed catalogue.

The test releases ``eval/toy-accuracy`` (from demo/catalogue/repos/acme-eval-steps)
into a local bare git repo with a test key, pins it in a freshly written space
through ``git+file://``, and runs the build on the in-process Bash environment.
The space's ``base_uris`` have no copy of the step, and the server trusts the test
key only, so the build can run only if the catalogue was fetched by commit,
verified (record, tree, signature) and served.  The step's lineage metadata must
name the catalogue release and its signer.

Fixture: test-data/.../bash/catalogue-toy-accuracy/{build,buildtest}.yaml; the
space is generated per test because the pinned commit does not exist before the
release.  Nothing leaves the machine.
"""

import json
import shutil
import tempfile
from pathlib import Path

import pytest
import yaml
from libgbtest.buildrunner.buildtest import (
    AbstractYamlBuildRunnerTest,
    get_test_data_dir_for,
)
from libgbtest.catalogue import (
    REPO_ROOT,
    approve_release,
    git_approval_source,
    new_keypair,
    oci_entry,
    publish_release_oci,
    release_catalogue,
    release_catalogue_versions,
)
from libgbtest.oci import FakeRegistryServer

from gbcommon.types.constants import get_gb_home_dir
from gbserver.catalogue import override_catalogue_settings
from gbserver.types.deployment import CatalogueSignerConfig, GBServerDeploymentSettings

# These run the Bash environment in-process, which refuses to start outside
# STANDALONE; the test suite may run as a shared server.
pytestmark = [
    pytest.mark.standalone,
    pytest.mark.usefixtures("allow_bash_environment"),
]


class _CatalogueToyAccuracyBase(AbstractYamlBuildRunnerTest):
    """Release the toy catalogue, pin it in a fresh space, trust the test key.

    Subclasses set ``CONFIG`` (the step's config in build.yaml) and may change
    the expectations in ``_edit_spec``.
    """

    CONFIG: dict = {}
    #: Require an approval, signed by a second key, and publish one.
    REQUIRE_APPROVAL: bool = False
    #: Pin the release as an OCI artifact by digest, served by a fake
    #: registry on 127.0.0.1, instead of a git+file commit.
    OCI: bool = False
    #: Release 1.0.0 and 1.1.0, pin 1.1.0 in the space and add a recipe.yaml
    #: that pins eval/toy-accuracy@1 to 1.0.0.
    RECIPE: bool = False

    def _edit_spec(self, spec: dict) -> None:
        """Adjust the loaded buildtest.yaml before it is written."""

    def setup_method(self, method):
        """Release the catalogue, write the space and spec, trust the test key."""
        self._work = Path(tempfile.mkdtemp(prefix="gb-catalogue-it-"))
        recipe = None
        if self.RECIPE:
            releases = release_catalogue_versions(
                self._work, ["1.0.0", "1.1.0"], key_stem="acme-ci"
            )
            released, pinned = releases["1.1.0"], releases["1.0.0"]
            recipe = {
                "name": "eval-smoke",
                "catalogues": [
                    {
                        "name": "acme-eval",
                        "uri": pinned.uri,
                        "version": pinned.version,
                        "commit": pinned.commit,
                        "steps": ["eval/toy-accuracy@1"],
                    }
                ],
            }
        else:
            released = release_catalogue(self._work, key_stem="acme-ci")
        self._registry = None
        pin = released.entry("acme-eval")
        if self.OCI:
            self._registry = FakeRegistryServer().__enter__()
            digest = publish_release_oci(
                released, self._registry.url, "acme/eval-steps", self._work
            )
            pin = oci_entry(
                released, "acme-eval", self._registry.url, "acme/eval-steps", digest
            )
        space = self._work / "space"
        space.mkdir()
        (space / "space.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": "catalogue-test",
                    "secret_manager": {"type": "local", "config": {}},
                    # Environments and monitors only: no copy of the toy step.
                    "base_uris": [f"file://{REPO_ROOT / 'configurations' / 'assets'}"],
                    "catalogues": [pin],
                }
            )
        )
        fixture = get_test_data_dir_for(__file__) / "catalogue-toy-accuracy"
        self._spec_dir = self._work / "spec"
        self._spec_dir.mkdir()
        build = yaml.safe_load((fixture / "build.yaml").read_text())
        build["granite.build"]["targets"]["accuracy"]["steps"][0]["config"] = dict(
            self.CONFIG
        )
        (self._spec_dir / "build.yaml").write_text(yaml.safe_dump(build))
        if recipe is not None:
            # The whole spec dir becomes the build archive, as the CLI sends it.
            (self._spec_dir / "recipe.yaml").write_text(yaml.safe_dump(recipe))
        spec = yaml.safe_load((fixture / "buildtest.yaml").read_text())
        spec["space_uri"] = f"file://{space}"
        self._edit_spec(spec)
        (self._spec_dir / "buildtest.yaml").write_text(yaml.safe_dump(spec))
        approval_settings: dict = {}
        record_sources = released.record_sources()
        if self.REQUIRE_APPROVAL:
            security = new_keypair(self._work, "org-security")
            approvals = self._work / "approvals.git"
            approve_release(released, security, approvals, path="approvals")
            record_sources = git_approval_source(released, approvals, "approvals")
            approval_settings = dict(
                catalogue_require_approval=True,
                catalogue_approvers=[
                    CatalogueSignerConfig(
                        name="org-security", public_key_file=str(security[1])
                    )
                ],
            )
        self._settings = override_catalogue_settings(
            GBServerDeploymentSettings(
                catalogues_enabled=True,
                catalogue_store_dir=str(self._work / "store"),
                catalogue_allowed_hosts=["localhost", "127.0.0.1"],
                catalogue_trusted_signers=[
                    CatalogueSignerConfig(
                        name="acme-ci", public_key_file=str(released.public_key)
                    )
                ],
                catalogue_record_sources=[record_sources],
                **approval_settings,
            )
        )
        self._settings.__enter__()
        super().setup_method(method)

    def teardown_method(self, method):
        """Restore the server settings and remove the scratch dir."""
        try:
            super().teardown_method(method)
        finally:
            self._settings.__exit__(None, None, None)
            if self._registry is not None:
                self._registry.__exit__(None, None, None)
            shutil.rmtree(self._work, ignore_errors=True)

    def _get_yaml_spec_dir(self) -> Path:
        """Return the generated dir holding build.yaml and buildtest.yaml."""
        return self._spec_dir


@pytest.mark.xdist_group(name="buildtest_local")
class TestBuildRunnerCatalogueToyAccuracy(_CatalogueToyAccuracyBase):
    """eval/toy-accuracy@1 resolved from a pinned, signed, git+file catalogue.

    The configured values reach the step as GB_CONFIG_LIMIT and
    GB_CONFIG_THRESHOLD; the step writes them into its results.json.
    """

    CONFIG = {"limit": 20, "threshold": 0.7}

    def _verify_build_results(self, build_ids, test_spec, tested_class, test_cancel):
        """Check the build, then the values the step wrote into results.json."""
        super()._verify_build_results(build_ids, test_spec, tested_class, test_cancel)
        if test_cancel:
            return
        # The bash environment's default workspace (no workspace.output_dir).
        workdir = Path(get_gb_home_dir()) / "workdir"
        for build_id in build_ids:
            found = sorted(
                workdir.glob(f"llm-build-{build_id}/**/results/results.json")
            )
            assert found, f"no results.json for build {build_id} under {workdir}"
            report = json.loads(found[-1].read_text())
            assert report["limit"] == self.CONFIG["limit"], report
            assert report["threshold"] == self.CONFIG["threshold"], report


@pytest.mark.xdist_group(name="buildtest_local")
class TestBuildRunnerCatalogueToyAccuracyInvalidConfig(_CatalogueToyAccuracyBase):
    """limit: 0 is below the definition's minimum: validation fails before launch."""

    CONFIG = {"limit": 0}

    def _edit_spec(self, spec: dict) -> None:
        """No target runs: the build is invalid."""
        spec["expected_status"] = "invalid"
        spec["targets"] = []
        spec["target_expectations"] = []

    def _verify_build_results(self, build_ids, test_spec, tested_class, test_cancel):
        """Check the build is invalid, names the field, and launched nothing."""
        super()._verify_build_results(build_ids, test_spec, tested_class, test_cancel)
        workdir = Path(get_gb_home_dir()) / "workdir"
        for build_id in build_ids:
            events = self.storage.event_storage.get_sorted_build_events(
                build_id=build_id
            )
            text = " ".join(repr(e) for e in events)
            assert "config.limit" in text and "minimum of 1" in text, text[-2000:]
            assert not list(
                workdir.glob(f"llm-build-{build_id}")
            ), f"build {build_id} launched a job"


@pytest.mark.xdist_group(name="buildtest_local")
class TestBuildRunnerCatalogueToyAccuracyApproved(TestBuildRunnerCatalogueToyAccuracy):
    """The same build on a server that requires approvals: the release is
    approved by a second key, published in a git approvals repo."""

    REQUIRE_APPROVAL = True

    def _verify_build_results(self, build_ids, test_spec, tested_class, test_cancel):
        """Check the build, then that the stored verification has the approval."""
        super()._verify_build_results(build_ids, test_spec, tested_class, test_cancel)
        results = sorted((self._work / "store").glob("*/*/*.meta/*.record.json"))
        assert results, "no stored verification result"
        stored = json.loads(results[0].read_text())
        assert stored["approval"] == "approved", stored
        assert stored["approver"] == "org-security", stored


@pytest.mark.xdist_group(name="buildtest_local")
class TestBuildRunnerCatalogueToyAccuracyOci(TestBuildRunnerCatalogueToyAccuracy):
    """The same build with the catalogue pinned as an OCI artifact by digest,
    pulled over HTTP from a fake registry on 127.0.0.1."""

    OCI = True

    def _verify_build_results(self, build_ids, test_spec, tested_class, test_cancel):
        """Check the build, then that the store holds the tree under its digest."""
        super()._verify_build_results(build_ids, test_spec, tested_class, test_cancel)
        assert self._registry is not None and self._registry.registry.log
        trees = sorted((self._work / "store").glob("shared/*/sha256-*"))
        assert [t for t in trees if t.is_dir() and not t.name.endswith(".meta")]
        bundles = sorted((self._work / "store").glob("shared/*/*.meta/bundle.json"))
        assert bundles, "no stored bundle"


@pytest.mark.xdist_group(name="buildtest_local")
class TestBuildRunnerCatalogueToyAccuracyRecipe(TestBuildRunnerCatalogueToyAccuracy):
    """The space pins acme-eval 1.1.0; the build's recipe.yaml pins
    eval/toy-accuracy@1 to 1.0.0, which serves the step and its lineage."""

    RECIPE = True

    def _edit_spec(self, spec: dict) -> None:
        """Expect lineage of the recipe's release (keys are sorted in it)."""
        step = spec["target_expectations"][0]["expected_steps"][0]
        step["metadata_matches"] = {
            "catalogue": '.*"pinned_by": "recipe".*"name": "eval-smoke".*'
            '"space_version": "1.1.0".*"version": "1.0.0".*'
        }
