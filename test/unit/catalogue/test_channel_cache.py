#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The channel cache: refresh, overlap, admission state, space updates.

Channel and step repos are working git repos under ``git+file://`` URIs,
signed with keys from :func:`gbcommon.catalogue.signing.generate_keypair`;
the channel repo carries its own key and its repositories' signer keys as
``keys/<fingerprint>.pem``, as the cache expects.
"""

import json
import shutil
import threading
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from libgbtest.catalogue import (
    git,
    new_keypair,
    release_channel,
    release_step,
    step_definition,
)

from gbcommon.catalogue.channel import load_channel_index, sign_channel_index
from gbcommon.catalogue.signing import public_key_fingerprint, sign_blob
from gbcommon.catalogue.steprelease import build_step_release_record
from gbserver.catalogue import channel_cache, store
from gbserver.catalogue.channel_cache import (
    ADMITTED,
    HELD,
    PENDING,
    REJECTED,
    WITHDRAWN,
    ChannelCache,
    ChannelCacheError,
    due,
)
from gbserver.catalogue.channels_config import (
    SpaceChannel,
    parse_accepted_channels,
)
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.store import FetchError

pytestmark = pytest.mark.standalone

STEP = "eval/score"


def _accepted(channel, gate=None, name=None):
    """The channel as an ``accepted_channels`` entry, parsed and checked."""
    entry = {
        "name": name or channel.name,
        "uri": channel.uri,
        "keys": [channel.fingerprint],
    }
    if gate is not None:
        entry["gate"] = gate
    return parse_accepted_channels([entry])[0]


def _publish(channel, step, spec, **kwargs):
    """Publish an index distributing ``step`` with the step spec (``spec``)."""
    return channel.publish(
        channel.index([step.repository_entry(steps={STEP: spec})]),
        keys={public_key_fingerprint(step.public_key.read_bytes()): step.public_key},
        **kwargs,
    )


def test_refresh_admits_a_range_resolved_from_tags(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0", "2.0.0"))
    channel = release_channel(tmp_path)
    commit = _publish(channel, step, {"range": ">=1,<2"})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1,<2"})

    result = cache.refresh(accepted, [accepted])

    assert result.index_commit == commit
    assert result.previous_commit == ""
    # The range is resolved against the repo's <step>/v* tags: 1.0.0 and
    # 1.1.0 are offered and admitted, the out-of-range 2.0.0 tag is not.
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}}
    assert cache.index_commit(channel.name) == commit
    assert cache.admission(channel.name) == result.versions


def test_refresh_takes_an_exact_versions_list(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": ADMITTED}}


def test_a_range_entry_is_resolved_through_its_mirror(tmp_path: Path) -> None:
    """A ``range:`` entry lists the step repo's tags through the mirrors.

    Every other network read of the refresh applies ``channel_mirrors:``
    rewrites; without the tag listing doing the same, a deployment whose
    only route to a step repository is its mirror (the air-gap case the
    setting exists for) could never refresh a channel that uses a
    ``range:`` entry for it.
    """
    import shutil

    from gbserver.catalogue.settings import override_catalogue_settings
    from gbserver.types.deployment import GBServerDeploymentSettings

    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    commit = _publish(channel, step, {"range": ">=1,<2"})
    # An internal mirror of the step repo, and the upstream repo gone:
    # only the mirror's rewrite can serve the tags (and the releases).
    mirror = tmp_path / "mirror-repo"
    shutil.copytree(step.work, mirror)
    shutil.rmtree(step.work)
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1,<2"})

    settings = GBServerDeploymentSettings(
        channel_mirrors=[{"from": step.uri, "to": f"git+file://{mirror}"}]
    )
    with override_catalogue_settings(settings):
        result = cache.refresh(accepted, [accepted])

    assert result.index_commit == commit
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}}
    assert cache.pinned_offered(channel.name, commit) == {STEP: ["1.0.0", "1.1.0"]}


def test_an_unlistable_range_entry_does_not_abort_the_refresh(
    tmp_path: Path, caplog
) -> None:
    """A step whose tags cannot be listed is left out, not fatal.

    A release copy that cannot be fetched or verified is skipped and
    retried on the next refresh; a ``range:`` entry whose repository
    cannot be listed behaves the same way, instead of failing every other
    repository's steps with it. A previously pinned list for an unchanged
    commit is kept, so a repository that is unreachable only sometimes
    never narrows what the channel offers.
    """
    import shutil

    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    other = release_step(
        tmp_path, step="eval/other", versions=("1.0.0",), key_stem="other"
    )
    channel = release_channel(tmp_path)
    commit = channel.publish(
        channel.index(
            [
                step.repository_entry(steps={STEP: {"range": ">=1,<2"}}),
                other.repository_entry(steps={"eval/other": {"versions": ["1.0.0"]}}),
            ]
        ),
        keys={
            public_key_fingerprint(step.public_key.read_bytes()): step.public_key,
            public_key_fingerprint(other.public_key.read_bytes()): other.public_key,
        },
    )
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1,<2"})

    # The step repo is gone: its range cannot be resolved from anywhere.
    # The refresh still succeeds, resolves the other repository's step and
    # reports the unlistable one.
    away = tmp_path / "away"
    shutil.move(step.work, away)
    with caplog.at_level("WARNING"):
        result = cache.refresh(accepted, [accepted])

    assert result.index_commit == commit
    assert result.versions == {"eval/other": {"1.0.0": ADMITTED}}
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    ]
    assert any(
        f"cannot list the tags of {step.uri}" in message for message in warnings
    ), warnings
    # No pinned list was written for the unresolvable step; the resolution
    # of an accepted index fails closed for it, never inventing versions.
    assert cache.pinned_offered(channel.name, commit) == {"eval/other": ["1.0.0"]}

    # The repository comes back (the same repo, moved away and back): the
    # next refresh of the same commit resolves and pins its list, and the
    # versions it offers are decided then — the earlier refresh decided
    # nothing for the step.
    shutil.move(away, step.work)
    result = cache.refresh(accepted, [accepted])
    assert result.versions == {
        STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED},
        "eval/other": {"1.0.0": ADMITTED},
    }
    assert cache.pinned_offered(channel.name, commit) == {
        STEP: ["1.0.0", "1.1.0"],
        "eval/other": ["1.0.0"],
    }

    # The repository goes away again: the pinned list of the unchanged
    # commit is kept — the refresh does not narrow what the index offers
    # because a listing failed, and the admitted versions stay admitted on
    # their stored releases.
    shutil.move(step.work, away)
    result = cache.refresh(accepted, [accepted])
    assert result.versions[STEP] == {"1.0.0": ADMITTED, "1.1.0": ADMITTED}
    assert cache.pinned_offered(channel.name, commit) == {
        STEP: ["1.0.0", "1.1.0"],
        "eval/other": ["1.0.0"],
    }
    shutil.move(away, step.work)


def test_bad_signature_keeps_the_old_index(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    first = _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])

    # A new index, signed by a key the deployment did not accept.
    step.release("1.1.0")
    mallory_private, _mallory_public = new_keypair(tmp_path, "mallory")
    wrong = sign_channel_index(
        load_channel_index(channel.work), mallory_private.read_bytes()
    )
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]}, signature=wrong)

    with pytest.raises(ChannelCacheError, match="no accepted key verified"):
        cache.refresh(accepted, [accepted])
    assert cache.index_commit(channel.name) == first
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}


def test_a_repository_claimed_by_two_channels_is_refused(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    acme = release_channel(tmp_path, name="acme")
    other = release_channel(tmp_path, name="other", key_stem="channel-other")
    _publish(acme, step, {"versions": ["1.0.0"]})
    _publish(other, step, {"versions": ["1.0.0"]})
    accepted_acme = _accepted(acme)
    accepted_other = _accepted(other)
    cache = ChannelCache(tmp_path / "store")

    cache.refresh(accepted_acme, [accepted_acme, accepted_other])
    with pytest.raises(ChannelCacheError, match="is claimed by both") as refused:
        cache.refresh(accepted_other, [accepted_acme, accepted_other])
    # The error names both channels that claim the repository.
    assert "'acme'" in str(refused.value) and "'other'" in str(refused.value)
    # The refused refresh cached nothing of the second channel.
    assert cache.index_commit("other") == ""
    assert cache.admission("other") == {}


def test_withdrawn_versions_never_come_back(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    _publish(channel, step, {"range": ">=1", "withdrawn": ["1.1.0"]})
    result = cache.refresh(accepted, [accepted])
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": WITHDRAWN}}

    # The index drops the withdrawal: the version stays withdrawn.
    _publish(channel, step, {"range": ">=1"})
    result = cache.refresh(accepted, [accepted])
    assert result.versions[STEP]["1.1.0"] == WITHDRAWN

    # An admin withdrawal behaves the same, and records its reason.
    cache.withdraw(channel.name, STEP, "1.0.0", "broken upstream")
    assert cache.admission(channel.name)[STEP]["1.0.0"] == WITHDRAWN
    assert cache.reasons(channel.name) == {f"{STEP}/1.0.0": "broken upstream"}
    with pytest.raises(ChannelCacheError, match="never comes back"):
        cache.approve(accepted, STEP, "1.0.0")


def test_pending_then_approve(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    # The version is outside the auto-admit range and waits for an approval.
    accepted = _accepted(channel, gate={"auto_admit": ">=2", "manual_approval": True})

    result = cache.refresh(accepted, [accepted])
    assert result.versions == {STEP: {"1.0.0": PENDING}}

    state = cache.approve(accepted, STEP, "1.0.0")
    assert state == ADMITTED
    assert cache.status(channel.name)["versions"] == {STEP: {"1.0.0": ADMITTED}}

    # Approving a version the channel does not offer is refused.
    with pytest.raises(ChannelCacheError, match="offers no"):
        cache.approve(accepted, STEP, "9.9.9")


def test_hold_majors_keeps_a_new_major_pending(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"range": ">=1,<3"})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(
        channel,
        gate={"auto_admit": ">=1,<3", "manual_approval": True, "hold_majors": True},
    )

    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}

    # A new major is in the auto-admit range but held back.
    step.release("2.0.0")
    _publish(channel, step, {"range": ">=1,<3"})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {
        STEP: {"1.0.0": ADMITTED, "2.0.0": PENDING}
    }

    # Without hold_majors the same major is admitted.
    other = release_channel(tmp_path, name="loose", key_stem="channel-loose")
    step.release("2.1.0")
    _publish(other, step, {"range": ">=1,<3"})
    accepted_loose = _accepted(
        other, gate={"auto_admit": ">=1,<3", "hold_majors": False}, name="loose"
    )
    cache.refresh(accepted_loose, [accepted_loose])
    assert cache.admission("loose") == {
        STEP: {"1.0.0": ADMITTED, "2.0.0": ADMITTED, "2.1.0": ADMITTED}
    }


def test_space_accepts_an_index_only_after_a_successful_refresh(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    first = _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    with pytest.raises(ChannelCacheError, match="never refreshed"):
        cache.update_space("demo", channel.name)

    cache.refresh(accepted, [accepted])
    assert cache.update_space("demo", channel.name) == first
    assert cache.space_commit("demo", channel.name) == first

    # A refresh that fails (a tampered index) leaves the space's accepted
    # commit alone: the update only runs after a successful refresh.
    mallory_private, _mallory_public = new_keypair(tmp_path, "mallory")
    wrong = sign_channel_index(
        load_channel_index(channel.work), mallory_private.read_bytes()
    )
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]}, signature=wrong)
    with pytest.raises(ChannelCacheError, match="no accepted key verified"):
        cache.refresh(accepted, [accepted])
    assert cache.space_commit("demo", channel.name) == first
    assert cache.index_commit(channel.name) == first


def test_update_space_moves_to_the_new_index(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    first = _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    cache.update_space("demo", channel.name)
    assert cache.space_commit("demo", channel.name) == first

    step.release("1.1.0")
    second = _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
    result = cache.refresh(accepted, [accepted])
    assert result.previous_commit == first
    assert cache.update_space("demo", channel.name) == second
    assert cache.space_commit("demo", channel.name) == second


def test_due_reads_the_schedule(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 12, 0, 0)
    # Without a schedule a subscription is always due.
    unscheduled = SpaceChannel(name="acme")
    assert due(unscheduled, None, now)
    assert due(unscheduled, now - timedelta(minutes=1), now)
    hourly = SpaceChannel(name="acme", schedule="@hourly")
    assert due(hourly, None, now)
    assert not due(hourly, now - timedelta(minutes=59), now)
    assert due(hourly, now - timedelta(hours=1), now)
    assert due(
        SpaceChannel(name="acme", schedule="@daily"), now - timedelta(days=1), now
    )
    assert not due(
        SpaceChannel(name="acme", schedule="@daily"), now - timedelta(hours=23), now
    )
    assert due(
        SpaceChannel(name="acme", schedule="@weekly"),
        now - timedelta(weeks=1),
        now,
    )
    # A cron string cannot be read without a cron library: refused, not
    # silently never (or always) run.
    with pytest.raises(ChannelCacheError, match="unsupported schedule"):
        due(SpaceChannel(name="acme", schedule="0 6 * * *"), None, now)


# ── security regressions ─────────────────────────────────────────────────────


def test_a_release_record_of_another_step_or_version_is_refused(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    # A valid, signed record of eval/score 9.9.9 planted at the 1.9.0 slot,
    # and one of eval/judge 9.9.9 — cut in this very repo, so the commit it
    # names fetches — planted at the 2.0.0 slot.  Without the record being
    # bound to the (step, version) being admitted, the refresh would admit
    # both slots on the planted records' content.
    step.release("9.9.9")
    (step.work / STEP / "1.9.0.json").write_bytes(
        (step.work / STEP / "9.9.9.json").read_bytes()
    )
    (step.work / STEP / "1.9.0.sig").write_text(
        (step.work / STEP / "9.9.9.sig").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    judge = step.work / "eval" / "judge"
    judge.mkdir(parents=True)
    (judge / "definition.yaml").write_text(
        yaml.safe_dump(step_definition("eval/judge", "9.9.9")), encoding="utf-8"
    )
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "release eval/judge 9.9.9")
    judge_commit = git(step.work, "rev-parse", "HEAD")
    judge_record = build_step_release_record(
        step.work, "eval/judge", judge_commit, source=step.uri
    )
    (step.work / STEP / "2.0.0.json").write_bytes(judge_record.to_canonical_json())
    (step.work / STEP / "2.0.0.sig").write_text(
        sign_blob(judge_record.to_canonical_json(), step.private_key.read_bytes()),
        encoding="utf-8",
    )
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "plant mismatched records")

    _publish(channel, step, {"versions": ["1.0.0", "1.9.0", "2.0.0"]})
    result = cache.refresh(accepted, [accepted])

    # Only the version whose record names it is admitted.
    assert result.versions == {STEP: {"1.0.0": ADMITTED}}


def test_a_version_whose_description_does_not_match_is_left_out(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=())
    # The release's tree carries a bash implementation of the step.
    impl = step.work / STEP / "bash-v1"
    impl.mkdir(parents=True)
    (impl / "step.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "score",
                "implements": f"{STEP}@1",
                "environment_configs": {"Bash": {}},
            }
        ),
        encoding="utf-8",
    )
    step.release("1.0.0")
    # The record is rewritten with a description that drops the
    # implementation, re-signed with the repository's own key: the
    # signature verifies, but the description no longer describes the tree
    # the commit names, so the version is left out as for a content hash
    # mismatch.
    record = json.loads((step.work / STEP / "1.0.0.json").read_bytes())
    record["description"]["implementations"] = []
    tampered = json.dumps(
        record, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    (step.work / STEP / "1.0.0.json").write_bytes(tampered)
    (step.work / STEP / "1.0.0.sig").write_text(
        sign_blob(tampered, step.private_key.read_bytes()), encoding="utf-8"
    )
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "drop the description")

    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    result = cache.refresh(accepted, [accepted])

    assert result.versions == {}
    assert cache.admission(channel.name) == {}


def test_a_head_commit_that_is_not_hex_is_refused(tmp_path: Path) -> None:
    channel = release_channel(tmp_path)
    accepted = _accepted(channel)
    cache = ChannelCache(tmp_path / "store")

    # The channel repo is fetched before its index signature is verified,
    # so its ls-remote output is untrusted: a 40-character head that is not
    # hex (a git option, or a path escape) is refused, never passed to git
    # or used as a cache path.
    for head in ("--upload-pack=" + "x" * 26, "../" * 13 + "x"):
        with patch.object(store, "_run_git", return_value=f"{head}\tHEAD\n".encode()):
            with pytest.raises(FetchError, match="is not a commit id"):
                store.resolve_head(channel.uri)
            with pytest.raises(ChannelCacheError, match="cannot fetch"):
                cache.refresh(accepted, [accepted])
    assert not (cache.root / "channels" / channel.name).exists()


def test_a_step_moving_to_another_repository_is_reverified(tmp_path: Path) -> None:
    first = release_step(tmp_path, step=STEP, versions=("1.0.0",), key_stem="score-a")
    second = release_step(tmp_path, step=STEP, versions=("1.0.0",), key_stem="score-b")
    channel = release_channel(tmp_path)
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    _publish(channel, first, {"versions": ["1.0.0"]})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}

    # The channel moves the step to a second repository whose release
    # record does not verify (a stale signature): the admitted state
    # decided under the first repository is held for an approval, not
    # dropped, and not admitted from the new repository.
    (second.work / STEP / "1.0.0.sig").write_text("not a signature", encoding="utf-8")
    git(second.work, "add", "-A")
    git(second.work, "commit", "-q", "-m", "stale signature")
    _publish(channel, second, {"versions": ["1.0.0"]})
    result = cache.refresh(accepted, [accepted])
    assert result.versions == {STEP: {"1.0.0": HELD}}
    (reason,) = result.held[STEP].values()
    assert "moved to another repository" in reason
    assert cache.admission(channel.name) == {STEP: {"1.0.0": HELD}}


def test_refresh_holds_a_version_whose_record_no_longer_verifies(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}

    # The step repo's record is rewritten with a broken signature: the
    # next refresh re-verifies every admitted version and holds the one
    # that no longer verifies, with a reason, instead of leaving it
    # admitted (or withdrawing it).
    record = (step.work / STEP / "1.0.0.json").read_bytes()
    (step.work / STEP / "1.0.0.sig").write_text("not a signature", encoding="utf-8")
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "break the record")

    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": HELD}}
    (reason,) = result.held[STEP].values()
    assert "does not verify" in reason
    assert cache.admission(channel.name) == {STEP: {"1.0.0": HELD}}
    assert cache.held_reasons(channel.name) == result.held
    assert cache.status(channel.name)["held"] == result.held

    # An approval re-verifies first and refuses while the record still
    # fails, with the reason it was held for.
    with pytest.raises(ChannelCacheError, match="held and does not verify"):
        cache.approve(accepted, STEP, "1.0.0")
    assert cache.admission(channel.name) == {STEP: {"1.0.0": HELD}}

    # A further refresh keeps the version held (only an approval brings
    # one back) and keeps its reason.
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": HELD}}
    assert cache.held_reasons(channel.name)[STEP]["1.0.0"] == reason

    # The record is signed again with the repository's signer: the
    # approval re-verifies it and brings the version back, clearing the
    # held reason.
    (step.work / STEP / "1.0.0.sig").write_text(
        sign_blob(record, step.private_key.read_bytes()), encoding="utf-8"
    )
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "fix the record")
    assert cache.approve(accepted, STEP, "1.0.0") == ADMITTED
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}
    assert cache.held_reasons(channel.name) == {}


def test_refresh_holds_a_version_whose_signer_key_is_dropped(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])

    # A new index that no longer carries the repository's signer key: the
    # admitted version cannot be verified against a trusted key anymore,
    # so it is held rather than silently kept admitted.
    signer = public_key_fingerprint(step.public_key.read_bytes())
    (channel.work / "keys" / f"{signer}.pem").unlink()
    entry = step.repository_entry(steps={STEP: {"versions": ["1.0.0"]}})
    channel.publish(channel.index([entry]), keys={})

    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": HELD}}
    (reason,) = result.held[STEP].values()
    assert "carries no key for the repository's signer" in reason
    assert cache.held_reasons(channel.name) == result.held

    # A withdrawal still works on a held version (it is terminal whatever
    # the state) and drops the held reason with it.
    cache.withdraw(channel.name, STEP, "1.0.0", "compromised signer")
    assert cache.admission(channel.name) == {STEP: {"1.0.0": WITHDRAWN}}
    assert cache.held_reasons(channel.name) == {}


def test_approve_and_withdraw_wait_for_the_channel_lock(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=2", "manual_approval": True})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": PENDING}}

    # While the channel's lock is held, an approval waits: the
    # read-modify-write of the admission state is serialised per channel,
    # so a concurrent admin call is never overwritten by a stale copy.
    with cache._channel_lock(channel.name):
        approver = threading.Thread(
            target=cache.approve, args=(accepted, STEP, "1.0.0")
        )
        approver.start()
        approver.join(1.0)
        assert approver.is_alive(), "approve must wait for the channel lock"
    approver.join(30)
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}

    # A withdrawal waits the same way, and stays withdrawn.
    with cache._channel_lock(channel.name):
        withdrawer = threading.Thread(
            target=cache.withdraw,
            args=(channel.name, STEP, "1.0.0", "broken upstream"),
        )
        withdrawer.start()
        withdrawer.join(1.0)
        assert withdrawer.is_alive(), "withdraw must wait for the channel lock"
    withdrawer.join(30)
    assert cache.admission(channel.name) == {STEP: {"1.0.0": WITHDRAWN}}


def test_withdraw_refuses_a_version_the_channel_never_offered(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])

    # A leading-zero spelling and a version the channel never offered:
    # both refused, so an intended withdrawal cannot silently miss the
    # version that keeps resolving.
    with pytest.raises(ChannelCacheError, match="canonical"):
        cache.withdraw(channel.name, STEP, "01.2.3", "typoed spelling")
    with pytest.raises(ChannelCacheError, match="never offered"):
        cache.withdraw(channel.name, STEP, "9.9.9", "never distributed")
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}
    assert cache.reasons(channel.name) == {}


def test_withdraw_accepts_a_version_the_channel_offers_but_never_processed(
    tmp_path: Path,
) -> None:
    """An offered version with no admission entry can be withdrawn.

    A version whose release copy could not be fetched or verified is left
    out of the admission state entirely, and a step whose only offered
    version is such leaves no entry at all — but the channel *does* offer
    them, and an operator must be able to tombstone a known-bad version
    they can see in the index. The withdrawal records the state and the
    reason exactly as for a processed version.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    other = release_step(
        tmp_path, step="eval/other", versions=("2.0.0",), key_stem="other"
    )
    channel = release_channel(tmp_path)
    # 1.1.0's record is broken, so it is never admitted; eval/other's only
    # version is broken too, so the step leaves no admission entry at all.
    (step.work / STEP / "1.1.0.sig").write_text("not a signature", encoding="utf-8")
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "break the 1.1.0 record")
    (other.work / "eval" / "other" / "2.0.0.sig").write_text(
        "not a signature", encoding="utf-8"
    )
    git(other.work, "add", "-A")
    git(other.work, "commit", "-q", "-m", "break the 2.0.0 record")
    commit = channel.publish(
        channel.index(
            [
                step.repository_entry(steps={STEP: {"versions": ["1.0.0", "1.1.0"]}}),
                other.repository_entry(steps={"eval/other": {"versions": ["2.0.0"]}}),
            ]
        ),
        keys={
            public_key_fingerprint(step.public_key.read_bytes()): step.public_key,
            public_key_fingerprint(other.public_key.read_bytes()): other.public_key,
        },
    )
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}

    # A version with no admission entry: withdrawn through the pinned
    # offered list, and the reason recorded.
    cache.withdraw(channel.name, STEP, "1.1.0", "known bad")
    assert cache.admission(channel.name)[STEP]["1.1.0"] == WITHDRAWN
    assert cache.reasons(channel.name) == {f"{STEP}/1.1.0": "known bad"}

    # A step with no admission entry at all, and no pinned list either
    # (a cache written by an older server): withdrawn through the cached
    # index entry's own versions list.
    cache._offered_path(channel.name, commit).unlink()
    cache.withdraw(channel.name, "eval/other", "2.0.0", "known bad too")
    assert cache.admission(channel.name)["eval/other"] == {"2.0.0": WITHDRAWN}
    assert cache.reasons(channel.name)[f"eval/other/2.0.0"] == "known bad too"

    # A version the channel does not offer is still refused.
    with pytest.raises(ChannelCacheError, match="never offered"):
        cache.withdraw(channel.name, STEP, "9.9.9", "never distributed")


def test_a_records_uri_is_fetched_through_its_git_transport(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    # A records URI in the human-facing file form, one the index parser
    # accepts: the refresh fetches it through the git+file transport, as
    # the store's fetch policy requires, instead of leaving the version
    # silently out of every refresh.
    entry = step.repository_entry(
        steps={STEP: {"versions": ["1.0.0"]}}, records=f"file://{step.work}"
    )
    channel.publish(
        channel.index([entry]),
        keys={public_key_fingerprint(step.public_key.read_bytes()): step.public_key},
    )
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": ADMITTED}}


def test_an_offered_list_inside_the_fetched_tree_is_ignored(
    tmp_path: Path,
) -> None:
    """The pinned offered list is server state, never read from the tree.

    A hostile mirror or index publisher can ship the genuine signed
    ``channel.yaml`` together with an ``offered.json`` of its own; the
    refresh must resolve and pin the offered versions itself (here: both
    versions the signed index offers, not the planted list's one) and keep
    the pinned list outside the fetched tree.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    # A planted list the fetched tree carries: a hostile suppression of one
    # of the two versions the signed index offers.
    planted = json.dumps({STEP: ["1.1.0"]})
    (channel.work / "offered.json").write_text(planted, encoding="utf-8")
    commit = _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    result = cache.refresh(accepted, [accepted])

    # Both index versions were offered and admitted, the planted list none
    # of its own: the tree's file changed nothing.
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}}
    tree = cache.index_tree(channel.name, commit)
    # The planted file is still in the fetched tree, ignored, and the
    # server's pinned state lives outside it.
    assert (tree / "offered.json").read_text(encoding="utf-8") == planted
    assert not (tree / "offered.json").samefile(
        cache._offered_path(channel.name, commit)
    )
    assert cache.pinned_offered(channel.name, commit) == {STEP: ["1.0.0", "1.1.0"]}


def test_refresh_writes_the_index_before_the_admission_state(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    first = _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])

    # A crash between the two state writes leaves the admission state
    # lagging the recorded index, never ahead of it.
    step.release("1.1.0")
    second = _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
    written = []
    original = channel_cache._atomic_write

    def fail_on_the_admission(target: Path, data: bytes) -> None:
        written.append(target.name)
        if target.name == "admission.json":
            raise OSError("crash between the state writes")
        original(target, data)

    with patch.object(channel_cache, "_atomic_write", new=fail_on_the_admission):
        with pytest.raises(OSError, match="crash between the state writes"):
            cache.refresh(accepted, [accepted])
    assert written.index("index.json") < written.index("admission.json")


# ---------------------------------------------------------------------------
# A channel accepted at an OCI or PyPI location
# ---------------------------------------------------------------------------


def test_refresh_accepts_a_channel_at_an_oci_location(
    tmp_path: Path, monkeypatch
) -> None:
    """A channel whose signed index is published to an OCI registry.

    The accepted channel's ``uri`` names the registry and repository; the
    refresh pulls the ``index`` tag, verifies the ``channel.yaml`` signature
    as from git, and records the manifest digest as the index's identity.
    """
    from libgbtest.oci import FakeRegistry, serve

    from gbcommon.catalogue.distribution import (
        build_channel_oci_layout,
        push_oci,
    )

    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    layout = build_channel_oci_layout(
        channel.work, channel.name, "1.0.0", tmp_path / "layout"
    )
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    digest = push_oci(layout, "https://registry.example", "acme/channel", "index")

    cache = ChannelCache(tmp_path / "store")
    accepted = parse_accepted_channels(
        [
            {
                "name": channel.name,
                "uri": "oci+https://registry.example/acme/channel",
                "keys": [channel.fingerprint],
                "gate": {"auto_admit": ">=1"},
            }
        ]
    )[0]

    result = cache.refresh(accepted, [accepted])

    # The index's identity is the digest of the manifest served.
    assert result.index_commit == digest.replace(":", "-", 1)
    assert result.versions == {STEP: {"1.0.0": ADMITTED}}
    assert cache.cached_index(channel.name).channel == channel.name
    # The space accepts and resolves through it like a git channel.
    cache.update_space("demo", channel.name)
    assert cache.space_commit("demo", channel.name) == result.index_commit


def test_refresh_accepts_a_channel_at_a_pypi_location(tmp_path: Path) -> None:
    """A channel whose signed index is published to a package index."""
    from libgbtest.pypi import PyPIServer

    from gbcommon.catalogue.distribution import build_channel_wheel

    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    wheel = build_channel_wheel(channel.work, channel.name, "1.0.0", tmp_path / "dist")
    with PyPIServer(tmp_path / "dist") as index:
        cache = ChannelCache(tmp_path / "store")
        accepted = parse_accepted_channels(
            [
                {
                    "name": channel.name,
                    "uri": f"pypi+{index.simple_url}",
                    "keys": [channel.fingerprint],
                    "gate": {"auto_admit": ">=1"},
                }
            ]
        )[0]

        result = cache.refresh(accepted, [accepted])

    # The index's identity is the digest of the wheel served.
    import hashlib as _hashlib

    assert (
        result.index_commit
        == "sha256-" + _hashlib.sha256(wheel.read_bytes()).hexdigest()
    )
    assert result.versions == {STEP: {"1.0.0": ADMITTED}}
    assert cache.cached_index(channel.name).channel == channel.name


def test_refresh_picks_the_newest_index_wheel(tmp_path: Path) -> None:
    """A refresh of a PyPI channel moves to the newest published index."""
    from libgbtest.pypi import PyPIServer

    from gbcommon.catalogue.distribution import build_channel_wheel

    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    first = build_channel_wheel(channel.work, channel.name, "1.0.0", tmp_path / "v1")
    served = tmp_path / "served"
    served.mkdir()
    served.joinpath(first.name).write_bytes(first.read_bytes())
    cache = ChannelCache(tmp_path / "store")
    with PyPIServer(served) as index:
        accepted = parse_accepted_channels(
            [
                {
                    "name": channel.name,
                    "uri": f"pypi+{index.simple_url}",
                    "keys": [channel.fingerprint],
                    "gate": {"auto_admit": ">=1"},
                }
            ]
        )[0]
        result = cache.refresh(accepted, [accepted])
        assert result.index_commit == "sha256-" + _sha256_hex(first)

        # A newer index version is published: the next refresh moves to it.
        step.release("1.1.0")
        _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
        second = build_channel_wheel(
            channel.work, channel.name, "1.1.0", tmp_path / "v2"
        )
        served.joinpath(second.name).write_bytes(second.read_bytes())
        moved = cache.refresh(accepted, [accepted])
    assert moved.index_commit == "sha256-" + _sha256_hex(second)
    assert moved.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}}


def _sha256_hex(path: Path) -> str:
    import hashlib

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_a_mirror_rule_is_tried_before_the_channel_index(
    tmp_path: Path, monkeypatch
) -> None:
    """A ``channel_mirrors:`` rewrite of the channel's location serves first."""
    from libgbtest.oci import FakeRegistry, serve

    from gbcommon.catalogue.distribution import (
        build_channel_oci_layout,
        push_oci,
    )
    from gbserver.catalogue.settings import override_catalogue_settings
    from gbserver.types.deployment import GBServerDeploymentSettings

    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    layout = build_channel_oci_layout(
        channel.work, channel.name, "1.0.0", tmp_path / "layout"
    )
    # Only the mirrored registry is served: a refresh succeeds only when
    # the mirror rule rewrites the accepted uri's base.
    internal = FakeRegistry(base="https://mirror.example")
    serve(monkeypatch, internal)
    push_oci(layout, "https://mirror.example", "acme/channel", "index")

    settings = GBServerDeploymentSettings(
        channel_mirrors=[
            {"from": "https://registry.example", "to": "https://mirror.example"}
        ]
    )
    accepted = parse_accepted_channels(
        [
            {
                "name": channel.name,
                "uri": "oci+https://registry.example/acme/channel",
                "keys": [channel.fingerprint],
                "gate": {"auto_admit": ">=1"},
            }
        ]
    )[0]
    with override_catalogue_settings(settings):
        cache = ChannelCache(tmp_path / "store")
        result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": ADMITTED}}
    assert internal.requests_to("https://mirror.example")


def test_refresh_refuses_a_channel_location_no_copy_serves(
    tmp_path: Path, monkeypatch
) -> None:
    from libgbtest.oci import FakeRegistry, serve

    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    cache = ChannelCache(tmp_path / "store")
    accepted = parse_accepted_channels(
        [
            {
                "name": channel.name,
                "uri": "oci+https://registry.example/acme/channel",
                "keys": [channel.fingerprint],
                "gate": {"auto_admit": ">=1"},
            }
        ]
    )[0]

    with pytest.raises(ChannelCacheError, match="cannot fetch"):
        cache.refresh(accepted, [accepted])
    assert cache.index_commit(channel.name) == ""


# ---------------------------------------------------------------------------
# A withdrawal the index lists for a version it no longer offers (T3)
# ---------------------------------------------------------------------------


def test_a_withdrawal_applies_to_a_version_the_index_no_longer_offers(
    tmp_path: Path,
) -> None:
    """A version moved from ``versions:`` to ``withdrawn:`` is withdrawn.

    The maintainer withdraws 1.1.0 by moving it out of the offered list: the
    withdrawal must reach the admission state even though the refresh's
    offered loop never sees the version, or a space that keeps the older
    index would keep resolving it.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name)[STEP]["1.1.0"] == ADMITTED

    _publish(channel, step, {"versions": ["1.0.0"], "withdrawn": ["1.1.0"]})
    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": WITHDRAWN}}


def test_a_withdrawal_applies_when_the_tags_cannot_be_listed(
    tmp_path: Path,
) -> None:
    """A ``range:`` entry's withdrawal applies even without a tag listing.

    The repository whose tags cannot be listed leaves the step out of the
    refresh's offered versions; the index entry's ``withdrawn`` list still
    reaches the admission state, so the version stops resolving even for a
    space that keeps the older index.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"range": ">=1"})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {
        STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}
    }

    _publish(channel, step, {"range": ">=1", "withdrawn": ["1.1.0"]})
    away = tmp_path / "away"
    shutil.move(step.work, away)
    result = cache.refresh(accepted, [accepted])
    shutil.move(away, step.work)

    # 1.0.0 stays admitted on its stored release (the repository was away);
    # 1.1.0 is withdrawn by the index although no tag listing offered it.
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": WITHDRAWN}}


# ---------------------------------------------------------------------------
# A repository or step the refreshed index no longer lists (T4)
# ---------------------------------------------------------------------------


def test_a_step_the_index_no_longer_lists_is_held(tmp_path: Path) -> None:
    """Removing a repository from the index holds its admitted versions.

    A version the channel stopped distributing must not keep resolving on
    the strength of the index that still listed it, and an approval is
    refused while the index does not list the step.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {
        STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}
    }

    # The channel drops the repository (and its key) from its index.
    channel.publish(channel.index([]), keys={})
    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": HELD, "1.1.0": HELD}}
    for reason in result.held[STEP].values():
        assert "no longer distributes" in reason
    # An approval is refused while the index does not list the step.
    with pytest.raises(ChannelCacheError, match="no longer distributes"):
        cache.approve(accepted, STEP, "1.0.0")
    assert cache.admission(channel.name)[STEP]["1.0.0"] == HELD


# ---------------------------------------------------------------------------
# A damaged state file stops the channel (T5)
# ---------------------------------------------------------------------------


def _json_state(data: object) -> bytes:
    """The bytes a refresh would have written for ``data``."""
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize(
    "filename",
    ["index.json", "admission.json", "sources.json", "held.json"],
)
def test_a_damaged_state_file_stops_the_refresh(tmp_path: Path, filename: str) -> None:
    """A state file that cannot be parsed is an error, never an empty state.

    Reading a damaged ``admission.json`` as empty would let the next
    refresh admit withdrawn versions again and lose approvals, so the
    refresh refuses, naming the file.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    commit = _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}

    path = cache._channel_dir(channel.name) / filename
    path.write_bytes(b"{ truncated json")
    with pytest.raises(ChannelCacheError, match=filename):
        cache.refresh(accepted, [accepted])
    # A file with the wrong shape is refused the same way.
    path.write_bytes(b"[]")
    with pytest.raises(ChannelCacheError, match=filename):
        cache.refresh(accepted, [accepted])
    # The damaged file was never rewritten by the refused refresh.
    assert path.read_bytes() == b"[]"


def test_a_damaged_offered_file_stops_the_refresh(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    commit = _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    # A re-refresh of the same commit reads the pinned offered list.
    path = cache._offered_path(channel.name, commit)
    path.write_bytes(b"{ truncated json")
    with pytest.raises(ChannelCacheError, match=path.name):
        cache.refresh(accepted, [accepted])


def test_a_damaged_state_file_stops_withdraw_approve_and_resolution(
    tmp_path: Path,
) -> None:
    """A damaged state file stops the channel's admin actions and lookups."""
    from gbserver.catalogue.channel_pool import ChannelPool

    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    cache.update_space("demo", channel.name)

    path = cache._channel_dir(channel.name) / "admission.json"
    path.write_bytes(b"{ truncated json")
    with pytest.raises(ChannelCacheError, match="admission.json"):
        cache.withdraw(channel.name, STEP, "1.0.0", "broken upstream")
    with pytest.raises(ChannelCacheError, match="admission.json"):
        cache.approve(accepted, STEP, "1.0.0")

    # The pool reports the same failure as a CatalogueError.
    pool = ChannelPool("demo", [SpaceChannel(name=channel.name)], cache)
    with pytest.raises(CatalogueError, match="admission.json"):
        pool.lookup(channel.name, STEP, 1)

    # A damaged reasons file stops a withdrawal the same way.
    path.write_bytes(_json_state({STEP: {"1.0.0": ADMITTED}}))
    (cache._channel_dir(channel.name) / "reasons.json").write_bytes(b"{")
    with pytest.raises(ChannelCacheError, match="reasons.json"):
        cache.withdraw(channel.name, STEP, "1.0.0", "broken upstream")


def test_a_missing_state_file_means_empty(tmp_path: Path) -> None:
    """A state file that does not exist is the empty state, not an error."""
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    # Nothing was refreshed: every reader is empty, none raises.
    assert cache.index_commit(channel.name) == ""
    assert cache.admission(channel.name) == {}
    assert cache.sources(channel.name) == {}
    assert cache.held_reasons(channel.name) == {}
    assert cache.reasons(channel.name) == {}
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}


# ---------------------------------------------------------------------------
# A signer or repository change keeps the states (T7)
# ---------------------------------------------------------------------------


def test_a_signer_change_keeps_approvals_and_held_states(tmp_path: Path) -> None:
    """A rotated signer keeps every state; only re-verification decides.

    An approval is not lost to a signer change: the admitted version is
    re-verified against the new signer and stays admitted when its record
    was re-signed.  A held version stays held, and comes back only through
    an approval.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0", "1.2.0"))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0", "1.2.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(
        channel, gate={"auto_admit": ">=1,<1.1", "manual_approval": True}
    )
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {
        STEP: {"1.0.0": ADMITTED, "1.1.0": PENDING, "1.2.0": PENDING}
    }
    # An admin approval of 1.2.0, then a broken record that holds it; the
    # pending 1.1.0 keeps waiting.
    cache.approve(accepted, STEP, "1.2.0")
    (step.work / STEP / "1.2.0.sig").write_text("not a signature", encoding="utf-8")
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "break the 1.2.0 record")
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {
        STEP: {"1.0.0": ADMITTED, "1.1.0": PENDING, "1.2.0": HELD}
    }

    # The channel rotates the repository's signer and re-signs the good
    # records with it; 1.2.0's record stays broken.
    signer_private, signer_public = new_keypair(tmp_path, "signer2")
    signer = public_key_fingerprint(signer_public.read_bytes())
    for version in ("1.0.0", "1.1.0"):
        record = (step.work / STEP / f"{version}.json").read_bytes()
        (step.work / STEP / f"{version}.sig").write_text(
            sign_blob(record, signer_private.read_bytes()), encoding="utf-8"
        )
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "re-sign under the new signer")
    entry = dict(
        step.repository_entry(steps={STEP: {"versions": ["1.0.0", "1.1.0", "1.2.0"]}})
    )
    entry["signer"] = signer
    channel.publish(channel.index([entry]), keys={signer: signer_public})

    result = cache.refresh(accepted, [accepted])

    # The admitted version was re-verified under the new signer and stayed
    # admitted, the pending version stayed pending, and the held version
    # stayed held instead of being silently re-admitted.
    assert result.versions == {
        STEP: {"1.0.0": ADMITTED, "1.1.0": PENDING, "1.2.0": HELD}
    }
    # The pending version is approved under the new signer, and the held
    # one comes back only through an approval.
    assert cache.approve(accepted, STEP, "1.1.0") == ADMITTED
    with pytest.raises(ChannelCacheError, match="does not verify"):
        cache.approve(accepted, STEP, "1.2.0")
    record = (step.work / STEP / "1.2.0.json").read_bytes()
    (step.work / STEP / "1.2.0.sig").write_text(
        sign_blob(record, signer_private.read_bytes()), encoding="utf-8"
    )
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "fix the 1.2.0 record")
    assert cache.approve(accepted, STEP, "1.2.0") == ADMITTED


def test_a_repository_move_holds_admitted_versions_for_an_approval(
    tmp_path: Path,
) -> None:
    """A step that moved repository is held even when it verifies there."""
    first = release_step(tmp_path, step=STEP, versions=("1.0.0",), key_stem="score-a")
    second = release_step(tmp_path, step=STEP, versions=("1.0.0",), key_stem="score-b")
    channel = release_channel(tmp_path)
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    _publish(channel, first, {"versions": ["1.0.0"]})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}

    # The channel moves the step to a second repository whose release
    # verifies: the admitted version is held for an approval anyway.
    _publish(channel, second, {"versions": ["1.0.0"]})
    result = cache.refresh(accepted, [accepted])
    assert result.versions == {STEP: {"1.0.0": HELD}}
    (reason,) = result.held[STEP].values()
    assert "moved to another repository" in reason
    # The approval re-verifies against the new repository and admits it.
    assert cache.approve(accepted, STEP, "1.0.0") == ADMITTED


# ---------------------------------------------------------------------------
# A slow refresh does not roll a newer index back (T8)
# ---------------------------------------------------------------------------


def test_a_refresh_starts_again_when_the_cached_index_changed(
    tmp_path: Path,
) -> None:
    """A refresh that fetched an older index restarts instead of rolling back.

    The cached commit is read before the fetch and compared under the lock:
    when another refresh landed a newer index meanwhile, this one starts
    again from the new cached commit.
    """
    from gbserver.catalogue.channel_fetch import FetchedIndex

    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    first = _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])

    step.release("1.1.0")
    second = _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})

    real_fetch = channel_cache.fetch_channel_index
    calls = []

    def slow_fetch(name, uri, index_dir, mirrors):
        calls.append(name)
        if len(calls) == 1:
            # A concurrent refresh lands the newer index while this one,
            # which fetched the older tip, is still working.
            channel_cache._atomic_write(
                cache._channel_dir(name) / "index.json",
                channel_cache._json_bytes({"index_commit": second}),
            )
            return FetchedIndex(
                tree=cache._index_tree(name, first),
                identity=first,
                location="git stale",
            )
        return real_fetch(name, uri, index_dir, mirrors)

    with patch.object(channel_cache, "fetch_channel_index", new=slow_fetch):
        result = cache.refresh(accepted, [accepted])

    # The refresh started again and recorded the newer index.
    assert len(calls) == 2
    assert result.index_commit == second
    assert cache.index_commit(channel.name) == second
    assert cache.admission(channel.name) == {
        STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}
    }


def test_a_refresh_that_keeps_losing_the_race_errors(tmp_path: Path) -> None:
    """A refresh that never sees a stable cached index errors after three runs."""
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])

    real_fetch = channel_cache.fetch_channel_index
    calls = []

    def racing_fetch(name, uri, index_dir, mirrors):
        calls.append(name)
        channel_cache._atomic_write(
            cache._channel_dir(name) / "index.json",
            channel_cache._json_bytes({"index_commit": f"race-{len(calls)}"}),
        )
        return real_fetch(name, uri, index_dir, mirrors)

    with patch.object(channel_cache, "fetch_channel_index", new=racing_fetch):
        with pytest.raises(ChannelCacheError, match="changed 3 times"):
            cache.refresh(accepted, [accepted])
    assert len(calls) == 3


# ---------------------------------------------------------------------------
# A changed gate judges pending and rejected versions again (T10)
# ---------------------------------------------------------------------------


def test_a_changed_gate_judges_rejected_versions_again(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
    cache = ChannelCache(tmp_path / "store")

    strict = _accepted(channel, gate={"auto_admit": "<1"})
    cache.refresh(strict, [strict])
    assert cache.admission(channel.name) == {
        STEP: {"1.0.0": REJECTED, "1.1.0": REJECTED}
    }

    # The administrator widens the range: the rejected versions are judged
    # again with the new gate, without an approval each.
    wide = _accepted(channel, gate={"auto_admit": ">=1"})
    result = cache.refresh(wide, [wide])
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}}


def test_a_changed_gate_admits_only_a_version_that_verifies(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    waiting = _accepted(channel, gate={"auto_admit": "<1", "manual_approval": True})
    cache.refresh(waiting, [waiting])

    signature = next(step.work.rglob("1.0.0.sig"))
    good = signature.read_text()
    signature.write_text("bm90IGEgc2lnbmF0dXJl")
    git(step.work, "commit", "-qam", "damage the signature")
    wide = _accepted(channel, gate={"auto_admit": ">=1"})
    assert cache.refresh(wide, [wide]).versions == {STEP: {"1.0.0": PENDING}}

    # Verified later: the new gate still has to judge it.
    signature.write_text(good)
    git(step.work, "commit", "-qam", "restore the signature")
    assert cache.refresh(wide, [wide]).versions == {STEP: {"1.0.0": ADMITTED}}


def test_an_approval_verifies_a_pending_version(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    waiting = _accepted(channel, gate={"auto_admit": "<1", "manual_approval": True})
    cache.refresh(waiting, [waiting])
    next(step.work.rglob("1.0.0.sig")).write_text("bm90IGEgc2lnbmF0dXJl")
    git(step.work, "commit", "-qam", "damage the signature")
    with pytest.raises(ChannelCacheError, match="pending and does not verify"):
        cache.approve(waiting, STEP, "1.0.0")
    assert cache.admission(channel.name) == {STEP: {"1.0.0": PENDING}}


def test_an_approved_version_stays_admitted_when_the_gate_changes(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
    cache = ChannelCache(tmp_path / "store")

    waiting = _accepted(channel, gate={"auto_admit": "<1", "manual_approval": True})
    cache.refresh(waiting, [waiting])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": PENDING, "1.1.0": PENDING}}
    cache.approve(waiting, STEP, "1.0.0")
    assert cache.admission(channel.name)[STEP]["1.0.0"] == ADMITTED

    # The gate turns to rejecting what it held back: the approved version
    # stays admitted, the pending one is judged again and rejected.
    strict = _accepted(channel, gate={"auto_admit": "<1"})
    result = cache.refresh(strict, [strict])
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": REJECTED}}


# ---------------------------------------------------------------------------
# A channel re-accepted at another uri (T12)
# ---------------------------------------------------------------------------


def test_a_channel_reaccepted_at_another_uri_is_judged_again(
    tmp_path: Path,
) -> None:
    """A channel replaced under the same name at another uri starts over.

    The cached state names the uri it was accepted at: when the settings
    name another uri for the same channel name, a refresh keeps the
    withdrawals and judges every other version again, as if the channel
    was never refreshed.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    first = release_channel(tmp_path, name="acme")
    _publish(first, step, {"versions": ["1.0.0", "1.1.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted_first = _accepted(first, gate={"auto_admit": ">=1"})
    cache.refresh(accepted_first, [accepted_first])
    cache.withdraw("acme", STEP, "1.0.0", "known bad in the first channel")
    assert cache.admission("acme") == {STEP: {"1.0.0": WITHDRAWN, "1.1.0": ADMITTED}}
    cache.update_space("demo", "acme")

    # Another channel under the same name, at another uri with other keys.
    second_root = tmp_path / "second"
    second_root.mkdir()
    second = release_channel(second_root, name="acme", key_stem="channel2")
    _publish(second, step, {"versions": ["1.0.0", "1.1.0"]})
    accepted_second = parse_accepted_channels(
        [
            {
                "name": "acme",
                "uri": second.uri,
                "keys": [second.fingerprint],
                "gate": {"auto_admit": ">=1,<1.1", "manual_approval": True},
            }
        ]
    )[0]

    # The refresh under the new uri keeps the withdrawal and judges 1.1.0
    # again with the new gate (it waits for an approval instead of staying
    # admitted).
    result = cache.refresh(accepted_second, [accepted_second])
    assert result.versions == {STEP: {"1.0.0": WITHDRAWN, "1.1.0": PENDING}}
    assert cache.index_uri("acme") == second.uri
    assert cache.reasons("acme") == {f"{STEP}/1.0.0": "known bad in the first channel"}

    # The version is admitted by an approval under the new gate.
    assert cache.approve(accepted_second, STEP, "1.1.0") == ADMITTED


# ---------------------------------------------------------------------------
# A problem that passes leaves nothing behind
# ---------------------------------------------------------------------------


def _admitted_channel(tmp_path: Path, spec):
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    _publish(channel, step, spec)
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    return step, channel, cache, accepted


def test_a_step_listed_again_is_admitted_again(tmp_path: Path) -> None:
    """The hold of an unlisted step ends when the index lists it again."""
    spec = {"versions": ["1.0.0", "1.1.0"]}
    step, channel, cache, accepted = _admitted_channel(tmp_path, spec)
    channel.publish(channel.index([]), keys={})
    cache.refresh(accepted, [accepted])
    cache.withdraw(channel.name, STEP, "1.1.0", "wrong result")

    _publish(channel, step, spec)
    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": WITHDRAWN}}
    assert not result.held


def test_a_step_listed_again_from_another_repository_stays_held(
    tmp_path: Path,
) -> None:
    spec = {"versions": ["1.0.0", "1.1.0"]}
    _step, channel, cache, accepted = _admitted_channel(tmp_path, spec)
    channel.publish(channel.index([]), keys={})
    cache.refresh(accepted, [accepted])

    (tmp_path / "other").mkdir()
    other = release_step(tmp_path / "other", step=STEP, versions=("1.0.0", "1.1.0"))
    _publish(channel, other, spec)
    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": HELD, "1.1.0": HELD}}
    assert "moved to another repository" in result.held[STEP]["1.0.0"]


def test_an_outage_with_lost_trees_holds_nothing(tmp_path: Path) -> None:
    """A build fetches a lost tree again, so the admission stands."""
    step, _channel, cache, accepted = _admitted_channel(
        tmp_path, {"versions": ["1.0.0", "1.1.0"]}
    )
    shutil.rmtree(tmp_path / "store" / "shared")
    step.work.rename(step.work.with_name("unreachable"))

    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}}


def test_an_unreachable_repository_keeps_the_versions_it_offered(
    tmp_path: Path,
) -> None:
    """A new index keeps the range's known versions until tags can be listed."""
    step, channel, cache, accepted = _admitted_channel(tmp_path, {"range": ">=1"})
    away = step.work.with_name("unreachable")
    step.work.rename(away)
    commit = _publish(channel, step, {"range": ">=1,<2"})

    result = cache.refresh(accepted, [accepted])

    assert result.index_commit == commit
    assert cache.pinned_offered(channel.name, commit) == {STEP: ["1.0.0", "1.1.0"]}
    assert "cannot be listed" in result.skipped[STEP]["(new versions)"]

    # The same index lists the tags again once the repository is back.
    away.rename(step.work)
    git(step.work, "tag", "-d", f"{STEP}/v1.1.0")
    result = cache.refresh(accepted, [accepted])
    assert cache.pinned_offered(channel.name, commit) == {STEP: ["1.0.0"]}
    assert not result.skipped


def test_a_version_without_a_release_is_reported(tmp_path: Path) -> None:
    """The refresh gives the reason, and an approval does not deny the version."""
    _step, channel, cache, accepted = _admitted_channel(
        tmp_path, {"versions": ["1.0.0", "1.5.0"]}
    )
    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": ADMITTED}}
    assert "does not verify" in result.skipped[STEP]["1.5.0"]
    with pytest.raises(ChannelCacheError, match="no refresh has read a release"):
        cache.approve(accepted, STEP, "1.5.0")


def test_a_second_withdrawal_keeps_the_first_reason(tmp_path: Path) -> None:
    _step, channel, cache, _accepted_channel = _admitted_channel(
        tmp_path, {"versions": ["1.0.0", "1.1.0"]}
    )
    cache.withdraw(channel.name, STEP, "1.0.0", "CVE report")
    with pytest.raises(ChannelCacheError, match="already withdrawn: CVE report"):
        cache.withdraw(channel.name, STEP, "1.0.0", "again")
    assert cache.reasons(channel.name) == {f"{STEP}/1.0.0": "CVE report"}
