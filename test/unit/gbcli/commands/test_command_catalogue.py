#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""CLI-level tests for ``gb catalogue``: the offline CI and release commands.

Builds small catalogue trees in ``tmp_path`` and drives the click group with
CliRunner, covering each command's success path and its error exits.  The
channel commands that talk to a network (``publish-pypi``, ``push-oci``,
``mirror``, the transport half of ``fetch``) run against patched distribution
functions; ``package`` and the verify half of ``fetch`` use real files.
"""

import os
import shutil
import time
from pathlib import Path
from unittest import mock

import pytest
import yaml
from click.testing import CliRunner

from gbcli.commands.command_catalogue import cli
from gbcommon.catalogue.distribution import ReleaseBundle, build_wheel
from gbcommon.catalogue.release import ReleaseRecord
from gbcommon.catalogue.signing import generate_keypair, verify_blob

pytestmark = pytest.mark.standalone

_COMMIT = "0123456789abcdef0123456789abcdef01234567"


def _write(path: Path, content: bytes | str) -> Path:
    """Write ``content`` to ``path``, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)
    return path


def _definition(
    name: str,
    major: int = 1,
    config: dict | None = None,
    description: str = "A test step.",
) -> str:
    """Render a minimal valid definition.yaml."""
    data: dict = {
        "name": name,
        "major": major,
        "description": description,
        "config": config or {"type": "object"},
    }
    return yaml.safe_dump(data, sort_keys=False)


def _config(fields: dict) -> dict:
    """Render an object schema with a description on every field."""
    return {
        "type": "object",
        "properties": {
            name: {"type": "integer", "description": f"The {name}."} | schema
            for name, schema in fields.items()
        },
    }


def _catalogue(root: Path, name: str = "acme-eval", version: str = "1.2.0") -> Path:
    """Create a catalogue root with a catalogue.yaml."""
    return _write(
        root / "catalogue.yaml", yaml.safe_dump({"name": name, "version": version})
    )


def _step(
    root: Path,
    directory: str,
    major: int = 1,
    config: dict | None = None,
    implementation: str = "print('hello')\n",
) -> None:
    """Add a step definition and an implementation file to ``root``."""
    _write(root / directory / "definition.yaml", _definition(directory, major, config))
    _write(root / directory / "main.py", implementation)


def _invoke(args: list[str]):
    """Run the catalogue group with CliRunner, capturing stderr separately."""
    return CliRunner(mix_stderr=False).invoke(cli, args)


def _keypair(tmp_path: Path, label: str) -> tuple[Path, Path]:
    """Generate a signing key pair under ``tmp_path`` and return its paths."""
    private = tmp_path / f"{label}-private.pem"
    public = tmp_path / f"{label}-public.pem"
    generate_keypair(private, public)
    return private, public


_SOURCE = "https://git.example.com/acme/eval-steps"


def _release(
    root: Path,
    out: Path,
    private: Path,
    commit: str = _COMMIT,
    force: bool = False,
    source: "str | None" = _SOURCE,
):
    """Run ``catalogue release`` and return the CliRunner result.

    ``source=None`` leaves ``--source`` out.
    """
    args = ["release", str(root), "--commit", commit]
    if source is not None:
        args += ["--source", source]
    args += [
        "--key",
        str(private),
        "--out",
        str(out),
    ]
    if force:
        args.append("--force")
    return _invoke(args)


# ---------------------------------------------------------------------------
# check
# ---------------------------------------------------------------------------


def test_check_ok(tmp_path: Path) -> None:
    """Every step definition parses: one ok line per step, exit 0."""
    root = tmp_path / "cat"
    _catalogue(root)
    _step(root, "eval/one")
    _step(root, "eval/two", major=2)

    result = _invoke(["check", str(root)])

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "ok eval/one@1  eval/one",
        "ok eval/two@2  eval/two",
    ]


def test_check_definition_error(tmp_path: Path) -> None:
    """A definition whose name does not match its directory fails with exit 1."""
    root = tmp_path / "cat"
    _catalogue(root)
    _write(
        root / "eval/one/definition.yaml",
        _definition("eval/other"),
    )

    result = _invoke(["check", str(root)])

    assert result.exit_code == 1
    assert result.output == ""
    assert "error:" in result.stderr
    assert "does not match" in result.stderr


def test_check_missing_root(tmp_path: Path) -> None:
    """A missing catalogue root fails with a one-line error, exit 1."""
    result = _invoke(["check", str(tmp_path / "nope")])

    assert result.exit_code == 1
    assert "error:" in result.stderr


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------


def test_diff_no_change(tmp_path: Path) -> None:
    """Two identical definitions diff to no contract change, exit 0."""
    config = _config({"limit": {}})
    old = _write(tmp_path / "old.yaml", _definition("eval/one", config=config))
    new = _write(tmp_path / "new.yaml", _definition("eval/one", config=config))

    result = _invoke(["diff", str(old), str(new)])

    assert result.exit_code == 0, result.output
    assert "none" in result.output
    assert "No contract change." in result.output


def test_diff_additive(tmp_path: Path) -> None:
    """Adding an optional config field is additive, exit 0."""
    old = _write(
        tmp_path / "old.yaml", _definition("eval/one", config=_config({"limit": {}}))
    )
    new = _write(
        tmp_path / "new.yaml",
        _definition(
            "eval/one",
            config=_config(
                {"limit": {}, "extra": {"default": 1}},
            ),
        ),
    )

    result = _invoke(["diff", str(old), str(new)])

    assert result.exit_code == 0, result.output
    assert "additive" in result.output


def test_diff_breaking(tmp_path: Path) -> None:
    """Removing a config field is breaking, exit 1."""
    old = _write(
        tmp_path / "old.yaml",
        _definition("eval/one", config=_config({"limit": {}, "extra": {}})),
    )
    new = _write(
        tmp_path / "new.yaml", _definition("eval/one", config=_config({"limit": {}}))
    )

    result = _invoke(["diff", str(old), str(new)])

    assert result.exit_code == 1
    assert "breaking" in result.output


def test_diff_load_error(tmp_path: Path) -> None:
    """A definition that cannot be loaded exits 2 with a one-line error."""
    new = _write(tmp_path / "new.yaml", _definition("eval/one"))

    result = _invoke(["diff", str(tmp_path / "missing.yaml"), str(new)])

    assert result.exit_code == 2
    assert "error:" in result.stderr


# ---------------------------------------------------------------------------
# keygen
# ---------------------------------------------------------------------------


def test_keygen(tmp_path: Path) -> None:
    """keygen writes a PKCS#8 private key and a public key PEM."""
    private = tmp_path / "keys" / "signing.pem"
    public = tmp_path / "keys" / "signing.pub"

    result = _invoke(["keygen", "--private", str(private), "--public", str(public)])

    assert result.exit_code == 0, result.output
    assert b"PRIVATE KEY" in private.read_bytes()
    assert b"PUBLIC KEY" in public.read_bytes()


def test_keygen_refuses_overwrite(tmp_path: Path) -> None:
    """keygen refuses to overwrite an existing file without --force."""
    private = tmp_path / "signing.pem"
    public = tmp_path / "signing.pub"
    private.write_text("existing")
    public.write_text("existing")

    result = _invoke(["keygen", "--private", str(private), "--public", str(public)])

    assert result.exit_code == 1
    assert "--force" in result.stderr
    assert private.read_text() == "existing"


def test_keygen_force(tmp_path: Path) -> None:
    """keygen overwrites existing files with --force."""
    private = tmp_path / "signing.pem"
    public = tmp_path / "signing.pub"
    private.write_text("existing")
    public.write_text("existing")

    result = _invoke(
        ["keygen", "--private", str(private), "--public", str(public), "--force"]
    )

    assert result.exit_code == 0, result.output
    assert b"PRIVATE KEY" in private.read_bytes()


# ---------------------------------------------------------------------------
# release
# ---------------------------------------------------------------------------


def test_release(tmp_path: Path) -> None:
    """release writes the record and signature and prints a step summary."""
    root = tmp_path / "cat"
    _catalogue(root)
    _step(root, "eval/one")
    _step(root, "eval/two")
    private, public = _keypair(tmp_path, "ci")
    out = tmp_path / "out"

    result = _release(root, out, private)

    assert result.exit_code == 0, result.output
    record_path = out / "acme-eval-1.2.0.json"
    signature_path = out / "acme-eval-1.2.0.sig"
    assert record_path.is_file()
    assert signature_path.is_file()
    record = ReleaseRecord.from_json(record_path.read_bytes())
    assert record.commit == _COMMIT
    assert record.source == _SOURCE
    assert b'"schema":"gb-release-record/v2"' in record_path.read_bytes()
    assert [step.name for step in record.steps] == ["eval/one", "eval/two"]
    # The stored signature verifies the stored record bytes under the key.
    verify_blob(
        record_path.read_bytes(), signature_path.read_text(), public.read_bytes()
    )
    # The summary names the record path, the step count and each hash.
    lines = result.output.splitlines()
    assert lines[0] == str(record_path)
    assert lines[1] == f"source {_SOURCE}"
    assert lines[2] == "2 steps"
    assert len(lines) == 5
    assert all(line.startswith("eval/") and "sha256:" in line for line in lines[3:])


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        ("git+https://git.example.com/acme/eval-steps.git", _SOURCE),
        ("git@git.example.com:acme/eval-steps.git", _SOURCE),
        ("git+file:///srv/repos/acme-eval.git", "file:///srv/repos/acme-eval"),
    ],
)
def test_release_stores_the_source_canonical(
    tmp_path: Path, given: str, stored: str
) -> None:
    root = tmp_path / "cat"
    _catalogue(root)
    _step(root, "eval/one")
    private, _ = _keypair(tmp_path, "ci")
    out = tmp_path / "out"

    result = _release(root, out, private, source=given)

    assert result.exit_code == 0, result.output
    record = ReleaseRecord.from_json((out / "acme-eval-1.2.0.json").read_bytes())
    assert record.source == stored


def test_release_requires_source(tmp_path: Path) -> None:
    """--source is required; catalogue.yaml is not read for it."""
    root = tmp_path / "cat"
    _catalogue(root)
    _step(root, "eval/one")
    private, _ = _keypair(tmp_path, "ci")
    out = tmp_path / "out"

    result = _release(root, out, private, source=None)

    assert result.exit_code == 2
    assert "--source" in result.output + result.stderr
    assert not out.exists()


def test_release_refuses_a_bad_source(tmp_path: Path) -> None:
    root = tmp_path / "cat"
    _catalogue(root)
    _step(root, "eval/one")
    private, _ = _keypair(tmp_path, "ci")
    out = tmp_path / "out"

    result = _release(root, out, private, source="https://git.example.com")

    assert result.exit_code == 1
    assert "source" in result.stderr
    assert not out.exists()


def test_release_bad_commit(tmp_path: Path) -> None:
    """A commit that is not 40 hex characters fails with exit 1."""
    root = tmp_path / "cat"
    _catalogue(root)
    _step(root, "eval/one")
    private, _ = _keypair(tmp_path, "ci")

    result = _release(root, tmp_path / "out", private, commit="deadbeef")

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "commit" in result.stderr


def test_release_missing_key(tmp_path: Path) -> None:
    """A private key that cannot be read fails with exit 1."""
    root = tmp_path / "cat"
    _catalogue(root)
    _step(root, "eval/one")

    result = _release(root, tmp_path / "out", tmp_path / "nope.pem")

    assert result.exit_code == 1
    assert "error:" in result.stderr


def test_release_refuses_existing_record(tmp_path: Path) -> None:
    """A second release of the same version refuses without --force."""
    root = tmp_path / "cat"
    _catalogue(root)
    _step(root, "eval/one")
    private, _ = _keypair(tmp_path, "ci")
    out = tmp_path / "out"

    first = _release(root, out, private)
    assert first.exit_code == 0, first.output
    record_path = out / "acme-eval-1.2.0.json"
    before = record_path.read_bytes()

    second = _release(root, out, private)
    assert second.exit_code == 1
    assert "--force" in second.stderr
    assert record_path.read_bytes() == before

    forced = _release(root, out, private, force=True)
    assert forced.exit_code == 0, forced.output


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


def _released_catalogue(tmp_path: Path):
    """Build a two-step catalogue, release and sign it, return the paths."""
    root = tmp_path / "cat"
    _catalogue(root)
    _step(root, "eval/one")
    _step(root, "eval/two")
    private, public = _keypair(tmp_path, "ci")
    out = tmp_path / "out"
    result = _release(root, out, private)
    assert result.exit_code == 0, result.output
    return root, out, public


def test_verify_ok(tmp_path: Path) -> None:
    """A signed, untampered tree verifies and prints the summary line."""
    root, out, public = _released_catalogue(tmp_path)

    result = _invoke(
        [
            "verify",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(out / "acme-eval-1.2.0.sig"),
            "--trust",
            f"ci={public}",
        ]
    )

    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        f"verified acme-eval 1.2.0 ({_COMMIT}) signed by ci; 2 steps match"
    )


def test_verify_tampered_tree(tmp_path: Path) -> None:
    """A modified step implementation fails the content hash check."""
    root, out, public = _released_catalogue(tmp_path)
    (root / "eval/one/main.py").write_text("print('tampered')\n")

    result = _invoke(
        [
            "verify",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(out / "acme-eval-1.2.0.sig"),
            "--trust",
            f"ci={public}",
        ]
    )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "content hash mismatch" in result.stderr


def test_verify_untrusted_key(tmp_path: Path) -> None:
    """A record signed by an untrusted key fails verification."""
    root, out, _ = _released_catalogue(tmp_path)
    _, other_public = _keypair(tmp_path, "other")

    result = _invoke(
        [
            "verify",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(out / "acme-eval-1.2.0.sig"),
            "--trust",
            f"other={other_public}",
        ]
    )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "no trusted signer" in result.stderr


def test_verify_tampered_signature(tmp_path: Path) -> None:
    """An edited signature file fails verification."""
    root, out, public = _released_catalogue(tmp_path)
    signature = out / "acme-eval-1.2.0.sig"
    signature.write_text("QUJDREVG\n")

    result = _invoke(
        [
            "verify",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(signature),
            "--trust",
            f"ci={public}",
        ]
    )

    assert result.exit_code == 1
    assert "error:" in result.stderr


def test_verify_step_subset(tmp_path: Path) -> None:
    """--step verifies only the named steps."""
    root, out, public = _released_catalogue(tmp_path)

    result = _invoke(
        [
            "verify",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(out / "acme-eval-1.2.0.sig"),
            "--trust",
            f"ci={public}",
            "--step",
            "eval/two@1",
        ]
    )

    assert result.exit_code == 0, result.output
    assert "1 steps match" in result.output


def test_verify_unknown_step(tmp_path: Path) -> None:
    """--step naming a step that is not in the record fails."""
    root, out, public = _released_catalogue(tmp_path)

    result = _invoke(
        [
            "verify",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(out / "acme-eval-1.2.0.sig"),
            "--trust",
            f"ci={public}",
            "--step",
            "eval/missing@1",
        ]
    )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "not in the release record" in result.stderr


def test_verify_requires_trust(tmp_path: Path) -> None:
    """verify without --trust is a usage error."""
    root, out, _ = _released_catalogue(tmp_path)

    result = _invoke(
        [
            "verify",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(out / "acme-eval-1.2.0.sig"),
        ]
    )

    assert result.exit_code != 0
    assert "--trust" in result.stderr


def test_verify_bad_trust_value(tmp_path: Path) -> None:
    """A --trust value without NAME= fails with a one-line error."""
    root, out, public = _released_catalogue(tmp_path)

    result = _invoke(
        [
            "verify",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(out / "acme-eval-1.2.0.sig"),
            "--trust",
            str(public),
        ]
    )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "NAME=PUBLIC_PEM" in result.stderr


def test_verify_bad_step_ref(tmp_path: Path) -> None:
    """A --step value that is not name@major fails with a one-line error."""
    root, out, public = _released_catalogue(tmp_path)

    result = _invoke(
        [
            "verify",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(out / "acme-eval-1.2.0.sig"),
            "--trust",
            f"ci={public}",
            "--step",
            "eval/one",
        ]
    )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "name@major" in result.stderr


# ---------------------------------------------------------------------------
# package
# ---------------------------------------------------------------------------


_WHEEL_NAME = "gb_catalogue_acme_eval-1.2.0-py3-none-any.whl"


def _package(root: Path, record: Path, signature: Path, dist: Path, *flags: str):
    """Run ``catalogue package`` and return the CliRunner result."""
    args = [
        "package",
        str(root),
        "--record",
        str(record),
        "--signature",
        str(signature),
        "--out",
        str(dist),
    ]
    args.extend(flags)
    return _invoke(args)


def test_package(tmp_path: Path) -> None:
    """package builds the wheel and the OCI layout and prints both paths."""
    root, out, _public = _released_catalogue(tmp_path)
    dist = tmp_path / "dist"

    result = _package(
        root, out / "acme-eval-1.2.0.json", out / "acme-eval-1.2.0.sig", dist
    )

    assert result.exit_code == 0, result.output
    wheel = dist / _WHEEL_NAME
    assert wheel.is_file()
    assert (dist / "oci-layout").is_file()
    assert (dist / "index.json").is_file()
    assert (dist / "blobs" / "sha256").is_dir()
    assert result.output.splitlines() == [str(wheel), str(dist)]


def test_package_wheel_only(tmp_path: Path) -> None:
    """--no-oci builds only the wheel."""
    root, out, _public = _released_catalogue(tmp_path)
    dist = tmp_path / "dist"

    result = _package(
        root,
        out / "acme-eval-1.2.0.json",
        out / "acme-eval-1.2.0.sig",
        dist,
        "--no-oci",
    )

    assert result.exit_code == 0, result.output
    wheel = dist / _WHEEL_NAME
    assert wheel.is_file()
    assert not (dist / "oci-layout").exists()
    assert result.output.splitlines() == [str(wheel)]


def test_package_oci_only(tmp_path: Path) -> None:
    """--no-wheel builds only the OCI layout."""
    root, out, _public = _released_catalogue(tmp_path)
    dist = tmp_path / "dist"

    result = _package(
        root,
        out / "acme-eval-1.2.0.json",
        out / "acme-eval-1.2.0.sig",
        dist,
        "--no-wheel",
    )

    assert result.exit_code == 0, result.output
    assert not (dist / _WHEEL_NAME).exists()
    assert (dist / "oci-layout").is_file()
    assert result.output.splitlines() == [str(dist)]


def test_package_nothing_to_build(tmp_path: Path) -> None:
    """--no-wheel --no-oci fails with a one-line error."""
    root, out, _public = _released_catalogue(tmp_path)

    result = _invoke(
        [
            "package",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(out / "acme-eval-1.2.0.sig"),
            "--out",
            str(tmp_path / "dist"),
            "--no-wheel",
            "--no-oci",
        ]
    )

    assert result.exit_code == 1
    assert result.output == ""
    assert "error:" in result.stderr
    assert "--wheel" in result.stderr


def test_package_tampered_tree(tmp_path: Path) -> None:
    """A tree that no longer matches the record fails before anything is built."""
    root, out, _public = _released_catalogue(tmp_path)
    (root / "eval/one/main.py").write_text("print('tampered')\n")
    dist = tmp_path / "dist"

    result = _package(
        root, out / "acme-eval-1.2.0.json", out / "acme-eval-1.2.0.sig", dist
    )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "content hash mismatch" in result.stderr
    assert not dist.exists()


def test_package_bad_record(tmp_path: Path) -> None:
    """A record that does not parse fails with a one-line error."""
    root, out, _public = _released_catalogue(tmp_path)
    bad = _write(tmp_path / "bad.json", "not json")

    result = _invoke(
        [
            "package",
            str(root),
            "--record",
            str(bad),
            "--signature",
            str(out / "acme-eval-1.2.0.sig"),
            "--out",
            str(tmp_path / "dist"),
        ]
    )

    assert result.exit_code == 1
    assert "error:" in result.stderr


def test_package_missing_signature(tmp_path: Path) -> None:
    """A missing signature file fails with a one-line error."""
    root, out, _public = _released_catalogue(tmp_path)

    result = _invoke(
        [
            "package",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(out / "missing.sig"),
            "--out",
            str(tmp_path / "dist"),
        ]
    )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "cannot read" in result.stderr


def test_package_empty_signature(tmp_path: Path) -> None:
    """An empty signature file fails with a one-line error."""
    root, out, _public = _released_catalogue(tmp_path)
    empty = _write(tmp_path / "empty.sig", "")

    result = _invoke(
        [
            "package",
            str(root),
            "--record",
            str(out / "acme-eval-1.2.0.json"),
            "--signature",
            str(empty),
            "--out",
            str(tmp_path / "dist"),
        ]
    )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "empty" in result.stderr


# ---------------------------------------------------------------------------
# publish-pypi
# ---------------------------------------------------------------------------


def test_publish_pypi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """publish-pypi reads the password from the named variable and uploads."""
    wheel = _write(tmp_path / "d.whl", b"wheel bytes")
    monkeypatch.setenv("GB_TEST_PASSWORD", "hunter2")

    with mock.patch("gbcommon.catalogue.distribution.publish_wheel") as publish:
        result = _invoke(
            [
                "publish-pypi",
                str(wheel),
                "--upload-url",
                "http://127.0.0.1:8081/",
                "--username",
                "demo",
                "--password-env",
                "GB_TEST_PASSWORD",
            ]
        )

    assert result.exit_code == 0, result.output
    publish.assert_called_once_with(
        Path(wheel), "http://127.0.0.1:8081/", "demo", "hunter2"
    )
    assert result.output.strip() == f"published {wheel} to http://127.0.0.1:8081/"


def test_publish_pypi_unset_password_env(tmp_path: Path) -> None:
    """A variable that is not set fails with a one-line error, before any upload."""
    wheel = _write(tmp_path / "d.whl", b"wheel bytes")

    with mock.patch("gbcommon.catalogue.distribution.publish_wheel") as publish:
        result = _invoke(
            [
                "publish-pypi",
                str(wheel),
                "--upload-url",
                "http://127.0.0.1:8081/",
                "--username",
                "demo",
                "--password-env",
                "GB_TEST_UNSET_PASSWORD",
            ]
        )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "GB_TEST_UNSET_PASSWORD" in result.stderr
    publish.assert_not_called()


def test_publish_pypi_rejected_upload(tmp_path: Path, monkeypatch) -> None:
    """A DistributionError from the index maps to a one-line error."""
    from gbcommon.catalogue.distribution import DistributionError

    wheel = _write(tmp_path / "d.whl", b"wheel bytes")
    monkeypatch.setenv("GB_TEST_PASSWORD", "hunter2")

    with mock.patch(
        "gbcommon.catalogue.distribution.publish_wheel",
        side_effect=DistributionError("POST http://127.0.0.1:8081/: HTTP 403"),
    ):
        result = _invoke(
            [
                "publish-pypi",
                str(wheel),
                "--upload-url",
                "http://127.0.0.1:8081/",
                "--username",
                "demo",
                "--password-env",
                "GB_TEST_PASSWORD",
            ]
        )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "HTTP 403" in result.stderr


# ---------------------------------------------------------------------------
# push-oci
# ---------------------------------------------------------------------------


def test_push_oci(tmp_path: Path) -> None:
    """push-oci pushes the layout and prints registry/repo:tag@digest."""
    layout = tmp_path / "layout"
    layout.mkdir()
    digest = "sha256:" + "ab" * 32

    with mock.patch(
        "gbcommon.catalogue.distribution.push_oci", return_value=digest
    ) as push:
        result = _invoke(
            [
                "push-oci",
                str(layout),
                "--registry",
                "http://127.0.0.1:5001",
                "--repository",
                "acme/eval",
                "--tag",
                "1.2.0",
            ]
        )

    assert result.exit_code == 0, result.output
    push.assert_called_once_with(layout, "http://127.0.0.1:5001", "acme/eval", "1.2.0")
    assert result.output.strip() == (
        f"pushed http://127.0.0.1:5001/acme/eval:1.2.0@{digest}"
    )


def test_push_oci_error(tmp_path: Path) -> None:
    """A DistributionError from the registry maps to a one-line error."""
    from gbcommon.catalogue.distribution import DistributionError

    layout = tmp_path / "layout"
    layout.mkdir()

    with mock.patch(
        "gbcommon.catalogue.distribution.push_oci",
        side_effect=DistributionError("cannot read OCI index"),
    ):
        result = _invoke(
            [
                "push-oci",
                str(layout),
                "--registry",
                "http://127.0.0.1:5001",
                "--repository",
                "acme/eval",
                "--tag",
                "1.2.0",
            ]
        )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "cannot read OCI index" in result.stderr


# ---------------------------------------------------------------------------
# mirror
# ---------------------------------------------------------------------------


def test_mirror_digest_reference(tmp_path: Path) -> None:
    """mirror copies by digest and prints a digest equal to the source."""
    digest = "sha256:" + "cd" * 32

    with mock.patch(
        "gbcommon.catalogue.distribution.copy_oci", return_value=digest
    ) as copy:
        result = _invoke(
            [
                "mirror",
                "--from-registry",
                "http://127.0.0.1:5001",
                "--from-repository",
                "acme/eval",
                "--reference",
                digest,
                "--to-registry",
                "http://127.0.0.1:5002",
                "--to-repository",
                "mirror/eval",
                "--tag",
                "1.2.0",
            ]
        )

    assert result.exit_code == 0, result.output
    copy.assert_called_once_with(
        "http://127.0.0.1:5001",
        "acme/eval",
        digest,
        "http://127.0.0.1:5002",
        "mirror/eval",
        "1.2.0",
    )
    assert result.output.strip() == digest


def test_mirror_tag_reference(tmp_path: Path) -> None:
    """mirror copies by tag and prints the manifest digest."""
    digest = "sha256:" + "ef" * 32

    with mock.patch(
        "gbcommon.catalogue.distribution.copy_oci", return_value=digest
    ) as copy:
        result = _invoke(
            [
                "mirror",
                "--from-registry",
                "http://127.0.0.1:5001",
                "--from-repository",
                "acme/eval",
                "--reference",
                "1.2.0",
                "--to-registry",
                "http://127.0.0.1:5002",
                "--to-repository",
                "mirror/eval",
                "--tag",
                "1.2.0",
            ]
        )

    assert result.exit_code == 0, result.output
    copy.assert_called_once()
    assert result.output.strip() == digest


def test_mirror_digest_mismatch(tmp_path: Path) -> None:
    """A mirrored digest that differs from the source digest fails."""
    source = "sha256:" + "01" * 32
    other = "sha256:" + "02" * 32

    with mock.patch(
        "gbcommon.catalogue.distribution.copy_oci", return_value=other
    ) as copy:
        result = _invoke(
            [
                "mirror",
                "--from-registry",
                "http://127.0.0.1:5001",
                "--from-repository",
                "acme/eval",
                "--reference",
                source,
                "--to-registry",
                "http://127.0.0.1:5002",
                "--to-repository",
                "mirror/eval",
                "--tag",
                "1.2.0",
            ]
        )

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "differs from the source" in result.stderr
    copy.assert_called_once()


def test_mirror_error(tmp_path: Path) -> None:
    """A DistributionError from either registry maps to a one-line error."""
    from gbcommon.catalogue.distribution import DistributionError

    with mock.patch(
        "gbcommon.catalogue.distribution.copy_oci",
        side_effect=DistributionError("blob sha256:x: content does not match"),
    ):
        result = _invoke(
            [
                "mirror",
                "--from-registry",
                "http://127.0.0.1:5001",
                "--from-repository",
                "acme/eval",
                "--reference",
                "1.2.0",
                "--to-registry",
                "http://127.0.0.1:5002",
                "--to-repository",
                "mirror/eval",
                "--tag",
                "1.2.0",
            ]
        )

    assert result.exit_code == 1
    assert "error:" in result.stderr


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------


def _released_wheel(
    tmp_path: Path,
) -> tuple[Path, Path, bytes, str, Path, Path]:
    """Release a catalogue and build its wheel; return the fetch test inputs."""
    root, out, public = _released_catalogue(tmp_path)
    record_json = (out / "acme-eval-1.2.0.json").read_bytes()
    signature = (out / "acme-eval-1.2.0.sig").read_text(encoding="ascii")
    wheel = build_wheel(root, record_json, signature, tmp_path / "dist")
    return root, out, record_json, signature, public, wheel


def _fetch_pypi_args(out: Path, public: Path) -> list[str]:
    """The fetch arguments for the pypi channel."""
    return [
        "fetch",
        "--out",
        str(out),
        "--trust",
        f"ci={public}",
        "--pypi",
        "http://127.0.0.1:8081/simple",
        "--package",
        "gb-catalogue-acme-eval",
        "--version",
        "1.2.0",
    ]


def _fetch_oci_args(out: Path, public: Path) -> list[str]:
    """The fetch arguments for the oci channel."""
    return [
        "fetch",
        "--out",
        str(out),
        "--trust",
        f"ci={public}",
        "--oci-registry",
        "http://127.0.0.1:5002",
        "--oci-repository",
        "mirror/eval",
        "--reference",
        "1.2.0",
    ]


def test_fetch_pypi(tmp_path: Path) -> None:
    """fetch downloads a wheel, unpacks it and verifies the release."""
    _root, _out, _record_json, _signature, public, wheel = _released_wheel(tmp_path)
    fetched = tmp_path / "fetched"

    with mock.patch(
        "gbcommon.catalogue.distribution.fetch_wheel", return_value=wheel
    ) as fetch:
        result = _invoke(_fetch_pypi_args(fetched, public))

    assert result.exit_code == 0, result.output
    fetch.assert_called_once_with(
        "http://127.0.0.1:8081/simple",
        "gb-catalogue-acme-eval",
        "1.2.0",
        fetched,
    )
    tree = fetched / "gb_catalogue_acme_eval" / "tree"
    assert (tree / "eval/one/main.py").read_text() == "print('hello')\n"
    assert result.output.strip() == (
        f"verified acme-eval 1.2.0 ({_COMMIT}) signed by ci via pypi; "
        f"tree at {tree}"
    )


def test_fetch_pypi_error(tmp_path: Path) -> None:
    """A DistributionError from the index maps to a one-line error."""
    from gbcommon.catalogue.distribution import DistributionError

    _root, _out, _record_json, _signature, public, _wheel = _released_wheel(tmp_path)

    with mock.patch(
        "gbcommon.catalogue.distribution.fetch_wheel",
        side_effect=DistributionError("no wheel for gb-catalogue-acme-eval 1.2.0"),
    ):
        result = _invoke(_fetch_pypi_args(tmp_path / "fetched", public))

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "no wheel" in result.stderr


def test_fetch_oci(tmp_path: Path) -> None:
    """fetch pulls an artifact and verifies the release against its tree."""
    root, _out, record_json, signature, public, _wheel = _released_wheel(tmp_path)
    fetched = tmp_path / "fetched"

    def fake_pull(registry, repository, reference, dest):
        tree = Path(dest) / "tree"
        shutil.copytree(root, tree)
        return ReleaseBundle(
            tree=tree, record_json=record_json, signature=signature.strip()
        )

    with mock.patch(
        "gbcommon.catalogue.distribution.pull_oci", side_effect=fake_pull
    ) as pull:
        result = _invoke(_fetch_oci_args(fetched, public))

    assert result.exit_code == 0, result.output
    pull.assert_called_once_with(
        "http://127.0.0.1:5002", "mirror/eval", "1.2.0", fetched
    )
    tree = fetched / "tree"
    assert (tree / "eval/one/main.py").read_text() == "print('hello')\n"
    assert result.output.strip() == (
        f"verified acme-eval 1.2.0 ({_COMMIT}) signed by ci via oci; " f"tree at {tree}"
    )


def test_fetch_oci_tampered_tree(tmp_path: Path) -> None:
    """A fetched tree that does not match the record fails verification."""
    root, _out, record_json, signature, public, _wheel = _released_wheel(tmp_path)

    def fake_pull(registry, repository, reference, dest):
        tree = Path(dest) / "tree"
        shutil.copytree(root, tree)
        (tree / "eval/one/main.py").write_text("print('tampered')\n")
        return ReleaseBundle(
            tree=tree, record_json=record_json, signature=signature.strip()
        )

    with mock.patch("gbcommon.catalogue.distribution.pull_oci", side_effect=fake_pull):
        result = _invoke(_fetch_oci_args(tmp_path / "fetched", public))

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "content hash mismatch" in result.stderr


def test_fetch_oci_error(tmp_path: Path) -> None:
    """A DistributionError from the registry maps to a one-line error."""
    from gbcommon.catalogue.distribution import DistributionError

    _root, _out, _record_json, _signature, public, _wheel = _released_wheel(tmp_path)

    with mock.patch(
        "gbcommon.catalogue.distribution.pull_oci",
        side_effect=DistributionError("catalogue artifact must have 3 layers"),
    ):
        result = _invoke(_fetch_oci_args(tmp_path / "fetched", public))

    assert result.exit_code == 1
    assert "error:" in result.stderr


def test_fetch_untrusted_signer(tmp_path: Path) -> None:
    """A release signed by an untrusted key fails verification."""
    _root, _out, _record_json, _signature, _public, wheel = _released_wheel(tmp_path)
    _, other_public = _keypair(tmp_path, "other")

    with mock.patch("gbcommon.catalogue.distribution.fetch_wheel", return_value=wheel):
        result = _invoke(_fetch_pypi_args(tmp_path / "fetched", other_public))

    assert result.exit_code == 1
    assert "error:" in result.stderr
    assert "no trusted signer" in result.stderr


def test_fetch_requires_exactly_one_channel(tmp_path: Path) -> None:
    """Both channels or neither fail with a one-line error."""
    _root, _out, _record_json, _signature, public, _wheel = _released_wheel(tmp_path)
    out = tmp_path / "fetched"

    both = _invoke(
        [
            "fetch",
            "--out",
            str(out),
            "--trust",
            f"ci={public}",
            "--pypi",
            "http://127.0.0.1:8081/simple",
            "--package",
            "gb-catalogue-acme-eval",
            "--version",
            "1.2.0",
            "--oci-registry",
            "http://127.0.0.1:5002",
            "--oci-repository",
            "mirror/eval",
            "--reference",
            "1.2.0",
        ]
    )
    assert both.exit_code == 1
    assert "exactly one channel" in both.stderr

    neither = _invoke(["fetch", "--out", str(out), "--trust", f"ci={public}"])
    assert neither.exit_code == 1
    assert "exactly one channel" in neither.stderr


def test_fetch_incomplete_channel_options(tmp_path: Path) -> None:
    """A channel without its required options fails with a one-line error."""
    _root, _out, _record_json, _signature, public, _wheel = _released_wheel(tmp_path)
    out = tmp_path / "fetched"

    missing_package = _invoke(
        [
            "fetch",
            "--out",
            str(out),
            "--trust",
            f"ci={public}",
            "--pypi",
            "http://127.0.0.1:8081/simple",
        ]
    )
    assert missing_package.exit_code == 1
    assert "--package" in missing_package.stderr

    missing_reference = _invoke(
        [
            "fetch",
            "--out",
            str(out),
            "--trust",
            f"ci={public}",
            "--oci-registry",
            "http://127.0.0.1:5002",
        ]
    )
    assert missing_reference.exit_code == 1
    assert "--reference" in missing_reference.stderr


# ---------------------------------------------------------------------------
# help
# ---------------------------------------------------------------------------


def test_group_help() -> None:
    """The group lists every subcommand."""
    result = _invoke(["--help"])

    assert result.exit_code == 0, result.output
    for command in (
        "check",
        "diff",
        "keygen",
        "release",
        "verify",
        "package",
        "publish-pypi",
        "push-oci",
        "mirror",
        "fetch",
    ):
        assert command in result.output


@pytest.mark.parametrize(
    "command",
    [
        "check",
        "diff",
        "keygen",
        "release",
        "verify",
        "package",
        "publish-pypi",
        "push-oci",
        "mirror",
        "fetch",
    ],
)
def test_subcommand_help(command: str) -> None:
    """Every subcommand responds to --help with non-empty output."""
    result = _invoke([command, "--help"])

    assert result.exit_code == 0, result.output
    assert "Usage" in result.output


def test_keygen_unwritable_directory_is_one_line_error(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        result = CliRunner(mix_stderr=False).invoke(
            cli,
            [
                "keygen",
                "--private",
                str(locked / "k"),
                "--public",
                str(locked / "k.pub"),
            ],
        )
    finally:
        locked.chmod(0o700)
    assert result.exit_code == 1
    assert result.stderr.startswith("error: cannot write key files:")
    assert result.stderr.count("\n") == 1


# ---------------------------------------------------------------------------
# Integration with the local demo services
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[4]
_DEMO_CATALOGUE = _REPO_ROOT / "demo" / "catalogue" / "repos" / "acme-eval-steps"

_DEMO_ONLY = pytest.mark.skipif(
    os.environ.get("GB_DEMO_REGISTRIES") != "1",
    reason="set GB_DEMO_REGISTRIES=1 to use the local demo services",
)


@pytest.fixture(scope="module")
def demo_release(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """Release a copy of the demo catalogue through the CLI and package it."""
    if os.environ.get("GB_DEMO_REGISTRIES") != "1":
        pytest.skip("set GB_DEMO_REGISTRIES=1 to use the local demo services")
    root = tmp_path_factory.mktemp("demo-catalogue") / "acme-eval-steps"
    shutil.copytree(_DEMO_CATALOGUE, root)
    version = f"0.{int(time.time())}.0"
    manifest_path = root / "catalogue.yaml"
    manifest = yaml.safe_load(manifest_path.read_text())
    manifest["version"] = version
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False))

    keys = tmp_path_factory.mktemp("demo-keys")
    private, public = keys / "signing.pem", keys / "signing.pub"
    result = _invoke(["keygen", "--private", str(private), "--public", str(public)])
    assert result.exit_code == 0, result.output

    out = tmp_path_factory.mktemp("demo-release")
    result = _release(root, out, private)
    assert result.exit_code == 0, result.output
    record = out / f"acme-eval-{version}.json"
    signature = out / f"acme-eval-{version}.sig"

    dist = tmp_path_factory.mktemp("demo-dist")
    result = _package(root, record, signature, dist)
    assert result.exit_code == 0, result.output
    wheel, layout = result.output.splitlines()
    return {
        "root": root,
        "version": version,
        "record": record,
        "signature": signature,
        "public": public,
        "wheel": Path(wheel),
        "layout": Path(layout),
    }


@_DEMO_ONLY
def test_demo_publish_pypi_and_fetch(
    demo_release: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """publish-pypi uploads to the demo index and fetch --pypi verifies it."""
    monkeypatch.setenv("GB_DEMO_PASSWORD", "demo")
    result = _invoke(
        [
            "publish-pypi",
            str(demo_release["wheel"]),
            "--upload-url",
            "http://127.0.0.1:8081/",
            "--username",
            "demo",
            "--password-env",
            "GB_DEMO_PASSWORD",
        ]
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip() == (
        f"published {demo_release['wheel']} to http://127.0.0.1:8081/"
    )

    fetched = tmp_path / "fetched"
    result = _invoke(
        [
            "fetch",
            "--out",
            str(fetched),
            "--trust",
            f"demo={demo_release['public']}",
            "--pypi",
            "http://127.0.0.1:8081/simple",
            "--package",
            "gb-catalogue-acme-eval",
            "--version",
            demo_release["version"],
        ]
    )
    assert result.exit_code == 0, result.output
    tree = fetched / "gb_catalogue_acme_eval" / "tree"
    assert result.output.strip() == (
        f"verified acme-eval {demo_release['version']} ({_COMMIT}) "
        f"signed by demo via pypi; tree at {tree}"
    )
    assert (tree / "catalogue.yaml").is_file()


@_DEMO_ONLY
def test_demo_push_mirror_fetch_oci(demo_release: dict, tmp_path: Path) -> None:
    """push-oci, mirror and fetch --oci round-trip through the demo registries."""
    repository = "acme/eval-steps"
    version = demo_release["version"]
    result = _invoke(
        [
            "push-oci",
            str(demo_release["layout"]),
            "--registry",
            "http://127.0.0.1:5001",
            "--repository",
            repository,
            "--tag",
            version,
        ]
    )
    assert result.exit_code == 0, result.output
    digest = result.output.strip().rsplit("@", 1)[1]
    assert result.output.strip() == (
        f"pushed http://127.0.0.1:5001/{repository}:{version}@{digest}"
    )
    assert digest.startswith("sha256:")

    result = _invoke(
        [
            "mirror",
            "--from-registry",
            "http://127.0.0.1:5001",
            "--from-repository",
            repository,
            "--reference",
            digest,
            "--to-registry",
            "http://127.0.0.1:5002",
            "--to-repository",
            repository,
            "--tag",
            version,
        ]
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip() == digest

    fetched = tmp_path / "fetched"
    result = _invoke(
        [
            "fetch",
            "--out",
            str(fetched),
            "--trust",
            f"demo={demo_release['public']}",
            "--oci-registry",
            "http://127.0.0.1:5002",
            "--oci-repository",
            repository,
            "--reference",
            digest,
        ]
    )
    assert result.exit_code == 0, result.output
    tree = fetched / "tree"
    assert result.output.strip() == (
        f"verified acme-eval {version} ({_COMMIT}) "
        f"signed by demo via oci; tree at {tree}"
    )
    assert (tree / "catalogue.yaml").is_file()
