#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for rendering step implementations written as step-template.yaml.

A step authored in the repo's ``steps/`` framework keeps its implementation
in a ``step-template.yaml`` (rendered to ``step.yaml`` by ``make publish-step``,
never committed beside the template).  A channel step served from a repo that
has no ``step.yaml`` is rendered the same way: at discovery (to read
``implements`` and the env gate) and when the step is served (the synced
copy — and every working copy made from it — gets a ``step.yaml``).  The
fixtures copy real templates from ``steps/``; only the channel-specific
``implements:`` line (a channel's step release carries it in its
definition) and, for the servable image-step fixture, ``type: custom``
(gbcommon has no ``EVAL`` step type) are added.
"""

import shutil
from pathlib import Path
from typing import Dict, Optional

import pytest
import yaml

from gbcommon.catalogue.steptemplate import (
    StepTemplateError,
    image_ref_for,
    included_files,
    render_step_template,
    render_step_template_text,
)

_STEPS = Path(__file__).resolve().parents[3] / "steps"
_BFCL_TEMPLATE = _STEPS / "eval" / "bfcl" / "skypilot" / "step-template.yaml"
_EVAL_EXAMPLE_TEMPLATE = (
    _STEPS / "eval" / "eval-example" / "skypilot" / "step-template.yaml"
)
_SHARED_OUTPUT_DIR = _STEPS / "eval" / "shared" / "output_dir.j2"

_IMAGE_REF = "quay.io/acme/eval-example@sha256:" + "a" * 64


def _catalogue(root: Path, images: Optional[Dict[str, list]] = None) -> Path:
    """Write a step-tree root with an optional images manifest."""
    root.mkdir(parents=True)
    manifest = {"name": root.name, "version": "1.0.0"}
    if images is not None:
        manifest["images"] = images
    (root / "catalogue.yaml").write_text(yaml.safe_dump(manifest))
    return root


def _bfcl_catalogue(tmp_path: Path) -> Path:
    """A step tree whose eval/bfcl implementation is bfcl's own template.

    The layout mirrors ``steps/`` so the template's
    ``{#- gb-include ../../shared/output_dir.j2 -#}` resolves inside the
    tree root, exactly as it does in the source tree.
    """
    root = _catalogue(tmp_path / "acme")
    (root / "eval" / "bfcl").mkdir(parents=True)
    (root / "eval" / "bfcl" / "definition.yaml").write_text(_definition("eval/bfcl"))
    shared = root / "eval" / "shared"
    shared.mkdir(parents=True)
    shutil.copy(_SHARED_OUTPUT_DIR, shared / "output_dir.j2")
    impl = root / "eval" / "bfcl" / "skypilot"
    impl.mkdir(parents=True)
    _copy_template(_BFCL_TEMPLATE, impl / "step-template.yaml", "eval/bfcl@1")
    return root


def _eval_example_catalogue(
    tmp_path: Path, images: Optional[Dict[str, list]] = None
) -> Path:
    """A step tree whose implementation is eval-example's custom-image template."""
    root = _catalogue(tmp_path / "acme", images)
    (root / "eval" / "eval-example").mkdir(parents=True)
    (root / "eval" / "eval-example" / "definition.yaml").write_text(
        _definition("eval/eval-example")
    )
    impl = root / "eval" / "eval-example" / "skypilot"
    impl.mkdir(parents=True)
    # gbcommon's StepType has no EVAL member (bfcl's template says so), so the
    # servable fixture carries the step type the published step would use.
    text = _EVAL_EXAMPLE_TEMPLATE.read_text().replace("type: EVAL", "type: custom")
    (impl / "step-template.yaml").write_text(text + "implements: eval/eval-example@1\n")
    return root


def _definition(step: str, major: int = 1) -> str:
    return yaml.safe_dump(
        {
            "name": step,
            "major": major,
            "description": "A test step.",
            "config": {"type": "object"},
            "inputs": {},
            "outputs": {},
        }
    )


def _copy_template(source: Path, target: Path, implements: str) -> None:
    """Copy a real step template, adding the step's ``implements`` line."""
    target.write_text(source.read_text() + f"implements: {implements}\n")


# ---- The render itself ------------------------------------------------------


def test_render_expands_gb_includes(tmp_path):
    root = _bfcl_catalogue(tmp_path)
    template = root / "eval" / "bfcl" / "skypilot" / "step-template.yaml"
    text = render_step_template_text(template, root=root)
    assert "gb-include" not in text
    # the marker is replaced by a comment naming the included file, then its
    # lines, indented like the marker was
    assert "included from" in text and "output_dir.j2" in text
    assert "granite_output_dir(config)" in text
    data = render_step_template(template, root=root)
    assert data["name"] == "bfcl"
    assert data["implements"] == "eval/bfcl@1"
    # runtime Jinja and shell expansions pass through untouched
    assert "{{ config.benchmark }}" in text
    assert "${RESULT_FILE}" in text or "GB_ARTIFACT_PATH" in text


def test_render_substitutes_the_image_reference(tmp_path):
    root = _eval_example_catalogue(tmp_path)
    template = root / "eval" / "eval-example" / "skypilot" / "step-template.yaml"
    data = render_step_template(template, image_ref=_IMAGE_REF, root=root)
    launcher = data["environment_configs"]["Skypilot"]["launchers"]["eval"]
    assert launcher["config"]["image_id"] == f"docker:{_IMAGE_REF}"
    assert "${IMAGE_REF}" not in render_step_template_text(
        template, image_ref=_IMAGE_REF, root=root
    )


def test_image_ref_for_requires_exactly_one_image():
    assert image_ref_for([]) is None
    assert image_ref_for(("one",)) == "one"
    assert image_ref_for(("one", "two")) is None


def test_included_files_returns_the_resolved_targets(tmp_path):
    root = _bfcl_catalogue(tmp_path)
    template = root / "eval" / "bfcl" / "skypilot" / "step-template.yaml"
    assert included_files(template, root=root) == (
        (root / "eval" / "shared" / "output_dir.j2").resolve(),
    )


def test_unresolvable_include_fails_naming_the_template(tmp_path):
    root = _bfcl_catalogue(tmp_path)
    # the shared file the template's gb-include names is not there
    (root / "eval" / "shared" / "output_dir.j2").unlink()
    template = root / "eval" / "bfcl" / "skypilot" / "step-template.yaml"
    with pytest.raises(StepTemplateError, match=str(template)) as err:
        render_step_template(template, root=root)
    assert "output_dir.j2" in str(err.value)


def test_include_outside_the_root_fails_naming_the_template(tmp_path):
    root = _bfcl_catalogue(tmp_path)
    template = root / "eval" / "bfcl" / "skypilot" / "step-template.yaml"
    # the default root is the template's own directory: ../../shared escapes it
    with pytest.raises(StepTemplateError, match=str(template)) as err:
        render_step_template(template)
    assert "outside" in str(err.value)


def test_placeholder_without_an_image_reference_fails_naming_the_template(tmp_path):
    root = _eval_example_catalogue(tmp_path)
    template = root / "eval" / "eval-example" / "skypilot" / "step-template.yaml"
    with pytest.raises(StepTemplateError, match=str(template)) as err:
        render_step_template(template, root=root)
    assert "${IMAGE_REF}" in str(err.value)
    assert "image reference" in str(err.value)


def test_every_framework_template_renders_like_the_make_render(tmp_path):
    """The server's render matches steps/scripts/render_step_template.py."""
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[3]
    templates = sorted((repo / "steps").glob("**/step-template.yaml"))
    assert templates
    for template in templates:
        out = tmp_path / "step.yaml"
        subprocess.run(
            [
                sys.executable,
                str(repo / "steps" / "scripts" / "render_step_template.py"),
                str(template),
                str(out),
                "--image-ref=img@sha256:abc",
            ],
            check=True,
        )
        assert out.read_text() == render_step_template_text(
            template, image_ref="img@sha256:abc", root=repo
        ), template
