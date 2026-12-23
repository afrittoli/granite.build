#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""GET /api/v1/deployment-config: unauthenticated, built from settings + auth mode."""

import logging
from pathlib import Path

import pytest
import yaml

from gbcommon.types.deploymentconfig import DeploymentConfig
from gbserver.api.auth import _is_public_path
from gbserver.api.deployment_config import build_deployment_config
from gbserver.types.deployment import load_deployment_settings

REPO_ROOT = Path(__file__).resolve().parents[3]

pytestmark = pytest.mark.standalone


@pytest.mark.parametrize(
    "auth_mode,providers",
    [
        ("apikey", ["apikey"]),
        ("github", ["github"]),
        ("oidc", ["sso"]),
        ("multi", ["sso", "github"]),
    ],
)
def test_providers_follow_the_auth_mode(auth_mode, providers):
    cfg = build_deployment_config(
        load_deployment_settings(environ={}),
        auth_mode=auth_mode,
        standalone=False,
        lakehouse_environment=None,
    )
    assert cfg.auth.providers == providers
    assert cfg.auth.default_provider == providers[0]


def test_shared_document():
    settings = load_deployment_settings(
        environ={
            "GBSERVER_DEPLOYMENT_NAME": "team-a",
            "GBSERVER_MODE": "shared",
            "GBSERVER_WEB_UI_URL": "https://ui.example.com",
            "GBSERVER_HF_ENTERPRISE_ORGANIZATIONS": "org-a",
            "GBSERVER_ASSETS_REPO_URL": "https://git.example.com/org/assets.git",
        },
    )
    cfg = build_deployment_config(
        settings, auth_mode="github", standalone=False, lakehouse_environment="PROD"
    )
    assert (cfg.deployment.name, cfg.deployment.mode) == ("team-a", "shared")
    assert cfg.auth.requires_token and cfg.auth.github_domain
    assert cfg.spaces.source == "github"
    assert cfg.spaces.assets_repo == "https://git.example.com/org/assets.git"
    assert cfg.web_ui_url == "https://ui.example.com"
    assert cfg.huggingface.enterprise_organizations == ["org-a"]
    assert cfg.lakehouse.environment == "PROD"


def test_standalone_document():
    cfg = build_deployment_config(
        load_deployment_settings(environ={}),
        auth_mode="apikey",
        standalone=True,
        lakehouse_environment="",
    )
    assert cfg.is_standalone and cfg.lakehouse is None
    assert cfg.auth.requires_token is False and cfg.auth.github_domain is None
    assert cfg.spaces.source == "server"


class TestEnterpriseOrganizations:
    """The CLI's Enterprise HF org list comes from the server."""

    def _cfg(self, environ, standalone):
        return build_deployment_config(
            load_deployment_settings(environ=environ),
            auth_mode="apikey",
            standalone=standalone,
            lakehouse_environment=None,
        )

    def test_standalone_advertises_the_bundled_hf_store_list(self):
        import yaml

        from gbserver.types.constants import find_configurations_root

        store = find_configurations_root() / "assets/assetstores/hf/store.yaml"
        expected = yaml.safe_load(store.read_text())["config"][
            "enterprise_organizations"
        ]
        cfg = self._cfg({}, standalone=True)
        assert cfg.huggingface.enterprise_organizations == expected

    def test_setting_wins(self):
        env = {"GBSERVER_HF_ENTERPRISE_ORGANIZATIONS": "[]"}
        assert (
            self._cfg(env, standalone=True).huggingface.enterprise_organizations == []
        )

    def test_shared_unset_means_every_org(self):
        assert (
            self._cfg({}, standalone=False).huggingface.enterprise_organizations is None
        )


def test_route_is_public_and_round_trips():
    from fastapi.testclient import TestClient

    from gbserver.api.root_api import root_api

    assert _is_public_path("/api/v1/deployment-config")
    response = TestClient(root_api).get("/api/v1/deployment-config")
    assert response.status_code == 200
    assert DeploymentConfig.model_validate(response.json()).schema_version == 1


def test_unknown_catalogue_keys_warn(tmp_path, caplog):
    """An old chart key is ignored, but the operator is told."""
    config = tmp_path / "deployment.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "accepted_channels": [],
                "catalogue_trusted_signers": [],
                "catalogue_policy": "fail",
            }
        )
    )
    with caplog.at_level(logging.WARNING):
        settings = load_deployment_settings(
            environ={"GBSERVER_DEPLOYMENT_CONFIG": str(config)}
        )

    assert settings.accepted_channels == []
    messages = [record.getMessage() for record in caplog.records]
    assert any("catalogue_trusted_signers" in message for message in messages)
    assert any("catalogue_policy" in message for message in messages)
    assert not any("'accepted_channels'" in message for message in messages)


def test_chart_catalogue_values_load_as_deployment_settings(tmp_path):
    """The chart's catalogue values map to settings the server reads.

    helm is not needed: the values file names the server's YAML keys
    (acceptedChannels -> accepted_channels, channelMirrors ->
    channel_mirrors), and stepSources is the GBSERVER_STEP_SOURCES value.
    """
    values = yaml.safe_load((REPO_ROOT / "k8s/chart/values.yaml").read_text())
    catalogues = values["catalogues"]
    assert set(catalogues) == {
        "acceptedChannels",
        "channelMirrors",
        "configCoercion",
        "localRecipes",
        "spaceSteps",
        "stepSources",
        "storeDir",
    }
    rendered = {
        "accepted_channels": [
            {
                "name": "acme",
                "uri": "https://github.com/acme/channel.git",
                "keys": ["ab" * 32],
            }
        ],
        "channel_mirrors": [
            {"from": "https://github.com/acme", "to": "https://mirror.example/acme"}
        ],
    }
    config = tmp_path / "deployment.yaml"
    config.write_text(yaml.safe_dump(rendered))
    settings = load_deployment_settings(
        environ={
            "GBSERVER_DEPLOYMENT_CONFIG": str(config),
            "GBSERVER_STEP_SOURCES": catalogues["stepSources"],
            "GBSERVER_CATALOGUE_SPACE_STEPS": catalogues["spaceSteps"],
            "GBSERVER_CATALOGUE_LOCAL_RECIPES": catalogues["localRecipes"],
            "GBSERVER_CATALOGUE_CONFIG_COERCION": catalogues["configCoercion"],
        }
    )

    assert settings.accepted_channels[0]["name"] == "acme"
    assert settings.channel_mirrors[0]["from"] == "https://github.com/acme"
    assert settings.step_sources == "any"
