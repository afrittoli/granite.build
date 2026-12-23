#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Render a catalogue implementation's ``step-template.yaml`` into a step.yaml.

A step authored in the repo's ``steps/`` framework keeps its implementation in
a ``step-template.yaml`` that ``make publish-step`` (steps/common.mk) renders
into a ``step.yaml`` via ``steps/scripts/render_step_template.py`` before it
is committed to the assets tree.  A catalogue built from that source tree has
no ``step.yaml`` for such a step, so the server renders the template itself
when it discovers and serves the implementation.

The render is the same two passes the make rule performs, with every input
passed in explicitly (never make, the environment or a shell):

1. Each ``{#- gb-include <path> -#}`` line is replaced by an
   ``{#- included from <file> -#}`` comment followed by the file's lines,
   indented like the marker.  ``<path>`` is relative to the template and must
   resolve, after symlinks, to a file under the given ``root`` (for a
   catalogue step, the catalogue tree).  Includes do not nest.
2. The literal ``${IMAGE_REF}`` is replaced by the image reference.

Everything else passes through verbatim — the runtime Jinja (``{{ ... }}``)
and the shell expansions (``${VAR}``, ``$(cmd)``) of the run/setup scripts —
exactly as the make render leaves them, because those belong to the step's
own runtime, not to the render.  A ``${NAME}`` token therefore cannot be told
apart from shell syntax in general: ``${IMAGE_REF}`` is the only render-time
placeholder, and a template that uses it without an image reference being
available is refused (naming the file) rather than served with an empty
``docker:`` reference.  A ``gb-include`` that cannot be resolved is refused
the same way.
"""

import re
from pathlib import Path
from typing import List, Optional, Sequence

import yaml

#: The authoring form of a step implementation (see steps/README.md).
STEP_TEMPLATE_FILE_NAME = "step-template.yaml"

#: The only render-time placeholder (common.mk's ``IMAGE_REF``).
IMAGE_REF_TOKEN = "${IMAGE_REF}"

_MARKER = re.compile(r"^(?P<indent> *)\{#- gb-include (?P<path>\S+) -#\}$")
_ATTEMPT = re.compile(r"\{#[-+]*\s*gb-include\b")


class StepTemplateError(ValueError):
    """A ``step-template.yaml`` that cannot be rendered."""


def image_ref_for(images: Sequence[str]) -> Optional[str]:
    """Return the image reference a step's declared images give its placeholder.

    A catalogue declares a step's images in its ``catalogue.yaml`` (and they
    travel, verified, in the release record).  Exactly one declared image
    fills ``${IMAGE_REF}``; none leaves it unset, which only matters to a
    template that uses the token (the render then fails, naming the file).
    Several are ambiguous: the caller passes no reference rather than pick
    one, so the render fails instead of silently baking the wrong image.

    Args:
        images: The image references declared for the step, by digest.

    Returns:
        The single declared reference, or ``None`` when there is not exactly
        one.
    """
    return images[0] if len(images) == 1 else None


def render_step_template_text(
    path: Path,
    image_ref: Optional[str] = None,
    root: Optional[Path] = None,
) -> str:
    """Render ``path`` into the text of its ``step.yaml``.

    Args:
        path: The ``step-template.yaml`` to render.
        image_ref: The image reference that replaces ``${IMAGE_REF}``, or
            ``None`` when none is available (a template that uses the token
            is then refused).
        root: The tree the template's ``gb-include`` paths must resolve into,
            after symlinks.  Defaults to the template's own directory, which
            admits no ``..`` in an include; a catalogue step passes the
            catalogue root, where the shared files its includes name live.

    Returns:
        The rendered ``step.yaml`` text: gb-include lines expanded and
        ``${IMAGE_REF}`` substituted, everything else verbatim.

    Raises:
        StepTemplateError: If an include line is malformed, names a file
            outside ``root`` or a missing file, an included file includes
            another, a file is not valid UTF-8, the template needs
            ``${IMAGE_REF}`` but no image reference was given, or the result
            is not valid YAML.  Every message names the offending file.
        OSError: If a file cannot be read.
    """
    text = _expand_includes(Path(path), Path(root) if root else Path(path).parent)
    if IMAGE_REF_TOKEN in text and not image_ref:
        raise StepTemplateError(
            f"{path}: uses {IMAGE_REF_TOKEN}, but no image reference was provided"
        )
    return text.replace(IMAGE_REF_TOKEN, image_ref or "")


def render_step_template(
    path: Path,
    image_ref: Optional[str] = None,
    root: Optional[Path] = None,
) -> dict:
    """Render ``path`` and return its ``step.yaml`` as a parsed mapping.

    The same render as :func:`render_step_template_text`, parsed as YAML, for
    callers (implementation discovery) that only read the result.

    Args:
        path: The ``step-template.yaml`` to render.
        image_ref: The image reference that replaces ``${IMAGE_REF}``, or
            ``None`` when none is available.
        root: The tree the template's ``gb-include`` paths must resolve into;
            defaults to the template's own directory.

    Returns:
        The parsed ``step.yaml`` mapping.

    Raises:
        StepTemplateError: As :func:`render_step_template_text`, and when the
            rendered text is not valid YAML or not a mapping.
        OSError: If a file cannot be read.
    """
    text = render_step_template_text(path, image_ref=image_ref, root=root)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise StepTemplateError(
            f"{path}: rendered step.yaml is not valid YAML: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise StepTemplateError(f"{path}: rendered step.yaml is not a mapping")
    return data


def included_files(path: Path, root: Optional[Path] = None) -> tuple[Path, ...]:
    """Return the files a ``step-template.yaml`` includes, resolved.

    The ``gb-include`` markers are parsed exactly as the render parses them,
    and each path is resolved against the template as the render resolves
    it.  The result is what a release must cover in its content: the files
    the template's ``step.yaml`` is built from.

    Args:
        path: The ``step-template.yaml`` to read.
        root: The tree the template's ``gb-include`` paths must resolve into,
            after symlinks.  Defaults to the template's own directory, as in
            :func:`render_step_template_text`.

    Returns:
        The resolved included files, in the order their markers appear.

    Raises:
        StepTemplateError: If an include line is malformed, names a file
            outside ``root`` or a missing file, or a file is not valid UTF-8.
            Every message names the offending file.
        OSError: If a file cannot be read.
    """
    template = Path(path)
    resolved_root = (
        Path(root).resolve() if root is not None else template.parent.resolve()
    )
    included: List[Path] = []
    for number, line in enumerate(_read(template).splitlines(keepends=True), start=1):
        if not _ATTEMPT.search(line):
            continue
        where = f"{template}:{number}"
        marker = _include_marker(line, where)
        included.append(_include_target(marker["path"], template, resolved_root, where))
    return tuple(included)


def _include_marker(line: str, where: str) -> "re.Match[str]":
    """Parse a ``gb-include`` line, refusing a malformed marker.

    Args:
        line: The source line that holds the marker.
        where: ``"<template>:<line>"``, for the error message.

    Returns:
        The marker match, whose ``indent`` and ``path`` groups describe it.

    Raises:
        StepTemplateError: If the line is not a well-formed include marker.
    """
    # Trailing whitespace and a CRLF ending are invisible; leading tabs
    # are not stripped, so they are still refused.
    marker = _MARKER.match(line.rstrip())
    if marker is None:
        raise StepTemplateError(
            f"{where}: malformed gb-include line "
            f"{line.rstrip(chr(13) + chr(10))!r}; write it as "
            "`{#- gb-include <path> -#}` on a line of its own, indented "
            "with spaces"
        )
    return marker


def _expand_includes(template: Path, root: Path) -> str:
    """Return ``template``'s text with its ``gb-include`` lines expanded.

    Args:
        template: The ``step-template.yaml`` to expand.
        root: The tree included files must resolve into, after symlinks.

    Returns:
        The expanded text.

    Raises:
        StepTemplateError: On a malformed marker, a path outside ``root``, a
            missing file, an included file with a ``gb-include`` line of its
            own, or a file that is not valid UTF-8.  The message names the
            template (and line) or the included file.
        OSError: If a file cannot be read.
    """
    root = root.resolve()
    out: List[str] = []
    for number, line in enumerate(_read(template).splitlines(keepends=True), start=1):
        if not _ATTEMPT.search(line):
            out.append(line)
            continue
        where = f"{template}:{number}"
        marker = _include_marker(line, where)
        target = _include_target(marker["path"], template, root, where)
        body = _read(target).splitlines()
        if any(_ATTEMPT.search(inner) for inner in body):
            raise StepTemplateError(
                f"{where}: {marker['path']} has a gb-include line; includes do not nest"
            )
        indent = marker["indent"]
        # Names the source in the rendered step.yaml, where an included
        # file's own comments would otherwise not say which file they belong
        # to.
        source = target.relative_to(root).as_posix()
        out.append(f"{indent}{{#- included from {source} -#}}\n")
        out.extend(f"{indent}{inner}\n" if inner else "\n" for inner in body)
    return "".join(out)


def _read(path: Path) -> str:
    """Return ``path``'s text, decoded as UTF-8.

    Raises:
        StepTemplateError: If the file is not valid UTF-8.
        OSError: If the file cannot be read.
    """
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise StepTemplateError(
            f"{path}: not valid UTF-8 ({exc.reason} at byte {exc.start})"
        ) from None


def _include_target(written: str, template: Path, root: Path, where: str) -> Path:
    """Resolve an include path against the template; it must stay in ``root``.

    Args:
        written: The path written in the marker.
        template: The file that holds the marker; ``written`` is relative to
            it.
        root: The tree the resolved file must be in.
        where: ``"<template>:<line>"``, for the error message.

    Returns:
        The resolved path, after symlinks.

    Raises:
        StepTemplateError: If the path resolves outside ``root`` or to no
            file.
    """
    target = (template.parent / written).resolve()
    if not target.is_relative_to(root):
        raise StepTemplateError(
            f"{where}: {written} resolves outside {root} ({target})"
        )
    if not target.is_file():
        raise StepTemplateError(f"{where}: {written}: no such file ({target})")
    return target
