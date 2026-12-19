#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Unit tests for gbmcp build tools."""

import json
from unittest.mock import MagicMock, patch

import pytest

from gbmcp.tools.gbcli.build import build_start


class TestBuildStartWithStep:
    """Tests for the build_start tool's with_step parameter."""

    def test_with_step_parameter_accepted(self):
        """Test that with_step parameter is accepted and passed through."""
        with patch("gbmcp.tools.gbcli.build.GBClient") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.Build.return_value = mock_client
            mock_client.build_start.return_value = {"uuid": "test-build-id"}

            build_yaml = "name: test-build\ntargets: {}\n"
            result = build_start(
                file_content=build_yaml,
                space="test-space",
                with_step=["eval/toy-accuracy=file:///work/acme"],
            )

            # Verify the result
            result_data = json.loads(result)
            assert result_data["uuid"] == "test-build-id"

            # Verify GBClient.Build.build_start was called with with_steps
            mock_client.build_start.assert_called_once()
            call_kwargs = mock_client.build_start.call_args.kwargs
            assert call_kwargs["with_steps"] == ["eval/toy-accuracy=file:///work/acme"]
            assert call_kwargs["space"] == "test-space"
            assert call_kwargs["params"] == []
            assert call_kwargs["tags"] == []
            assert call_kwargs["description"] == ""

    def test_with_step_multiple_values(self):
        """Test that multiple with_step values are passed through."""
        with patch("gbmcp.tools.gbcli.build.GBClient") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.Build.return_value = mock_client
            mock_client.build_start.return_value = {"uuid": "test-build-id"}

            build_yaml = "name: test-build\ntargets: {}\n"
            result = build_start(
                file_content=build_yaml,
                with_step=[
                    "eval/toy-accuracy=file:///work/acme",
                    "eval/toy-latency=git+https://github.com/org/repo.git@main",
                ],
            )

            result_data = json.loads(result)
            assert result_data["uuid"] == "test-build-id"

            call_kwargs = mock_client.build_start.call_args.kwargs
            assert call_kwargs["with_steps"] == [
                "eval/toy-accuracy=file:///work/acme",
                "eval/toy-latency=git+https://github.com/org/repo.git@main",
            ]

    def test_without_with_step_works(self):
        """Test that build_start works without with_step parameter."""
        with patch("gbmcp.tools.gbcli.build.GBClient") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.Build.return_value = mock_client
            mock_client.build_start.return_value = {"uuid": "test-build-id"}

            build_yaml = "name: test-build\ntargets: {}\n"
            result = build_start(file_content=build_yaml, space="test-space")

            result_data = json.loads(result)
            assert result_data["uuid"] == "test-build-id"

            call_kwargs = mock_client.build_start.call_args.kwargs
            assert call_kwargs["with_steps"] == []
            assert call_kwargs["space"] == "test-space"

    def test_with_step_none_treated_as_empty(self):
        """Test that None with_step is treated as empty list."""
        with patch("gbmcp.tools.gbcli.build.GBClient") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.Build.return_value = mock_client
            mock_client.build_start.return_value = {"uuid": "test-build-id"}

            build_yaml = "name: test-build\ntargets: {}\n"
            result = build_start(file_content=build_yaml, with_step=None)

            result_data = json.loads(result)
            assert result_data["uuid"] == "test-build-id"

            call_kwargs = mock_client.build_start.call_args.kwargs
            assert call_kwargs["with_steps"] == []

    def test_build_start_passes_other_parameters(self):
        """Test that other parameters (params, tags, description) are passed through."""
        with patch("gbmcp.tools.gbcli.build.GBClient") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.Build.return_value = mock_client
            mock_client.build_start.return_value = {"uuid": "test-build-id"}

            build_yaml = "name: test-build\ntargets: {}\n"
            result = build_start(
                file_content=build_yaml,
                space="test-space",
                params=["key1=value1", "key2=value2"],
                tags=["tag1", "tag2"],
                description="Test build description",
                with_step=["eval/toy-accuracy=file:///work/acme"],
            )

            result_data = json.loads(result)
            assert result_data["uuid"] == "test-build-id"

            call_kwargs = mock_client.build_start.call_args.kwargs
            assert call_kwargs["params"] == ["key1=value1", "key2=value2"]
            assert call_kwargs["tags"] == ["tag1", "tag2"]
            assert call_kwargs["description"] == "Test build description"
            assert call_kwargs["with_steps"] == ["eval/toy-accuracy=file:///work/acme"]


class TestBuildStartCatalogue:
    """Tests for the build_start tool's catalogue mapping parameters."""

    def test_catalogue_parameter_accepted(self):
        """Test that the catalogue parameter is accepted and passed through."""
        with patch("gbmcp.tools.gbcli.build.GBClient") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.Build.return_value = mock_client
            mock_client.build_start.return_value = {"uuid": "test-build-id"}

            build_yaml = "name: test-build\ntargets: {}\n"
            result = build_start(
                file_content=build_yaml,
                space="test-space",
                catalogue=["acme-eval=acme2"],
                disambiguate_by_commit=True,
            )

            result_data = json.loads(result)
            assert result_data["uuid"] == "test-build-id"

            call_kwargs = mock_client.build_start.call_args.kwargs
            assert call_kwargs["catalogues"] == ["acme-eval=acme2"]
            assert call_kwargs["disambiguate_by_commit"] is True

    def test_catalogue_none_treated_as_empty(self):
        """Test that None catalogue is treated as an empty list."""
        with patch("gbmcp.tools.gbcli.build.GBClient") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.Build.return_value = mock_client
            mock_client.build_start.return_value = {"uuid": "test-build-id"}

            build_yaml = "name: test-build\ntargets: {}\n"
            result = build_start(file_content=build_yaml)

            result_data = json.loads(result)
            assert result_data["uuid"] == "test-build-id"

            call_kwargs = mock_client.build_start.call_args.kwargs
            assert call_kwargs["catalogues"] == []
            assert call_kwargs["disambiguate_by_commit"] is False


if __name__ == "__main__":
    pytest.main([__file__, "-v"])