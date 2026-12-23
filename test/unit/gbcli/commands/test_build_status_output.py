#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""``gb build status`` shows why a build failed and the channel steps it ran."""

from gbcli.commands.command_build import execution_status_plain_output
from gbcli.services.service_build import short_failure_reason

DETAILS = {
    "build_id": "b-1",
    "name": "nightly",
    "status": "failed",
    "started_at": "2026-01-01T00:00:00+00:00",
    "updated_at": "2026-01-01T00:00:00+00:00",
    "source_pr": "",
    "description": "",
}


def test_the_reason_and_the_channel_steps_are_shown() -> None:
    details = {
        **DETAILS,
        "failure_reason": "acme: score 1.0.0 was withdrawn",
        "channel_steps": {"acme:score@1": "1.0.0"},
    }
    output = execution_status_plain_output(details, {}, [], False)
    assert "Failure reason: acme: score 1.0.0 was withdrawn" in output
    assert "Channel steps: acme:score@1 ran 1.0.0" in output


def test_a_build_without_them_shows_neither() -> None:
    output = execution_status_plain_output(DETAILS, {}, [], False)
    assert "Failure reason" not in output
    assert "Channel steps" not in output


def test_the_reason_of_a_failed_step_is_one_line() -> None:
    """The server stores the status message; its header and trace are left out."""
    stored = (
        "```\nStatus      : ❌ FAILED\nBuild ID    : b-1\n```\n\n\n"
        "The run failed due to exception(s):\n"
        "Exception Details: bash launch 7b29 exited with code 1\n\n"
        "<details>\n\n<summary>See more details</summary>\n\n```\nTraceback\n```\n"
        "</details>\n"
    )
    assert short_failure_reason(stored) == "bash launch 7b29 exited with code 1"
    assert short_failure_reason("acme: 1.0.0 was withdrawn") == (
        "acme: 1.0.0 was withdrawn"
    )
