# SPDX-License-Identifier: Apache-2.0

"""A refused validate/submit must surface gbserver's ``detail``.

The CLI used to print only ``400 Client Error: Bad Request for url: ...``
because the validate call raised ``requests.HTTPError`` from
``raise_for_status()`` and the callback formatted ``str(e)``.  The status must
stay in the reason, with the server's ``detail`` (a string, or JSON when the
server sends a list/dict) appended.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from gbcli.services import service_build
from gbcli.utils import gbserver

pytestmark = pytest.mark.standalone


def _response(status, payload):
    response = MagicMock(status_code=status, reason="Bad Request")
    response.json.return_value = payload
    return response


def _recorder():
    events = []

    def callback(callback_event=None, callback_args=None):
        events.append((callback_event, callback_args))

    return events, callback


def _reasons(events):
    return [str(args.get("reason", "")) for event, args in events if event == "error"]


def _validate_reason(detail):
    """Run validate_helper against a mocked 400 from /builds/validate."""
    events, callback = _recorder()
    with (
        patch(
            "gbcli.utils.gbserver.requests.post",
            return_value=_response(400, {"detail": detail}),
        ),
        patch.object(service_build, "get_user") as get_user,
        patch.object(
            service_build,
            "resolve_space",
            return_value={"name": "default", "git_repo_uri": "org/space"},
        ),
        patch.object(service_build, "parameters_helper", return_value=({}, "build.yaml")),
        patch.object(service_build, "create_build_archive", return_value="archive"),
        patch.object(
            service_build, "server_api", return_value="http://gbserver/api/v1/builds/"
        ),
    ):
        get_user.return_value.login = "user"
        result = service_build.validate_helper(
            "token",
            True,
            "/tmp",
            "branch",
            "build.yaml",
            callback=callback,
        )
    assert result is None
    reasons = _reasons(events)
    assert len(reasons) == 1, reasons
    return reasons[0]


def _submit_reason(detail):
    """Run the submit call against a mocked 400 from POST /builds."""
    events, callback = _recorder()
    with patch(
        "gbcli.utils.gbserver.requests.post",
        return_value=_response(400, {"detail": detail}),
    ):
        result = gbserver.make_gbserver_call(
            lambda: gbserver.submit_build(
                "token", "http://gbserver/api/v1/builds/", "build", "archive"
            ),
            callback,
        )
    assert result is None
    reasons = _reasons(events)
    assert len(reasons) == 1, reasons
    return reasons[0]


@pytest.mark.parametrize(
    "detail",
    [
        "step overrides are accepted only by a development server",
        [{"loc": ["body", "name"], "msg": "field required"}],
        {"field": "branch", "error": "unreleased and unsigned"},
    ],
)
def test_validate_reason_keeps_status_and_detail(detail):
    reason = _validate_reason(detail)
    assert "400" in reason
    expected = detail if isinstance(detail, str) else json.dumps(detail)
    assert expected in reason


@pytest.mark.parametrize(
    "detail",
    [
        "step overrides are accepted only by a development server",
        [{"loc": ["body", "name"], "msg": "field required"}],
        {"field": "branch", "error": "unreleased and unsigned"},
    ],
)
def test_submit_reason_keeps_status_and_detail(detail):
    reason = _submit_reason(detail)
    assert "400" in reason
    expected = detail if isinstance(detail, str) else json.dumps(detail)
    assert expected in reason