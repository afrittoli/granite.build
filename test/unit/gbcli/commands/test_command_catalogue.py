#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""CLI-level tests for ``gb catalogue``: the offline CI and release commands.

Builds small catalogue trees in ``tmp_path`` and drives the click group with
CliRunner, covering each command's success path and its error exits.
"""

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from gbcli.commands.command_catalogue import cli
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


def _release(
    root: Path, out: Path, private: Path, commit: str = _COMMIT, force: bool = False
):
    """Run ``catalogue release`` and return the CliRunner result."""
    args = [
        "release",
        str(root),
        "--commit",
        commit,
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
    assert [step.name for step in record.steps] == ["eval/one", "eval/two"]
    # The stored signature verifies the stored record bytes under the key.
    verify_blob(
        record_path.read_bytes(), signature_path.read_text(), public.read_bytes()
    )
    # The summary names the record path, the step count and each hash.
    lines = result.output.splitlines()
    assert lines[0] == str(record_path)
    assert lines[1] == "2 steps"
    assert len(lines) == 4
    assert all(line.startswith("eval/") and "sha256:" in line for line in lines[2:])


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
# help
# ---------------------------------------------------------------------------


def test_group_help() -> None:
    """The group lists every subcommand."""
    result = _invoke(["--help"])

    assert result.exit_code == 0, result.output
    for command in ("check", "diff", "keygen", "release", "verify"):
        assert command in result.output


@pytest.mark.parametrize("command", ["check", "diff", "keygen", "release", "verify"])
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
