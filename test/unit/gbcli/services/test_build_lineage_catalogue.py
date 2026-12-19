#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the catalogue lineage ``gb build lineage`` prints.

A step resolved from a catalogue records its origin (``CatalogueHit.lineage``,
see ``src/gbserver/catalogue/pool.py``) in its ``StoredStepRun.metadata`` under
the ``catalogue`` key as a JSON string; the lineage endpoint forwards step
metadata inside the run's ``job_input_params`` facet. These tests cover the
CLI half: parsing those records back out of a lineage response, formatting
one line per catalogue step, and the ``build lineage`` command printing them.
Non-catalogue steps must keep their output unchanged.
"""

import json
from unittest import mock

import pytest
from click.testing import CliRunner

from gbcli.commands.command_build import cli as build_cli
from gbcli.services.service_build import (
    build_lineage_gbserver,
    catalogue_lineage_lines,
    catalogue_steps_from_job_input_params,
    format_catalogue_step,
)

pytestmark = pytest.mark.standalone

_BUILD_ID = "11111111-2222-3333-4444-555555555555"

# A released catalogue pin: every field the record can carry.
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
    "verification_errors": ["content hash mismatch", "unknown signer"],
}


def _steps_facet(*catalogue_records) -> dict:
    """A ``job_input_params`` facet: one step per record plus a plain step."""
    steps = [
        {
            "uri": "space://steps/x",
            "config": {},
            "metadata": {"catalogue": json.dumps(record, sort_keys=True)},
        }
        for record in catalogue_records
    ]
    # A step that did not come from a catalogue, and one whose record does
    # not parse: neither may break the output or contribute a line.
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


def test_catalogue_steps_parse_json_and_skip_the_rest():
    facet = _steps_facet(_RELEASED_RECORD, _UNRELEASED_RECORD)

    records = catalogue_steps_from_job_input_params(facet)

    # The two catalogue records, parsed, in step order; the plain and the
    # unparseable step contribute nothing.
    assert records == [_RELEASED_RECORD, _UNRELEASED_RECORD]
    assert catalogue_steps_from_job_input_params({}) == []
    assert catalogue_steps_from_job_input_params({"steps": []}) == []
    assert catalogue_steps_from_job_input_params(None) == []


def test_format_catalogue_step_released():
    line = format_catalogue_step(_RELEASED_RECORD)

    assert line == (
        "train@2: catalogue=acme uri=https://git.example.com/acme/steps.git "
        "version=1.2.0 commit=0123456789abcdef0123456789abcdef01234567 "
        "content_hash=deadbeef signer=alice@example.com "
        "approval=approved approver=bob@example.com"
    )


def test_format_catalogue_step_unreleased():
    line = format_catalogue_step(_UNRELEASED_RECORD)

    assert line == (
        "eval@1: catalogue=acme uri=https://git.example.com/acme/steps.git "
        "version= commit=fedcba0987654321fedcba0987654321fedcba09 "
        "content_hash=00112233 signer=unreleased branch=dev override=true "
        "verification_errors=content hash mismatch; unknown signer"
    )


def test_catalogue_lineage_lines_print_each_step_once_per_job():
    # format_lineage emits one row per (source, target) pair, so a job's
    # steps repeat across its rows: only the first row of a job counts.
    rows = [
        {"job_id": "job-1", "catalogue_steps": [_RELEASED_RECORD]},
        {"job_id": "job-1", "catalogue_steps": [_RELEASED_RECORD]},
        {"job_id": "job-2", "catalogue_steps": [_UNRELEASED_RECORD]},
        {"job_id": "job-3"},  # no catalogue step: no line, no error
    ]

    lines = catalogue_lineage_lines(rows)

    assert lines == [
        format_catalogue_step(_RELEASED_RECORD),
        format_catalogue_step(_UNRELEASED_RECORD),
    ]
    assert catalogue_lineage_lines([{"job_id": "job-3"}]) == []


def test_build_lineage_gbserver_attaches_catalogue_steps():
    payload = {
        "targets": [
            # A target whose step came from a catalogue...
            _lineage_payload(_steps_facet(_RELEASED_RECORD))["targets"][0],
            # ...and one whose steps did not.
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
    # The catalogue target's rows carry the parsed record...
    assert all(
        row["catalogue_steps"] == [_RELEASED_RECORD] for row in catalogue_rows
    )
    # ...while the plain target's rows keep their exact shape.
    assert all("catalogue_steps" not in row for row in plain_rows)
    # And the lines print one step, once, for the whole build.
    assert catalogue_lineage_lines(rows) == [format_catalogue_step(_RELEASED_RECORD)]


def test_lineage_command_prints_catalogue_section():
    payload = _lineage_payload(_steps_facet(_RELEASED_RECORD, _UNRELEASED_RECORD))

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
        result = CliRunner().invoke(
            build_cli,
            ["lineage", _BUILD_ID, "--quiet", "--skip-version-check"],
        )

    assert result.exit_code == 0, result.output
    # The table is unchanged and the catalogue section lists both steps.
    assert "Build Lineage" in result.output
    assert "Catalogue steps:" in result.output
    assert format_catalogue_step(_RELEASED_RECORD) in result.output
    assert format_catalogue_step(_UNRELEASED_RECORD) in result.output


def test_lineage_command_without_catalogue_steps_is_unchanged():
    payload = _lineage_payload(
        {"steps": [{"uri": "space://steps/plain", "config": {}, "metadata": {}}]}
    )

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
        result = CliRunner().invoke(
            build_cli,
            ["lineage", _BUILD_ID, "--quiet", "--skip-version-check"],
        )

    assert result.exit_code == 0, result.output
    assert "Build Lineage" in result.output
    assert "Catalogue steps:" not in result.output


def test_format_catalogue_step_null_fields_render_empty():
    # A record may carry explicit nulls (e.g. a live pin's version); they must
    # print as empty fields, not the literal "None".
    line = format_catalogue_step(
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

    line = format_catalogue_step(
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


def test_catalogue_lineage_lines_dedupes_rows_without_job_id():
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
        {"job_id": "", "catalogue_steps": [record]},
        {"job_id": "", "catalogue_steps": [record]},
        {"catalogue_steps": [record]},  # job_id missing entirely
    ]

    assert catalogue_lineage_lines(rows) == [format_catalogue_step(record)]


def test_catalogue_lineage_lines_distinguishes_idless_jobs_by_name():
    train = {"step": "train", "major": 1, "catalogue": "acme"}
    eval_ = {"step": "eval", "major": 1, "catalogue": "acme"}
    rows = [
        {"job_id": "", "job_name": "train-target", "catalogue_steps": [train]},
        {"job_id": "", "job_name": "train-target", "catalogue_steps": [train]},
        {"job_id": "", "job_name": "eval-target", "catalogue_steps": [eval_]},
    ]

    assert catalogue_lineage_lines(rows) == [
        format_catalogue_step(train),
        format_catalogue_step(eval_),
    ]


def test_catalogue_lineage_lines_none_or_non_list_returns_no_lines():
    assert catalogue_lineage_lines(None) == []
    assert catalogue_lineage_lines({}) == []
    assert catalogue_lineage_lines("not-a-list") == []
    assert catalogue_lineage_lines([None, "not-a-row"]) == []


def test_catalogue_steps_accepts_pre_parsed_dict_record():
    # A caller may already have parsed the record; it must not be dropped by
    # handing the dict to json.loads.
    record = {"catalogue": "acme", "step": "train", "major": 1}
    facet = {"steps": [{"metadata": {"catalogue": record}}]}

    assert catalogue_steps_from_job_input_params(facet) == [record]
