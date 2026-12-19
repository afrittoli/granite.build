#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""CLI-level tests for the ``--catalogue`` / ``--disambiguate-by-commit``
flags of ``gb build start`` and ``gb build validate`` (NS-4 part 3).

The good-flag tests patch the service entry point the client calls, so the
assertions cover what the command wired through; the bad-flag tests run the
real service, whose strict parse fails before any server contact.
"""

from contextlib import contextmanager
from unittest import mock

import pytest
from click.testing import CliRunner

from gbcli.commands.command_build import cli

pytestmark = pytest.mark.standalone

_BUILD_YAML = "granite.build:\n  name: test-build\n  targets: {}\n"


def _invoke(args):
    """Run the build group with CliRunner, capturing stderr separately."""
    return CliRunner(mix_stderr=False).invoke(cli, args)


@contextmanager
def _cli_patches():
    """Patch the command module's config and token lookups (no auth needed)."""
    config = mock.MagicMock()
    config.has_github = False
    config.web_ui_url = "http://127.0.0.1:1234"
    with mock.patch(
        "gbcli.commands.command_build.cli_config", return_value=config
    ), mock.patch(
        "gbcli.commands.command_build.get_user_token", return_value="token"
    ):
        yield


@pytest.fixture
def build_yaml(tmp_path):
    path = tmp_path / "build.yaml"
    path.write_text(_BUILD_YAML, encoding="utf-8")
    return path


# --- gb build start: good flags reach the service ---


def test_start_passes_catalogue_flags_to_service(build_yaml):
    """--catalogue (repeatable) and --disambiguate-by-commit reach the service."""
    with _cli_patches(), mock.patch(
        "gbcli.commands.command_build.GBClient"
    ) as gbclient:
        service = gbclient.Build.return_value.build_start
        service.return_value = "build-id-1"
        result = _invoke(
            [
                "start",
                "-f",
                str(build_yaml),
                "--catalogue",
                "acme-eval=acme2",
                "--catalogue",
                "other=git+https://example.com/org/repo.git",
                "--disambiguate-by-commit",
                "--skip-version-check",
            ]
        )
    assert result.exit_code == 0, result.output
    kwargs = service.call_args.kwargs
    assert kwargs["catalogues"] == (
        "acme-eval=acme2",
        "other=git+https://example.com/org/repo.git",
    )
    assert kwargs["disambiguate_by_commit"] is True
    # The with_step plumbing is untouched by the new flags.
    assert kwargs["with_steps"] == ()


def test_start_without_catalogue_flags(build_yaml):
    """Without the flags the service gets empty mappings and no by-commit."""
    with _cli_patches(), mock.patch(
        "gbcli.commands.command_build.GBClient"
    ) as gbclient:
        service = gbclient.Build.return_value.build_start
        service.return_value = "build-id-1"
        result = _invoke(
            ["start", "-f", str(build_yaml), "--skip-version-check"]
        )
    assert result.exit_code == 0, result.output
    kwargs = service.call_args.kwargs
    assert kwargs["catalogues"] == ()
    assert kwargs["disambiguate_by_commit"] is False


# --- gb build start: bad flags fail before any server contact ---


@pytest.mark.parametrize(
    "flags",
    [
        # missing '='
        ["acme-eval"],
        # empty namespace
        ["=acme2"],
        # empty target
        ["acme-eval="],
        # invalid namespace
        ["Acme_Eval=acme2"],
        # reserved default-catalogue namespace
        ["gb=acme2"],
        # invalid target
        ["acme-eval=not a target"],
    ],
)
def test_start_rejects_malformed_catalogue_flag(build_yaml, flags):
    """A malformed --catalogue value exits 1 with the parse reason."""
    with _cli_patches():
        result = _invoke(
            ["start", "-f", str(build_yaml), "--skip-version-check"]
            + sum([["--catalogue", f] for f in flags], [])
        )
    assert result.exit_code == 1
    assert "--catalogue" in result.stderr


def test_start_rejects_duplicate_namespace(build_yaml):
    """Mapping one namespace twice exits 1."""
    with _cli_patches():
        result = _invoke(
            [
                "start",
                "-f",
                str(build_yaml),
                "--skip-version-check",
                "--catalogue",
                "acme-eval=acme1",
                "--catalogue",
                "acme-eval=acme2",
            ]
        )
    assert result.exit_code == 1
    assert "mapped twice" in result.stderr


# --- gb build validate ---


def test_validate_passes_catalogue_flags_to_service(build_yaml):
    """--catalogue and --disambiguate-by-commit reach the validate service."""
    with _cli_patches(), mock.patch(
        "gbcli.commands.command_build.GBClient"
    ) as gbclient:
        service = gbclient.Build.return_value.build_validate
        service.return_value = ("build-id-1", {})
        result = _invoke(
            [
                "validate",
                "-f",
                str(build_yaml),
                "--catalogue",
                "acme-eval=acme2",
                "--disambiguate-by-commit",
                "--skip-version-check",
            ]
        )
    assert result.exit_code == 0, result.output
    kwargs = service.call_args.kwargs
    assert kwargs["catalogues"] == ("acme-eval=acme2",)
    assert kwargs["disambiguate_by_commit"] is True


def test_validate_rejects_malformed_catalogue_flag(build_yaml):
    """A malformed --catalogue value exits 1 with the parse reason."""
    with _cli_patches():
        result = _invoke(
            [
                "validate",
                "-f",
                str(build_yaml),
                "--skip-version-check",
                "--catalogue",
                "acme-eval",
            ]
        )
    assert result.exit_code == 1
    assert "--catalogue" in result.stderr


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
