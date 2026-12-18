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

import shutil
import tempfile
from pathlib import Path

import pytest
import yaml
from libgbtest.buildrunner.buildtest import (
    AbstractYamlBuildRunnerTest,
    get_test_data_dir_for,
)
from libgbtest.catalogue import REPO_ROOT, release_catalogue

from gbserver.catalogue import override_catalogue_settings
from gbserver.types.deployment import CatalogueSignerConfig, GBServerDeploymentSettings

# These run the Bash environment in-process, which refuses to start outside
# STANDALONE; the test suite may run as a shared server.
pytestmark = [
    pytest.mark.standalone,
    pytest.mark.usefixtures("allow_bash_environment"),
]


@pytest.mark.xdist_group(name="buildtest_local")
class TestBuildRunnerCatalogueToyAccuracy(AbstractYamlBuildRunnerTest):
    """eval/toy-accuracy@1 resolved from a pinned, signed, git+file catalogue."""

    def setup_method(self, method):
        """Release the catalogue, write the space and spec, trust the test key."""
        self._work = Path(tempfile.mkdtemp(prefix="gb-catalogue-it-"))
        released = release_catalogue(self._work, key_stem="acme-ci")
        space = self._work / "space"
        space.mkdir()
        (space / "space.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": "catalogue-test",
                    "secret_manager": {"type": "local", "config": {}},
                    # Environments and monitors only: no copy of the toy step.
                    "base_uris": [f"file://{REPO_ROOT / 'configurations' / 'assets'}"],
                    "catalogues": [released.entry("acme-eval")],
                }
            )
        )
        fixture = get_test_data_dir_for(__file__) / "catalogue-toy-accuracy"
        self._spec_dir = self._work / "spec"
        self._spec_dir.mkdir()
        shutil.copy(fixture / "build.yaml", self._spec_dir / "build.yaml")
        spec = yaml.safe_load((fixture / "buildtest.yaml").read_text())
        spec["space_uri"] = f"file://{space}"
        (self._spec_dir / "buildtest.yaml").write_text(yaml.safe_dump(spec))
        self._settings = override_catalogue_settings(
            GBServerDeploymentSettings(
                catalogues_enabled=True,
                catalogue_store_dir=str(self._work / "store"),
                catalogue_allowed_hosts=["localhost"],
                catalogue_trusted_signers=[
                    CatalogueSignerConfig(
                        name="acme-ci", public_key_file=str(released.public_key)
                    )
                ],
                catalogue_record_sources=[released.record_sources()],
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
            shutil.rmtree(self._work, ignore_errors=True)

    def _get_yaml_spec_dir(self) -> Path:
        """Return the generated dir holding build.yaml and buildtest.yaml."""
        return self._spec_dir
