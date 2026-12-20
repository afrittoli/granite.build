#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The demo channel indexes list the demo step repositories' steps.

Parses the ``channel.yaml`` files under ``demo/catalogue/channels`` with the
channel index loader and checks that every step they name exists in the demo
repository they point at, at a version the entry distributes.
"""

from pathlib import Path

import pytest

from gbcommon.catalogue.channel import load_channel_index
from gbcommon.catalogue.definition import StepDefinition, load_definition
from libgbtest.catalogue import REPO_ROOT

CHANNELS_DIR = REPO_ROOT / "demo" / "catalogue" / "channels"
DEMO_REPOS = REPO_ROOT / "demo" / "catalogue" / "repos"

#: The demo's public git host (see demo/catalogue/bin/lib.sh); the only host a
#: channel repository URI may name.
DEMO_GIT_URL = "http://127.0.0.1:3001"


def _demo_repo_dir(uri: str) -> Path:
    """The demo repository directory a channel repository URI points at."""
    assert uri.startswith(f"{DEMO_GIT_URL}/"), f"{uri} is not a demo git URL"
    org, _, repo = uri.rstrip("/").removeprefix(f"{DEMO_GIT_URL}/").rpartition("/")
    return DEMO_REPOS / f"{org}-{repo.removesuffix('.git')}"


def _step_definitions(repo_dir: Path) -> dict[str, StepDefinition]:
    """The repository's step definitions, by step name."""
    definitions = {}
    for path in sorted(repo_dir.rglob("definition.yaml")):
        definition = load_definition(path)
        definitions[definition.name] = definition
    return definitions


@pytest.mark.parametrize("channel", ["acme", "gb"])
def test_demo_channel_lists_the_repo_steps(channel: str) -> None:
    index = load_channel_index(CHANNELS_DIR / channel)
    assert index.channel == channel
    assert index.repositories, f"channel {channel} lists no repository"
    for repo in index.repositories:
        definitions = _step_definitions(_demo_repo_dir(repo.uri))
        for name, entry in repo.steps.items():
            assert name in definitions, f"{name} is not a step of {repo.uri}"
            version = definitions[name].version
            assert version is not None, f"{name} carries no version"
            assert entry.matches(version), (
                f"channel {channel} does not distribute {name} {version}"
            )
