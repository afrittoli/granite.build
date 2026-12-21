#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the step lineage ``gb build lineage`` prints.

A step resolved from a channel records its origin (``ChannelHit.lineage``,
see ``src/gbserver/catalogue/channel_pool.py``) in its
``StoredStepRun.metadata`` under the ``catalogue`` key as a JSON string; any
other step records how it resolved under ``resolution``
(``{"resolution": "space" | "file" | "builtin"}``, see
``TargetStepRun._record_catalogue_lineage``). The lineage endpoint forwards
step metadata inside the run's ``job_input_params`` facet. These tests cover
the CLI half: parsing those records back out of a lineage response, formatting
one line per step, and the ``build lineage`` command printing them in the
table and json formats. Steps without a record must keep their output
unchanged.
"""

import contextlib
import json
from unittest import mock

import pytest
from click.testing import CliRunner

from gbcli.commands.command_build import cli as build_cli
from gbcli.utils.gbserver_errors import GBServerHTTPError
from gbcli.services.service_build import (
    build_lineage_gbserver,
    format_step_lineage,
    mark_withdrawn_step_lineage,
    step_lineage_channels,
    step_lineage_from_job_input_params,
    step_lineage_lines,
)

pytestmark = pytest.mark.standalone

_BUILD_ID = "11111111-2222-3333-4444-555555555555"

_CONFIG_SHA = "bead" * 16

# A step resolved from a channel (``ChannelHit.lineage``): the channel,
# version, commit, content hash, that it verified, whether a lock entry
# pinned the release, and which location served the verified copy.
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
    "location": "git https://git.example.com/acme/eval-steps.git",
}

# The same release, resolved without a lock entry pinning it.
_UNLOCKED_RECORD = {**_CHANNEL_RECORD, "locked": False, "config_sha256": _CONFIG_SHA}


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
        ("catalogue", _CHANNEL_RECORD),
        ("catalogue", _UNLOCKED_RECORD),
        ("resolution", {"resolution": "space", "verified": False}),
        ("resolution", {"resolution": "builtin"}),
    )

    records = step_lineage_from_job_input_params(facet)

    # The channel records verbatim, the resolution records with the step's
    # uri naming them, in step order; the plain and unparseable steps
    # contribute nothing.
    assert records == [
        _CHANNEL_RECORD,
        _UNLOCKED_RECORD,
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
    # short content hash (the ``sha256:`` prefix dropped), that it verified,
    # whether a lock entry pinned it, and which location served the copy.
    assert format_step_lineage(_CHANNEL_RECORD) == (
        "eval/score@2: resolution=channel channel=acme version=2.4.1 "
        f"commit={'a' * 40} content_hash=bbbbbbbb verified=True locked=True "
        "location=git https://git.example.com/acme/eval-steps.git"
    )
    # Without a lock entry, the fresh resolution says so, and the effective
    # config's sha256 rides the record.
    assert format_step_lineage(_UNLOCKED_RECORD) == (
        "eval/score@2: resolution=channel channel=acme version=2.4.1 "
        f"commit={'a' * 40} content_hash=bbbbbbbb verified=True locked=False "
        f"location=git https://git.example.com/acme/eval-steps.git "
        f"config_sha256={_CONFIG_SHA}"
    )
    # A record without a location (an older server) prints without it.
    assert format_step_lineage({k: v for k, v in _CHANNEL_RECORD.items() if k != "location"}) == (
        "eval/score@2: resolution=channel channel=acme version=2.4.1 "
        f"commit={'a' * 40} content_hash=bbbbbbbb verified=True locked=True"
    )


def test_step_lineage_lines_print_channel_records():
    # A channel record rides the ``catalogue`` metadata key, so it parses
    # out of a facet and prints like any other step record.
    rows = [{"job_id": "job-1", "step_lineage": [_CHANNEL_RECORD]}]
    assert step_lineage_lines(rows) == [format_step_lineage(_CHANNEL_RECORD)]


def test_step_lineage_lines_print_each_step_once_per_job():
    # format_lineage emits one row per (source, target) pair, so a job's
    # steps repeat across its rows: only the first row of a job counts.
    rows = [
        {"job_id": "job-1", "step_lineage": [_CHANNEL_RECORD]},
        {"job_id": "job-1", "step_lineage": [_CHANNEL_RECORD]},
        {"job_id": "job-2", "step_lineage": [_UNLOCKED_RECORD]},
        {"job_id": "job-3"},  # no recorded step lineage: no line, no error
    ]

    lines = step_lineage_lines(rows)

    assert lines == [
        format_step_lineage(_CHANNEL_RECORD),
        format_step_lineage(_UNLOCKED_RECORD),
    ]
    assert step_lineage_lines([{"job_id": "job-3"}]) == []


def test_build_lineage_gbserver_attaches_step_lineage():
    payload = {
        "targets": [
            # A target with a channel step and a resolution step...
            _lineage_payload(
                _steps_facet(
                    ("catalogue", _CHANNEL_RECORD),
                    ("resolution", {"resolution": "space", "verified": False}),
                )
            )["targets"][0],
            # ...and one whose steps carry no lineage metadata.
            _lineage_payload(
                {
                    "steps": [
                        {"uri": "space://steps/plain", "config": {}, "metadata": {}}
                    ]
                },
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
    channel_rows = [row for row in rows if row["job_id"] == "job-1"]
    plain_rows = [row for row in rows if row["job_id"] == "job-2"]
    # The first target's rows carry both step records...
    assert all(
        row["step_lineage"]
        == [
            _CHANNEL_RECORD,
            {
                "resolution": "space",
                "verified": False,
                "step": "space://steps/step-1",
            },
        ]
        for row in channel_rows
    )
    # ...while the plain target's rows keep their exact shape.
    assert all("step_lineage" not in row for row in plain_rows)
    # And the lines print both steps, once each, for the whole build.
    assert step_lineage_lines(rows) == [
        format_step_lineage(_CHANNEL_RECORD),
        "space://steps/step-1: resolution=space verified=False",
    ]


def _invoke_lineage(payload, format_args, withdrawn=None, withdrawn_error=None):
    """Invoke ``gb build lineage`` with the server seams patched.

    ``withdrawn`` maps channel to the ``{step: {version: reason}}`` state the
    server reports for it, so ``--show-withdrawn`` can be exercised without
    a gbserver; ``withdrawn_error`` makes that read fail instead.  Neither
    patches the channel state (safe only without ``--show-withdrawn``).
    """

    def _state(token, name):
        if withdrawn_error is not None:
            raise withdrawn_error
        return {"channel": name, "withdrawn": (withdrawn or {}).get(name, {})}

    patchers = [
        mock.patch("gbcli.commands.common_options.cli_config"),
        mock.patch("gbcli.commands.command_build.get_user_token", return_value="token"),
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
    ]
    if withdrawn is not None or withdrawn_error is not None:
        patchers.append(
            mock.patch(
                "gbcli.commands.command_build.channel_withdrawn", side_effect=_state
            )
        )
    with contextlib.ExitStack() as stack:
        entered = [stack.enter_context(patcher) for patcher in patchers]
        entered[0].return_value.is_standalone = False
        return CliRunner().invoke(
            build_cli,
            ["lineage", _BUILD_ID, *format_args, "--skip-version-check"],
        )


def test_lineage_command_prints_step_lineage_section():
    payload = _lineage_payload(
        _steps_facet(
            ("catalogue", _CHANNEL_RECORD),
            ("catalogue", _UNLOCKED_RECORD),
            ("resolution", {"resolution": "space", "verified": False}),
        )
    )

    result = _invoke_lineage(payload, ["--quiet"])

    assert result.exit_code == 0, result.output
    # The table is unchanged and the step lineage section lists every step.
    assert "Build Lineage" in result.output
    assert "Step lineage:" in result.output
    assert format_step_lineage(_CHANNEL_RECORD) in result.output
    assert format_step_lineage(_UNLOCKED_RECORD) in result.output
    assert "space://steps/step-2: resolution=space verified=False" in result.output


def test_lineage_command_full_format_prints_step_lineage_section():
    payload = _lineage_payload(
        _steps_facet(("catalogue", _CHANNEL_RECORD)),
    )

    result = _invoke_lineage(payload, ["--format", "full"])

    assert result.exit_code == 0, result.output
    assert "Build Lineage" in result.output
    assert "Step lineage:" in result.output
    assert format_step_lineage(_CHANNEL_RECORD) in result.output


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
            ("catalogue", _CHANNEL_RECORD),
            ("resolution", {"resolution": "builtin"}),
        )
    )

    result = _invoke_lineage(payload, ["--format", "json"])

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert len(rows) == 1
    # The row carries each step's record verbatim, with every field the
    # server records: channel, version, commit, content hash, repository,
    # verified, locked and resolution.
    assert rows[0]["step_lineage"] == [
        _CHANNEL_RECORD,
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
    # A record may carry explicit nulls; they must print as empty fields,
    # not the literal "None".
    line = format_step_lineage(
        {
            "step": "train",
            "major": 1,
            "channel": None,
            "version": "1.2.0",
            "commit": "abc",
            "content_hash": None,
        }
    )
    assert line == "train@1: channel= version=1.2.0 commit=abc content_hash="

    line = format_step_lineage(
        {
            "step": "train",
            "major": 1,
            "channel": None,
            "version": None,
            "commit": None,
            "content_hash": None,
        }
    )
    assert line == "train@1: channel= version= commit= content_hash="


def test_step_lineage_lines_dedupes_rows_without_job_id():
    # Jobs without an id still repeat their steps across (source, target)
    # rows; those rows must collapse to one line per job too.
    record = {
        "step": "train",
        "major": 2,
        "channel": "acme",
        "version": "v",
        "commit": "c",
        "content_hash": "sha256:abcd1234",
    }
    rows = [
        {"job_id": "", "step_lineage": [record]},
        {"job_id": "", "step_lineage": [record]},
        {"step_lineage": [record]},  # job_id missing entirely
    ]

    assert step_lineage_lines(rows) == [format_step_lineage(record)]


def test_step_lineage_lines_distinguishes_idless_jobs_by_name():
    train = {"step": "train", "major": 1, "channel": "acme"}
    eval_ = {"step": "eval", "major": 1, "channel": "acme"}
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
    record = {"channel": "acme", "step": "train", "major": 1}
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


# ── --show-withdrawn: decorating records whose version is now withdrawn ──────

# The channel's current state, as `GET /channels/{name}/withdrawn` reports
# it: the record's acme eval/score 2.4.1 is withdrawn with a reason.
_WITHDRAWN = {"acme": {"eval/score": {"2.4.1": "broken upstream"}}}


def test_format_step_lineage_marks_withdrawn_versions():
    # The withdrawn record gains withdrawn=True and its reason; the same
    # record without the state, or with a version that is not withdrawn,
    # prints exactly what it did before.
    assert format_step_lineage(_CHANNEL_RECORD, _WITHDRAWN) == (
        "eval/score@2: resolution=channel channel=acme version=2.4.1 "
        f"commit={'a' * 40} content_hash=bbbbbbbb verified=True locked=True "
        "location=git https://git.example.com/acme/eval-steps.git "
        "withdrawn=True (broken upstream)"
    )
    assert format_step_lineage(_CHANNEL_RECORD) == format_step_lineage(
        _CHANNEL_RECORD, None
    )
    other = {**_CHANNEL_RECORD, "version": "2.5.0"}
    assert format_step_lineage(other, _WITHDRAWN) == format_step_lineage(other)
    # A withdrawn version with no recorded reason decorates without one.
    unreasoned = {"acme": {"eval/score": {"2.4.1": ""}}}
    assert format_step_lineage(_CHANNEL_RECORD, unreasoned).endswith(
        "withdrawn=True"
    )


def test_step_lineage_lines_decorate_withdrawn_steps():
    rows = [
        {"job_id": "job-1", "step_lineage": [_CHANNEL_RECORD]},
        {"job_id": "job-2", "step_lineage": [_UNLOCKED_RECORD]},
    ]

    lines = step_lineage_lines(rows, _WITHDRAWN)

    assert lines == [
        format_step_lineage(_CHANNEL_RECORD, _WITHDRAWN),
        format_step_lineage(_UNLOCKED_RECORD, _WITHDRAWN),
    ]
    # A resolution record names no channel, so no state can decorate it.
    resolution = {"job_id": "job-3", "step_lineage": [{"resolution": "builtin"}]}
    assert step_lineage_lines([resolution], _WITHDRAWN) == [
        format_step_lineage({"resolution": "builtin"})
    ]


def test_step_lineage_channels_lists_the_channels():
    rows = [
        {"job_id": "job-1", "step_lineage": [_CHANNEL_RECORD]},
        {"job_id": "job-2", "step_lineage": [{**_CHANNEL_RECORD, "channel": "gb"}]},
        {"job_id": "job-3", "step_lineage": [{"resolution": "space"}]},
        {"job_id": "job-4"},
    ]
    assert step_lineage_channels(rows) == ["acme", "gb"]
    assert step_lineage_channels([]) == []
    assert step_lineage_channels("not-a-list") == []


def test_mark_withdrawn_step_lineage_copies_and_marks():
    rows = [
        {"job_id": "job-1", "step_lineage": [_CHANNEL_RECORD]},
        {"job_id": "job-2", "step_lineage": [{"resolution": "builtin"}]},
        {"job_id": "job-3"},
    ]

    marked = mark_withdrawn_step_lineage(rows, _WITHDRAWN)

    # The withdrawn channel record gains withdrawn and its reason; the
    # others pass through untouched.
    assert marked[0]["step_lineage"] == [
        {**_CHANNEL_RECORD, "withdrawn": True, "withdrawn_reason": "broken upstream"}
    ]
    assert marked[1] == rows[1]
    assert marked[2] == rows[2]
    # The input rows are never mutated: the stored record is unchanged.
    assert rows[0]["step_lineage"] == [_CHANNEL_RECORD]
    # Without state, or nothing withdrawn, the rows come back as they are.
    assert mark_withdrawn_step_lineage(rows, None) is rows
    assert mark_withdrawn_step_lineage(rows, {}) is rows


def test_lineage_command_show_withdrawn_decorates_channel_steps():
    payload = _lineage_payload(
        _steps_facet(
            ("catalogue", _CHANNEL_RECORD),
            ("catalogue", {**_UNLOCKED_RECORD, "version": "2.5.0"}),
        )
    )

    result = _invoke_lineage(
        payload, ["--quiet", "--show-withdrawn"], withdrawn=_WITHDRAWN
    )

    assert result.exit_code == 0, result.output
    assert "Step lineage:" in result.output
    assert format_step_lineage(_CHANNEL_RECORD, _WITHDRAWN) in result.output
    # The version that is not withdrawn prints undecorated.
    assert format_step_lineage({**_UNLOCKED_RECORD, "version": "2.5.0"}) in (
        result.output
    )


def test_lineage_command_show_withdrawn_json_marks_records():
    payload = _lineage_payload(_steps_facet(("catalogue", _CHANNEL_RECORD)))

    result = _invoke_lineage(
        payload, ["--format", "json", "--show-withdrawn"], withdrawn=_WITHDRAWN
    )

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert rows[0]["step_lineage"] == [
        {**_CHANNEL_RECORD, "withdrawn": True, "withdrawn_reason": "broken upstream"}
    ]


def test_lineage_command_show_withdrawn_warns_when_state_unreadable():
    # The decoration is auxiliary: a channel state that cannot be read
    # warns on stderr and the lineage prints undecorated, exit code 0.
    payload = _lineage_payload(_steps_facet(("catalogue", _CHANNEL_RECORD)))
    error = GBServerHTTPError(503, "The lineage index could not be read")

    result = _invoke_lineage(
        payload, ["--quiet", "--show-withdrawn"], withdrawn_error=error
    )

    assert result.exit_code == 0, result.output
    assert "warning: cannot read the withdrawn versions of channel acme" in (
        result.output
    )
    assert format_step_lineage(_CHANNEL_RECORD) in result.output


def test_lineage_command_without_show_withdrawn_never_reads_channel_state():
    payload = _lineage_payload(_steps_facet(("catalogue", _CHANNEL_RECORD)))

    with (
        mock.patch("gbcli.commands.common_options.cli_config") as cli_config,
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
        mock.patch("gbcli.commands.command_build.channel_withdrawn") as state,
    ):
        cli_config.return_value.is_standalone = False
        result = CliRunner().invoke(
            build_cli, ["lineage", _BUILD_ID, "--quiet", "--skip-version-check"]
        )

    assert result.exit_code == 0, result.output
    assert format_step_lineage(_CHANNEL_RECORD) in result.output
    state.assert_not_called()
