# SPDX-License-Identifier: Apache-2.0

"""Per-build step overrides: ``gb build start --with-step <step>=<catalogue-uri>``.

An override replaces, for one build, the catalogue ``space://steps/<step>``
resolves from.  The CLI writes the overrides into the build archive as
:data:`STEP_OVERRIDES_FILE`; the archive is stored with the build, so a
restart of the build uses the same overrides.  Only a development server
accepts a build that carries the file.

A catalogue uri is a ``file:///abs/path`` working tree, or a ``git+...`` uri
that ends in ``@<branch>`` or ``@<40-hex commit>``.
"""

import re
from dataclasses import dataclass
from typing import Any, List, Sequence

import yaml

#: The file in the build archive that holds the build's step overrides.
STEP_OVERRIDES_FILE = "gb-step-overrides.yaml"

_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
# A conservative branch name: no leading "-" (never read as a git option),
# no "..", no whitespace or git ref metacharacters.
_BRANCH_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]*")
_GIT_SCHEMES = ("git+https://", "git+ssh://", "git+file://")


class StepOverrideError(ValueError):
    """A ``--with-step`` value or the overrides file is malformed."""


def is_valid_branch(branch: str) -> bool:
    """Whether ``branch`` is a branch name a pin may carry."""
    return (
        bool(_BRANCH_RE.fullmatch(branch))
        and ".." not in branch
        and not branch.endswith(("/", ".", ".lock"))
        and "//" not in branch
    )


@dataclass(frozen=True)
class StepOverride:
    """Where one step resolves from, for one build.

    Attributes:
        step: The step name, e.g. ``eval/toy-accuracy`` (no ``@<major>``).
        uri: The catalogue uri as given: ``file:///abs/path``, or
            ``git+...@<branch>`` / ``git+...@<commit>``.
    """

    step: str
    uri: str

    def __post_init__(self) -> None:
        """Validate the step name and the uri."""
        if not self.step or not all(
            _SEGMENT_RE.fullmatch(seg) for seg in self.step.split("/")
        ):
            raise StepOverrideError(
                f"invalid step name {self.step!r}: path-like segments of "
                "[a-z0-9][a-z0-9_-]*, without @<major>"
            )
        self.split()

    @property
    def is_file(self) -> bool:
        """Whether the override is a live ``file://`` working tree."""
        return self.uri.startswith("file:")

    def split(self) -> tuple[str, str, str]:
        """``(catalogue uri, branch, commit)``; branch and commit are "" for file://.

        Raises:
            StepOverrideError: If the uri is not a ``file:///abs/path`` or a
                ``git+...`` uri ending in ``@<branch>`` or ``@<commit>``.
        """
        if self.is_file:
            if not self.uri.startswith("file:///"):
                raise StepOverrideError(
                    f"{self.step}: a file catalogue uri must be file:///abs/path, "
                    f"got {self.uri!r}"
                )
            return self.uri, "", ""
        if not self.uri.startswith(_GIT_SCHEMES):
            raise StepOverrideError(
                f"{self.step}: the catalogue uri must be file:///abs/path or "
                f"git+https://, git+ssh:// or git+file://, got {self.uri!r}"
            )
        # The ref follows the last "@" of the path; an "@" in the netloc
        # (git+ssh://git@host/...) names a user, not a ref.
        scheme, _, rest = self.uri.partition("://")
        netloc, _, path = rest.partition("/")
        path_base, at, ref = path.rpartition("@")
        base = f"{scheme}://{netloc}/{path_base}"
        if not at or not path_base or not ref:
            raise StepOverrideError(
                f"{self.step}: a git catalogue uri must end in @<branch> or "
                f"@<40-hex commit>, got {self.uri!r}"
            )
        if _COMMIT_RE.fullmatch(ref):
            return base, "", ref
        if not is_valid_branch(ref):
            raise StepOverrideError(f"{self.step}: invalid branch name {ref!r}")
        return base, ref, ""


def parse_with_step(value: str) -> StepOverride:
    """Parse one ``--with-step <step>=<catalogue-uri>`` value.

    Raises:
        StepOverrideError: If it is malformed.
    """
    step, sep, uri = value.partition("=")
    if not sep or not step or not uri:
        raise StepOverrideError(
            f"--with-step must be <step-name>=<catalogue-uri>, got {value!r}"
        )
    return StepOverride(step.strip(), uri.strip())


def check_unique(overrides: Sequence[StepOverride]) -> None:
    """Refuse two overrides of the same step.

    Raises:
        StepOverrideError: If a step is overridden twice.
    """
    seen = set()
    for override in overrides:
        if override.step in seen:
            raise StepOverrideError(f"step {override.step} is overridden twice")
        seen.add(override.step)


def dump_step_overrides(overrides: Sequence[StepOverride]) -> str:
    """The text of :data:`STEP_OVERRIDES_FILE` for ``overrides``."""
    check_unique(overrides)
    return yaml.safe_dump(
        {"steps": {o.step: o.uri for o in overrides}}, sort_keys=False
    )


def load_step_overrides(text: str) -> List[StepOverride]:
    """Read :data:`STEP_OVERRIDES_FILE`.

    Raises:
        StepOverrideError: If the file is malformed.
    """
    try:
        data: Any = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        raise StepOverrideError(f"{STEP_OVERRIDES_FILE}: invalid YAML: {exc}") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict) or set(data) - {"steps"}:
        raise StepOverrideError(
            f"{STEP_OVERRIDES_FILE}: expected a mapping with only a 'steps' key"
        )
    steps = data.get("steps") or {}
    if not isinstance(steps, dict):
        raise StepOverrideError(
            f"{STEP_OVERRIDES_FILE}: 'steps' must map step names to catalogue uris"
        )
    overrides = []
    for step, uri in steps.items():
        if not isinstance(step, str) or not isinstance(uri, str):
            raise StepOverrideError(
                f"{STEP_OVERRIDES_FILE}: 'steps' must map step names to catalogue uris"
            )
        overrides.append(StepOverride(step, uri))
    return overrides
