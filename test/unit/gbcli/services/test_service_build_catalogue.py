#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Service-level tests for the ``--catalogue`` flags of ``gb build start``
(NS-4 part 3): the parsed mappings travel in the build archive as
``gb-catalogue-mappings.yaml``, the way ``--with-step`` overrides do.
"""

import base64
import io
import zipfile
from unittest import mock

import pytest
import yaml

from gbcli.services import service_build
from gbcommon.catalogue.mappings import CATALOGUE_MAPPINGS_FILE

pytestmark = pytest.mark.standalone

_BUILD_YAML = "granite.build:\n  name: test-build\n  targets: {}\n"


@pytest.fixture
def build_yaml(tmp_path):
    path = tmp_path / "build.yaml"
    path.write_text(_BUILD_YAML, encoding="utf-8")
    return path


def _submit_build_start(build_yaml, tmp_path, catalogues=(), by_commit=False):
    """Run service build_start with the server contact mocked out.

    Returns the (mock) submit_build call, whose ``build_archive`` kwarg holds
    the archive the CLI would upload.
    """
    config = mock.MagicMock()
    config.capabilities.build_update = True
    config.api_key_only = False
    user = mock.MagicMock(login="user")
    with mock.patch(
        "gbcli.services.service_build.cli_config", return_value=config
    ), mock.patch(
        "gbcli.services.service_build.get_user", return_value=user
    ), mock.patch(
        "gbcli.services.service_build.resolve_space",
        return_value={"name": "default", "git_repo_uri": "https://example.com/s"},
    ), mock.patch(
        "gbcli.services.service_build.create_if_not_dir_local_build_cache",
        return_value=str(tmp_path),
    ), mock.patch(
        "gbcli.services.service_build.make_gbserver_call",
        side_effect=lambda fn, *a, **k: fn(),
    ), mock.patch(
        "gbcli.services.service_build.submit_build"
    ) as submit:
        build_id = service_build.build_start(
            "token",
            True,
            str(build_yaml),
            "default",
            [],
            True,  # skip_validation
            None,
            (),
            "",
            [],
            None,
            catalogues=catalogues,
            disambiguate_by_commit=by_commit,
        )
    assert build_id == submit.return_value["build_id"]
    return submit


def _archive_files(submit):
    """The {name: text} entries of the archive submit_build received."""
    archive = submit.call_args.kwargs["build_archive"]
    raw = base64.b64decode(archive)
    with zipfile.ZipFile(io.BytesIO(raw)) as zipf:
        return {
            name: zipf.read(name).decode("utf-8") for name in zipf.namelist()
        }


def test_build_start_writes_mappings_file_into_archive(build_yaml, tmp_path):
    """--catalogue flags land in the archive as gb-catalogue-mappings.yaml."""
    submit = _submit_build_start(
        build_yaml,
        tmp_path,
        catalogues=["acme-eval=acme2", "other=git+https://example.com/o/r.git"],
        by_commit=True,
    )
    files = _archive_files(submit)
    assert CATALOGUE_MAPPINGS_FILE in files
    data = yaml.safe_load(files[CATALOGUE_MAPPINGS_FILE])
    assert data == {
        "mappings": {
            "acme-eval": "acme2",
            "other": "git+https://example.com/o/r.git",
        },
        "by_commit": True,
    }


def test_build_start_without_flags_writes_no_mappings_file(build_yaml, tmp_path):
    """Without --catalogue/--disambiguate-by-commit no file is added."""
    submit = _submit_build_start(build_yaml, tmp_path)
    files = _archive_files(submit)
    assert CATALOGUE_MAPPINGS_FILE not in files


def test_build_start_by_commit_only_writes_mappings_file(build_yaml, tmp_path):
    """--disambiguate-by-commit alone still records the build's choice."""
    submit = _submit_build_start(build_yaml, tmp_path, by_commit=True)
    files = _archive_files(submit)
    assert CATALOGUE_MAPPINGS_FILE in files
    data = yaml.safe_load(files[CATALOGUE_MAPPINGS_FILE])
    assert data == {"mappings": {}, "by_commit": True}


def test_build_start_malformed_flag_fails_before_server_contact(build_yaml):
    """A malformed --catalogue value reports the reason and submits nothing."""
    errors = []

    def callback(callback_event, callback_args):
        if callback_event == "error":
            errors.append(callback_args.get("reason", ""))

    with mock.patch(
        "gbcli.services.service_build.submit_build"
    ) as submit, mock.patch(
        "gbcli.services.service_build.make_gbserver_call"
    ) as call:
        result = service_build.build_start(
            "token",
            True,
            str(build_yaml),
            "default",
            [],
            True,
            None,
            (),
            "",
            [],
            callback,
            catalogues=["acme-eval"],
        )
    assert result is None
    assert errors and "--catalogue" in errors[0]
    submit.assert_not_called()
    call.assert_not_called()


def test_build_start_duplicate_namespace_fails_before_server_contact(build_yaml):
    """Mapping one namespace twice reports the reason and submits nothing."""
    errors = []

    def callback(callback_event, callback_args):
        if callback_event == "error":
            errors.append(callback_args.get("reason", ""))

    with mock.patch(
        "gbcli.services.service_build.submit_build"
    ) as submit, mock.patch(
        "gbcli.services.service_build.make_gbserver_call"
    ) as call:
        result = service_build.build_start(
            "token",
            True,
            str(build_yaml),
            "default",
            [],
            True,
            None,
            (),
            "",
            [],
            callback,
            catalogues=["acme-eval=acme1", "acme-eval=acme2"],
        )
    assert result is None
    assert errors and "mapped twice" in errors[0]
    submit.assert_not_called()
    call.assert_not_called()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
