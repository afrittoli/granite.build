#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for serving catalogue implementations written as step-template.yaml.

A step authored in the repo's ``steps/`` framework keeps its implementation in
a ``step-template.yaml`` (rendered to ``step.yaml`` by ``make publish-step``,
never committed beside the template).  A catalogue built from that source has
no ``step.yaml``, so the server renders the template itself: at discovery
(to read ``implements`` and the env gate) and when the step is served (the
synced copy — and every working copy made from it — gets a ``step.yaml``).
The fixtures copy real templates from ``steps/``; only the catalogue-specific
``implements:`` line (a catalogue builder injects it at build time) and, for
the servable image-step fixture, ``type: custom`` (gbcommon has no ``EVAL``
step type) are added.
"""

import shutil
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import urlparse

import pytest
import yaml

from gbcommon.catalogue.steptemplate import (
    StepTemplateError,
    image_ref_for,
    render_step_template,
    render_step_template_text,
)
from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.build.step import Step
from gbserver.catalogue import (
    CataloguePool,
    CatalogueResolver,
    parse_catalogue_entries,
)
from gbserver.types.deployment import GBServerDeploymentSettings

_STEPS = Path(__file__).resolve().parents[3] / "steps"
_BFCL_TEMPLATE = _STEPS / "eval" / "bfcl" / "skypilot" / "step-template.yaml"
_EVAL_EXAMPLE_TEMPLATE = (
    _STEPS / "eval" / "eval-example" / "skypilot" / "step-template.yaml"
)
_SHARED_OUTPUT_DIR = _STEPS / "eval" / "shared" / "output_dir.j2"

_IMAGE_REF = "quay.io/acme/eval-example@sha256:" + "a" * 64


def _catalogue(root: Path, images: Optional[Dict[str, list]] = None) -> Path:
    """Write a catalogue root with an optional images manifest."""
    root.mkdir(parents=True)
    manifest = {"name": root.name, "version": "1.0.0"}
    if images is not None:
        manifest["images"] = images
    (root / "catalogue.yaml").write_text(yaml.safe_dump(manifest))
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


def _bfcl_catalogue(tmp_path: Path) -> Path:
    """A catalogue whose eval/bfcl implementation is bfcl's own template.

    The layout mirrors ``steps/`` so the template's
    ``{#- gb-include ../../shared/output_dir.j2 -#}`` resolves inside the
    catalogue root, exactly as it does in the source tree.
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
    """A catalogue whose implementation is eval-example's custom-image template."""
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


def _copy_template(source: Path, target: Path, implements: str) -> None:
    """Copy a real step template, adding the catalogue's ``implements`` line."""
    target.write_text(source.read_text() + f"implements: {implements}\n")


def _pool(tmp_path: Path, *roots: Path) -> CataloguePool:
    entries = parse_catalogue_entries(
        [{"name": r.name, "uri": f"file://{r}"} for r in roots]
    )
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )
    return CataloguePool(entries, CatalogueResolver(settings))


def _base(tmp_path: Path) -> Path:
    base = tmp_path / "base"
    base.mkdir()
    return base


def _use(base: Path, pool: CataloguePool) -> None:
    SpaceURI.set_baseuris([f"file://{base}"], {})
    SpaceURI.set_catalogues(pool)


def _resolve(uri: str, env: str = "Skypilot") -> Path:
    with SpaceURI.with_current_env_class_name(env):
        resolved = URI.get_uri(uri)
    return Path(urlparse(resolved.uri.geturl()).path)


@pytest.fixture(autouse=True)
def _reset_space_uri():
    yield
    SpaceURI.set_baseuris(["file:"], {})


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


# ---- Discovery through SpaceURI ---------------------------------------------


def test_template_only_implementation_resolves(tmp_path):
    cat = _bfcl_catalogue(tmp_path)
    _use(_base(tmp_path), _pool(tmp_path, cat))
    path = _resolve("space://steps/acme:eval/bfcl")
    assert path == cat / "eval" / "bfcl" / "skypilot"
    assert (path / "step-template.yaml").is_file()
    # the catalogue tree is never written to
    assert not (path / "step.yaml").exists()


def test_step_yaml_wins_over_step_template(tmp_path):
    cat = _bfcl_catalogue(tmp_path)
    impl = cat / "eval" / "bfcl" / "skypilot"
    # a rendered (published) step.yaml beside the template, declaring Bash
    (impl / "step.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "bfcl",
                "version": "v1",
                "type": "custom",
                "implements": "eval/bfcl@1",
                "environment_configs": {"Bash": {}},
            }
        )
    )
    (impl / "marker.txt").write_text("from-step-yaml")
    _use(_base(tmp_path), _pool(tmp_path, cat))
    # the step.yaml's declaration is the only one read: it serves Bash...
    assert (_resolve("space://steps/acme:eval/bfcl", "Bash") / "marker.txt").read_text() == (
        "from-step-yaml"
    )
    # ...and the template's Skypilot declaration no longer counts
    with pytest.raises(ValueError, match="no implementation for environment Skypilot"):
        _resolve("space://steps/acme:eval/bfcl", "Skypilot")


def test_template_needing_an_image_without_one_fails(tmp_path):
    # the template uses ${IMAGE_REF} but the catalogue declares no image
    cat = _eval_example_catalogue(tmp_path)
    _use(_base(tmp_path), _pool(tmp_path, cat))
    with pytest.raises(ValueError, match=str(cat / "eval" / "eval-example")) as err:
        _resolve("space://steps/acme:eval/eval-example")
    assert "${IMAGE_REF}" in str(err.value)


# ---- Serving: the synced copy gets a step.yaml -------------------------------


def test_serving_renders_a_step_yaml(tmp_path):
    cat = _bfcl_catalogue(tmp_path)
    _use(_base(tmp_path), _pool(tmp_path, cat))
    with SpaceURI.with_current_env_class_name("Skypilot"):
        step = Step("space://steps/acme:eval/bfcl")
    served = Path(step.step_yaml_path)
    assert served.name == "step.yaml" and served.is_file()
    text = served.read_text()
    assert "gb-include" not in text
    assert "granite_output_dir(config)" in text  # the include was expanded
    assert yaml.safe_load(text)["implements"] == "eval/bfcl@1"
    # rendered from the catalogue tree, never written into it
    assert not (cat / "eval" / "bfcl" / "skypilot" / "step.yaml").exists()
    assert not step.step_fallback_used


def test_serving_substitutes_the_declared_image(tmp_path):
    # the catalogue's images manifest fills ${IMAGE_REF} when the step is served
    cat = _eval_example_catalogue(tmp_path, images={"eval/eval-example": [_IMAGE_REF]})
    _use(_base(tmp_path), _pool(tmp_path, cat))
    with SpaceURI.with_current_env_class_name("Skypilot"):
        step = Step("space://steps/acme:eval/eval-example")
    data = yaml.safe_load(Path(step.step_yaml_path).read_text())
    launcher = data["environment_configs"]["Skypilot"]["launchers"]["eval"]
    assert launcher["config"]["image_id"] == f"docker:{_IMAGE_REF}"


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


# ---- Review findings ---------------------------------------------------------


def test_a_broken_template_does_not_hide_a_working_implementation(tmp_path):
    cat = _bfcl_catalogue(tmp_path)
    step_dir = cat / "eval" / "bfcl"
    # a second implementation whose template names a missing include
    (step_dir / "broken").mkdir()
    (step_dir / "broken" / "step-template.yaml").write_text(
        "name: bfcl\n{#- gb-include missing.j2 -#}\nimplements: eval/bfcl@1\n"
    )
    _use(_base(tmp_path), _pool(tmp_path, cat))
    assert _resolve("space://steps/acme:eval/bfcl") == step_dir / "skypilot"


def test_the_broken_template_is_reported_when_nothing_else_fits(tmp_path):
    cat = _bfcl_catalogue(tmp_path)
    (cat / "eval" / "bfcl" / "skypilot" / "step-template.yaml").write_text(
        "name: bfcl\n{#- gb-include missing.j2 -#}\nimplements: eval/bfcl@1\n"
    )
    _use(_base(tmp_path), _pool(tmp_path, cat))
    with pytest.raises(ValueError, match="could not be rendered.*missing.j2"):
        _resolve("space://steps/acme:eval/bfcl")


def test_serving_renders_again_when_the_template_changes(tmp_path):
    # The step cache is keyed by the step URI, which a new release keeps.
    cat = _bfcl_catalogue(tmp_path)
    template = cat / "eval" / "bfcl" / "skypilot" / "step-template.yaml"
    base = _base(tmp_path)
    _use(base, _pool(tmp_path, cat))
    with SpaceURI.with_current_env_class_name("Skypilot"):
        first = Path(Step("space://steps/acme:eval/bfcl").step_yaml_path).read_text()
    template.write_text(template.read_text() + "# second release\n")
    _use(base, _pool(tmp_path, cat))
    with SpaceURI.with_current_env_class_name("Skypilot"):
        second = Path(Step("space://steps/acme:eval/bfcl").step_yaml_path).read_text()
    assert "# second release" not in first
    assert "# second release" in second


def test_a_template_only_step_outside_a_catalogue_is_refused(tmp_path):
    impl = tmp_path / "loose" / "bfcl"
    impl.mkdir(parents=True)
    (impl / "step-template.yaml").write_text("name: bfcl\n")
    with pytest.raises(ValueError, match="did not resolve from a catalogue"):
        Step(f"file://{impl}")
