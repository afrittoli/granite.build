#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Unit tests for gbmcp build tools."""

import json
from unittest.mock import MagicMock, patch

from gbmcp.tools.gbcli.build import build_start


class TestBuildStart:
    """Tests for the build_start tool's parameters."""

    def test_build_start_passes_parameters_through(self):
        """Test that params, tags and description are passed through."""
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
            )

            result_data = json.loads(result)
            assert result_data["uuid"] == "test-build-id"

            mock_client.build_start.assert_called_once()
            call_kwargs = mock_client.build_start.call_args.kwargs
            assert call_kwargs["space"] == "test-space"
            assert call_kwargs["params"] == ["key1=value1", "key2=value2"]
            assert call_kwargs["tags"] == ["tag1", "tag2"]
            assert call_kwargs["description"] == "Test build description"

    def test_build_start_defaults(self):
        """Test that omitted optional parameters default to empty values."""
        with patch("gbmcp.tools.gbcli.build.GBClient") as mock_client_class:
            mock_client = MagicMock()
            mock_client_class.Build.return_value = mock_client
            mock_client.build_start.return_value = {"uuid": "test-build-id"}

            build_yaml = "name: test-build\ntargets: {}\n"
            result = build_start(file_content=build_yaml, space="test-space")

            result_data = json.loads(result)
            assert result_data["uuid"] == "test-build-id"

            call_kwargs = mock_client.build_start.call_args.kwargs
            assert call_kwargs["space"] == "test-space"
            assert call_kwargs["params"] == []
            assert call_kwargs["tags"] == []
            assert call_kwargs["description"] == ""


if __name__ == "__main__":
    import pytest

    pytest.main([__file__, "-v"])
