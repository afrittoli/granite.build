#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the step lineage ``gb build lineage`` prints.

A step resolved from a catalogue records its origin (``CatalogueHit.lineage``,
see ``src/gbserver/catalogue/pool.py``) in its ``StoredStepRun.metadata`` under
the ``catalogue`` key as a JSON string; any other step records how it resolved
under ``resolution`` (``{"resolution": "space" | "file" | "builtin"}``, see
``TargetStepRun._record_catalogue_lineage``). The lineage endpoint forwards
step metadata inside the run's ``job_input_params`` facet. These tests cover
the CLI half: parsing those records back out of a lineage response, formatting
one line per step, and the ``build lineage`` command printing them in the
table and json formats. Steps without a record must keep their output
unchanged.
"""

import json
from unittest import mock

import pytest
from click.testing import CliRunner

from gbcli.commands.command_build import cli as build_cli
from gbcli.services.service_build import (
    build_lineage_gbserver,
    format_step_lineage,
    step_lineage_from_job_input_params,
    step_lineage_lines,
)

pytestmark = pytest.mark.standalone

_BUILD_ID = "11111111-2222-3333-4444-555555555555"

_RECIPE_SHA = "f00d" * 16
_CONFIG_SHA = "bead" * 16

# A released catalogue pin pinned by a recipe: every field the record can
# carry.
_RELEASED_RECORD = {
    "catalogue": "acme",
    "uri": "https://git.example.com/acme/steps.git",
    "access": "public",
    "version": "1.2.0",
    "commit": "0123456789abcdef0123456789abcdef01234567",
    "step": "train",
    "major": 2,
    "content_hash": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    "signer": "alice@example.com",
    "record_source": "release.yaml",
    "verification": "verified",
    "approval": "approved",
    "approver": "bob@example.com",
    "approval_source": "approvals.yaml",
    "pinned_by": "recipe",
    "recipe": {
        "name": "acme-recipe",
        "source": "https://git.example.com/acme/recipe.git",
        "uri": "https://git.example.com/acme/recipe.git",
        "commit": "9999999999999999999999999999999999999999",
        "path": "recipes/train.yaml",
        "sha256": _RECIPE_SHA,
    },
    "config_sha256": _CONFIG_SHA,
    "resolution": "catalogue",
}

# A live/development-pin catalogue: no version, no approval fields, but a
# branch, an override flag and verification errors.
_UNRELEASED_RECORD = {
    "catalogue": "acme",
    "uri": "https://git.example.com/acme/steps.git",
    "access": "private",
    "version": "",
    "commit": "fedcba0987654321fedcba0987654321fedcba09",
    "step": "eval",
    "major": 1,
    "content_hash": "00112233001122330011223300112233",
    "signer": "unreleased",
    "branch": "dev",
    "override": True,
    "pinned_by": "space",
    "verification_errors": ["content hash mismatch", "unknown signer"],
    "resolution": "catalogue",
}

# A step resolved from a channel (``ChannelHit.lineage``): the channel,
# version, commit, content hash, that it verified, and whether a lock entry
# pinned the release.
_CHANNEL_RECORD = {
    "resolution": "channel",
    "channel": "acme",
    "step": "eval/score",
    "major": 2,
    "version": "2.4.1",
    "commit": "a" * 40,
    "content_hash": "sha256:" + "b" * 64,
    "repository": "https://git.example.com/acme/eval-steps.git",
    "dir": "eval/score",
    "verified": True,
    "locked": True,
}


def _steps_facet(*records_by_key) -> dict:
    """A ``job_input_params`` facet: one step per (metadata key, record) pair.

    Each argument is a ``(metadata_key, record)`` tuple; the record is stored
    as JSON, the way the server stores step metadata. A plain step and an
    unparseable one are always appended: neither may break the output or
    contribute a line.
    """
    steps = [
        {
            "uri": f"space://steps/step-{index}",
            "config": {},
            "metadata": {key: json.dumps(record, sort_keys=True)},
        }
        for index, (key, record) in enumerate(records_by_key)
    ]
    steps.append({"uri": "space://steps/plain", "config": {}, "metadata": {}})
    steps.append(
        {
            "uri": "space://steps/broken",
            "config": {},
            "metadata": {"catalogue": "{not json"},
        }
    )
    return {"steps": steps}


def _lineage_payload(steps_facet, job_id="job-1", job_name="train-target") -> dict:
    """One OpenLineage record, as the lineage endpoint returns it."""
    record = {
        "job": {"name": job_name, "namespace": "space/build"},
        "run": {
            "runId": job_id,
            "facets": {
                "tags": {"username": "alice"},
                "source_code": {},
                "job_input_params": steps_facet,
                "execution_stats": {},
                "job_details": {
                    "job_id": job_id,
                    "job_type": "GB_TARGET",
                    "category": "target",
                    "job_status": "SUCCESS",
                    "job_started_at": "2026-01-01T00:00:00",
                    "job_completed_at": "2026-01-01T00:01:00",
                    "release_id": _BUILD_ID,
                    "owner": "alice",
                    "job_output_stats": {},
                },
            },
        },
        "inputs": [],
        "outputs": [
            {
                "name": "model",
                "namespace": "space/build",
                "uri": "space://models/m",
                "facets": {"artifact_type": "model"},
            }
        ],
    }
    return {"targets": [{job_id: [record]}]}


def test_step_lineage_parses_json_and_skips_the_rest():
    facet = _steps_facet(
        ("catalogue", _RELEASED_RECORD),
        ("catalogue", _UNRELEASED_RECORD),
        ("resolution", {"resolution": "space", "verified": False}),
        ("resolution", {"resolution": "builtin"}),
    )

    records = step_lineage_from_job_input_params(facet)

    # The catalogue records verbatim, the resolution records with the step's
    # uri naming them, in step order; the plain and unparseable steps
    # contribute nothing.
    assert records == [
        _RELEASED_RECORD,
        _UNRELEASED_RECORD,
        {
            "resolution": "space",
            "verified": False,
            "step": "space://steps/step-2",
        },
        {"resolution": "builtin", "step": "space://steps/step-3"},
    ]
    assert step_lineage_from_job_input_params({}) == []
    assert step_lineage_from_job_input_params({"steps": []}) == []
    assert step_lineage_from_job_input_params(None) == []


def test_format_step_lineage_released_recipe_pin():
    line = format_step_lineage(_RELEASED_RECORD)

    assert line == (
        "train@2: resolution=catalogue catalogue=acme "
        "uri=https://git.example.com/acme/steps.git version=1.2.0 "
        "commit=0123456789abcdef0123456789abcdef01234567 "
        "content_hash=deadbeef signer=alice@example.com verification=verified "
        "pinned_by=recipe recipe=acme-recipe "
        f"recipe_sha256={_RECIPE_SHA} config_sha256={_CONFIG_SHA} "
        "approval=approved approver=bob@example.com"
    )


def test_format_step_lineage_unreleased_space_pin():
    line = format_step_lineage(_UNRELEASED_RECORD)

    assert line == (
        "eval@1: resolution=catalogue catalogue=acme "
        "uri=https://git.example.com/acme/steps.git "
        "version= commit=fedcba0987654321fedcba0987654321fedcba09 "
        "content_hash=00112233 signer=unreleased pinned_by=space branch=dev "
        "override=true verification_errors=content hash mismatch; unknown signer"
    )


def test_format_step_lineage_resolution_records():
    # A space, file or builtin step carries only its resolution (and verified
    # for space and file): the line names the step and prints just that.
    assert (
        format_step_lineage(
            {"step": "space://steps/x", "resolution": "space", "verified": False}
        )
        == "space://steps/x: resolution=space verified=False"
    )
    assert (
        format_step_lineage(
            {"step": "file:///steps/y", "resolution": "file", "verified": False}
        )
        == "file:///steps/y: resolution=file verified=False"
    )
    assert (
        format_step_lineage({"step": "builtin://monitor", "resolution": "builtin"})
        == "builtin://monitor: resolution=builtin"
    )


def test_format_step_lineage_channel_record():
    # A channel step prints its label and the channel, version, commit,
    # short content hash (the ``sha256:`` prefix dropped), that it verified
    # and whether a lock entry pinned it.
    assert format_step_lineage(_CHANNEL_RECORD) == (
        "eval/score@2: resolution=channel channel=acme version=2.4.1 "
        f"commit={'a' * 40} content_hash=bbbbbbbb verified=True locked=True"
    )
    # Without a lock entry, the fresh resolution says so.
    fresh = {**_CHANNEL_RECORD, "locked": False}
    assert format_step_lineage(fresh).endswith("verified=True locked=False")


def test_step_lineage_lines_print_channel_records():
    # A channel record rides the ``catalogue`` metadata key, so it parses
    # out of a facet and prints like any other step record.
    rows = [{"job_id": "job-1", "step_lineage": [_CHANNEL_RECORD]}]
    assert step_lineage_lines(rows) == [format_step_lineage(_CHANNEL_RECORD)]


def test_step_lineage_lines_print_each_step_once_per_job():
    # format_lineage emits one row per (source, target) pair, so a job's
    # steps repeat across its rows: only the first row of a job counts.
    rows = [
        {"job_id": "job-1", "step_lineage": [_RELEASED_RECORD]},
        {"job_id": "job-1", "step_lineage": [_RELEASED_RECORD]},
        {"job_id": "job-2", "step_lineage": [_UNRELEASED_RECORD]},
        {"job_id": "job-3"},  # no recorded step lineage: no line, no error
    ]

    lines = step_lineage_lines(rows)

    assert lines == [
        format_step_lineage(_RELEASED_RECORD),
        format_step_lineage(_UNRELEASED_RECORD),
    ]
    assert step_lineage_lines([{"job_id": "job-3"}]) == []


def test_build_lineage_gbserver_attaches_step_lineage():
    payload = {
        "targets": [
            # A target with a catalogue step and a resolution step...
            _lineage_payload(
                _steps_facet(
                    ("catalogue", _RELEASED_RECORD),
                    ("resolution", {"resolution": "space", "verified": False}),
                )
            )["targets"][0],
            # ...and one whose steps carry no lineage metadata.
            _lineage_payload(
                {"steps": [{"uri": "space://steps/plain", "config": {}, "metadata": {}}]},
                job_id="job-2",
                job_name="plain-target",
            )["targets"][0],
        ]
    }

    with (
        mock.patch(
            "gbcli.services.service_build.resolve_space", return_value="default"
        ),
        mock.patch(
            "gbcli.services.service_build.server_api", return_value="http://api/"
        ),
        mock.patch(
            "gbcli.services.service_build.get_build",
            return_value={"build": {"status": "success"}},
        ),
        mock.patch(
            "gbcli.services.service_build.get_build_lineage", return_value=payload
        ),
    ):
        status, rows = build_lineage_gbserver("token", _BUILD_ID, "uuid")

    assert status == "success"
    catalogue_rows = [row for row in rows if row["job_id"] == "job-1"]
    plain_rows = [row for row in rows if row["job_id"] == "job-2"]
    # The first target's rows carry both step records...
    assert all(
        row["step_lineage"]
        == [
            _RELEASED_RECORD,
            {
                "resolution": "space",
                "verified": False,
                "step": "space://steps/step-1",
            },
        ]
        for row in catalogue_rows
    )
    # ...while the plain target's rows keep their exact shape.
    assert all("step_lineage" not in row for row in plain_rows)
    # And the lines print both steps, once each, for the whole build.
    assert step_lineage_lines(rows) == [
        format_step_lineage(_RELEASED_RECORD),
        "space://steps/step-1: resolution=space verified=False",
    ]


def _invoke_lineage(payload, format_args):
    with (
        mock.patch(
            "gbcli.commands.common_options.cli_config"
        ) as cli_config,
        mock.patch(
            "gbcli.commands.command_build.get_user_token", return_value="token"
        ),
        mock.patch(
            "gbcli.commands.command_build.get_build_lineage_url", return_value=""
        ),
        mock.patch(
            "gbcli.services.service_build.resolve_space", return_value="default"
        ),
        mock.patch(
            "gbcli.services.service_build.server_api", return_value="http://api/"
        ),
        mock.patch(
            "gbcli.services.service_build.get_build",
            return_value={"build": {"status": "success"}},
        ),
        mock.patch(
            "gbcli.services.service_build.get_build_lineage", return_value=payload
        ),
    ):
        cli_config.return_value.is_standalone = False
        return CliRunner().invoke(
            build_cli,
            ["lineage", _BUILD_ID, *format_args, "--skip-version-check"],
        )


def test_lineage_command_prints_step_lineage_section():
    payload = _lineage_payload(
        _steps_facet(
            ("catalogue", _RELEASED_RECORD),
            ("catalogue", _UNRELEASED_RECORD),
            ("resolution", {"resolution": "space", "verified": False}),
        )
    )

    result = _invoke_lineage(payload, ["--quiet"])

    assert result.exit_code == 0, result.output
    # The table is unchanged and the step lineage section lists every step.
    assert "Build Lineage" in result.output
    assert "Step lineage:" in result.output
    assert format_step_lineage(_RELEASED_RECORD) in result.output
    assert format_step_lineage(_UNRELEASED_RECORD) in result.output
    assert "space://steps/step-2: resolution=space verified=False" in result.output


def test_lineage_command_full_format_prints_step_lineage_section():
    payload = _lineage_payload(
        _steps_facet(("catalogue", _RELEASED_RECORD)),
    )

    result = _invoke_lineage(payload, ["--format", "full"])

    assert result.exit_code == 0, result.output
    assert "Build Lineage" in result.output
    assert "Step lineage:" in result.output
    assert format_step_lineage(_RELEASED_RECORD) in result.output


def test_lineage_command_prints_channel_step_lineage():
    payload = _lineage_payload(
        _steps_facet(("catalogue", _CHANNEL_RECORD)),
    )

    result = _invoke_lineage(payload, ["--quiet"])

    assert result.exit_code == 0, result.output
    assert "Step lineage:" in result.output
    assert format_step_lineage(_CHANNEL_RECORD) in result.output


def test_lineage_command_json_carries_step_lineage():
    payload = _lineage_payload(
        _steps_facet(
            ("catalogue", _RELEASED_RECORD),
            ("resolution", {"resolution": "builtin"}),
        )
    )

    result = _invoke_lineage(payload, ["--format", "json"])

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert len(rows) == 1
    # The row carries each step's record verbatim, with every field the
    # server records: catalogue, version, commit, content hash, signer,
    # verification, pinned_by, recipe name and sha256, config_sha256 and
    # resolution.
    assert rows[0]["step_lineage"] == [
        _RELEASED_RECORD,
        {"resolution": "builtin", "step": "space://steps/step-1"},
    ]


def test_lineage_command_without_step_lineage_is_unchanged():
    payload = _lineage_payload(
        {"steps": [{"uri": "space://steps/plain", "config": {}, "metadata": {}}]}
    )

    result = _invoke_lineage(payload, ["--quiet"])

    assert result.exit_code == 0, result.output
    assert "Build Lineage" in result.output
    assert "Step lineage:" not in result.output


def test_format_step_lineage_null_fields_render_empty():
    # A record may carry explicit nulls (e.g. a live pin's version); they must
    # print as empty fields, not the literal "None".
    line = format_step_lineage(
        {
            "step": "train",
            "major": 1,
            "catalogue": None,
            "uri": "u",
            "version": "1.2.0",
            "commit": "abc",
            "content_hash": "deadbeef",
            "signer": "s",
        }
    )
    assert line == (
        "train@1: catalogue= uri=u version=1.2.0 commit=abc "
        "content_hash=deadbeef signer=s"
    )

    line = format_step_lineage(
        {
            "step": "train",
            "major": 1,
            "catalogue": None,
            "uri": None,
            "version": None,
            "commit": None,
            "content_hash": None,
            "signer": None,
        }
    )
    assert line == "train@1: catalogue= uri= version= commit= content_hash= signer="


def test_step_lineage_lines_dedupes_rows_without_job_id():
    # Jobs without an id still repeat their steps across (source, target)
    # rows; those rows must collapse to one line per job too.
    record = {
        "step": "train",
        "major": 2,
        "catalogue": "acme",
        "uri": "u",
        "version": "v",
        "commit": "c",
        "content_hash": "abcd1234",
        "signer": "s",
    }
    rows = [
        {"job_id": "", "step_lineage": [record]},
        {"job_id": "", "step_lineage": [record]},
        {"step_lineage": [record]},  # job_id missing entirely
    ]

    assert step_lineage_lines(rows) == [format_step_lineage(record)]


def test_step_lineage_lines_distinguishes_idless_jobs_by_name():
    train = {"step": "train", "major": 1, "catalogue": "acme"}
    eval_ = {"step": "eval", "major": 1, "catalogue": "acme"}
    rows = [
        {"job_id": "", "job_name": "train-target", "step_lineage": [train]},
        {"job_id": "", "job_name": "train-target", "step_lineage": [train]},
        {"job_id": "", "job_name": "eval-target", "step_lineage": [eval_]},
    ]

    assert step_lineage_lines(rows) == [
        format_step_lineage(train),
        format_step_lineage(eval_),
    ]


def test_step_lineage_lines_none_or_non_list_returns_no_lines():
    assert step_lineage_lines(None) == []
    assert step_lineage_lines({}) == []
    assert step_lineage_lines("not-a-list") == []
    assert step_lineage_lines([None, "not-a-row"]) == []


def test_step_lineage_accepts_pre_parsed_dict_record():
    # A caller may already have parsed the record; it must not be dropped by
    # handing the dict to json.loads.
    record = {"catalogue": "acme", "step": "train", "major": 1}
    facet = {"steps": [{"metadata": {"catalogue": record}}]}

    assert step_lineage_from_job_input_params(facet) == [record]


def test_step_lineage_skips_non_dict_steps_and_metadata():
    # Malformed facets (a non-dict step, non-dict metadata, a non-dict
    # record) must contribute nothing, not fail.
    facet = {
        "steps": [
            "not-a-step",
            {"uri": "u", "metadata": "not-a-dict"},
            {"uri": "u", "metadata": {"catalogue": "[1, 2]"}},
            {"uri": "u", "metadata": {"resolution": "not-a-dict"}},
        ]
    }

    assert step_lineage_from_job_input_params(facet) == []
