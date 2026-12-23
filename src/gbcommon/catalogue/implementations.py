#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Find the implementations of a step in its step directory.

An implementation of a step is a directory directly under the step
directory that holds a ``step.yaml``, or, when it holds no
``step.yaml``, a ``step-template.yaml`` (the authoring form the repo's
``steps/`` framework renders before publishing).  A template is rendered, against
the tree its ``gb-include`` paths resolve into and with the step's single
declared image filling ``${IMAGE_REF}``, to read the same
``implements`` every implementation carries.  A directory whose
``implements`` names another step, or another major of this step, is not
an implementation of this step.

Both step resolution (:class:`gbcommon.uri.space.SpaceURI`) and the step
release record build (:mod:`gbcommon.catalogue.steprelease`) find a
step's implementations through :func:`find_implementations`, so the two
agree on what an implementation is.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import yaml

from gbcommon.catalogue.steptemplate import (
    STEP_TEMPLATE_FILE_NAME,
    StepTemplateError,
    image_ref_for,
    render_step_template,
)

#: The served form of a step implementation (see steps/README.md).
STEP_FILE_NAME = "step.yaml"


@dataclass(frozen=True)
class Implementation:
    """One implementation of a step, read from its step directory.

    Attributes:
        dir: The implementation directory, directly under the step
            directory.
        data: The parsed ``step.yaml``, rendered first for a
            template-only implementation.
        template: The ``step-template.yaml`` the implementation was read
            from, or None when it was read from its ``step.yaml``.
    """

    dir: Path
    data: dict[str, Any]
    template: Optional[Path]


def load_step_yaml(step_yaml: Path) -> Optional[dict[str, Any]]:
    """Read and parse a ``step.yaml``, or ``None`` if it can't be used.

    Args:
        step_yaml: Path to the candidate ``step.yaml``.

    Returns:
        The parsed mapping, or ``None`` when the file is absent, unreadable,
        not valid UTF-8, not valid YAML, or not a mapping.
    """
    try:
        with open(step_yaml, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return data if isinstance(data, dict) else None


def find_implementations(
    step_dir: Path,
    implements: Optional[str],
    root: Optional[Path] = None,
    images: Sequence[str] = (),
    on_broken_template: Optional[Callable[[str], None]] = None,
    on_unreadable: Optional[Callable[[str], None]] = None,
) -> list[Implementation]:
    """Return the implementations of ``implements`` under ``step_dir``.

    A candidate is every ``*/step.yaml`` directly under ``step_dir``, plus
    every ``*/step-template.yaml`` whose directory holds no ``step.yaml``
    (a directory holding both is read from its ``step.yaml``; the template
    is ignored).  A candidate is kept when its ``implements`` equals
    ``implements``; with ``implements`` None every candidate is kept.  The
    result is sorted by implementation directory.

    Args:
        step_dir: The step directory.
        implements: The step reference the implementations must name,
            ``<name>@<major>``, or None to return every candidate.
        root: The tree a template's ``gb-include`` paths must resolve
            into; defaults to the template's own directory.
        images: The image references declared for the step; exactly one
            fills a template's ``${IMAGE_REF}`` placeholder.
        on_broken_template: Called with the error message of a template
            that cannot be rendered, which is then skipped.  Without a
            callback the template is skipped silently.
        on_unreadable: Called with a message naming a ``step.yaml`` that
            cannot be used (unreadable, not valid UTF-8, not valid YAML or
            not a mapping), which is then skipped.  It is not called for a
            valid file that names another step.  Without a callback the file
            is skipped silently.

    Returns:
        The implementations, sorted by directory.
    """
    image_ref = image_ref_for(images)
    # (impl dir, its step-template.yaml when it has no step.yaml)
    candidates: list[tuple[Path, Optional[Path]]] = [
        (step_yaml.parent, None)
        for step_yaml in sorted(Path(step_dir).glob(f"*/{STEP_FILE_NAME}"))
    ]
    candidates += [
        (template.parent, template)
        for template in sorted(Path(step_dir).glob(f"*/{STEP_TEMPLATE_FILE_NAME}"))
        if not (template.parent / STEP_FILE_NAME).is_file()
    ]
    found: list[Implementation] = []
    for impl_dir, template in sorted(candidates, key=lambda candidate: candidate[0]):
        if template is None:
            step_yaml = impl_dir / STEP_FILE_NAME
            data = load_step_yaml(step_yaml)
            if data is None and on_unreadable is not None:
                on_unreadable(
                    f"{step_yaml}: cannot be used as a step.yaml (unreadable, "
                    "not valid UTF-8, not valid YAML or not a mapping)"
                )
        else:
            try:
                data = render_step_template(template, image_ref=image_ref, root=root)
            except (StepTemplateError, OSError) as exc:
                if on_broken_template is not None:
                    on_broken_template(str(exc))
                continue
        if data is None:
            continue
        if implements is not None and data.get("implements") != implements:
            continue
        found.append(Implementation(dir=impl_dir, data=data, template=template))
    return found
