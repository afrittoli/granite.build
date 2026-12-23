#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""
The step.
"""

import glob
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Optional, Self, Union

from gbcommon.catalogue.steptemplate import (
    STEP_TEMPLATE_FILE_NAME,
    StepTemplateError,
    render_step_template_text,
)
from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.asset.asset import Asset
from gbserver.build.entity import Entity
from gbserver.types.constants import (
    CODE_GBSERVER_BUILTINS_STEPS_GBSTEP_DIR,
    is_debug_mode,
)
from gbserver.types.stepconfig import StepConfig
from gbserver.utils.filesystem import find_files_shallowest_first
from gbserver.utils.logger import get_logger

STEP_FILE_NAME = "step.yaml"
STEP_DEFAULT_FILE_NAME = "step_default.yaml"

logger = get_logger(__name__)


class Step(Entity):
    """A single step in a target of a build."""

    _thread_local = threading.local()

    def __init__(
        self: Self,
        stepuri: Union[URI, str],
        context: Optional[str] = None,
        force_fetch: bool = False,
        **kwargs: dict,
    ):
        self.stepasset = Asset(stepuri, context=context)

        if not hasattr(self._thread_local, "stepcache_dir"):
            self._thread_local.stepcache_dir = Path(tempfile.mkdtemp())

        # We make 2 calls to the Step() in the targetstep, we want to
        # persist the information of whether step fallback to basestep was
        # used or not across these 2 calls.

        # Default is false because we dont use fallback if there is a step.yaml
        # in a non-empty step uri
        if not hasattr(self._thread_local, "step_fallback_used"):
            self._thread_local.step_fallback_used = False

        self.step_fallback_used = self._thread_local.step_fallback_used

        th_stepcache_dir = self._thread_local.stepcache_dir
        assert isinstance(th_stepcache_dir, Path)
        stepasset_dir = th_stepcache_dir / self.urihash()
        self.stepasset.sync(dest=stepasset_dir, force=force_fetch)
        files = find_files_shallowest_first(stepasset_dir, STEP_FILE_NAME)
        # A catalogue implementation may hold only a step-template.yaml; its
        # step.yaml is rendered into the synced copy (never into the catalogue
        # tree, whose content hash is what a release verifies). It is rendered
        # on every sync: the cache dir is keyed by the step URI, which stays
        # the same when the space moves to another release.
        if SpaceURI.catalogue_step_template(URI.get_uristr(stepuri)) is not None:
            rendered = self._render_step_template(stepasset_dir, stepuri)
            if rendered is not None:
                files = [str(rendered)]
        elif not files and find_files_shallowest_first(
            stepasset_dir, STEP_TEMPLATE_FILE_NAME
        ):
            raise ValueError(
                f"{URI.get_uristr(stepuri)}: the step holds a "
                f"{STEP_TEMPLATE_FILE_NAME} and no {STEP_FILE_NAME}, and it did "
                "not resolve from a catalogue that could render it"
            )

        # Scenario 1: if step uri is empty, it wont have step.yaml -> thus get
        # base step_default.yaml and
        # rename it to step.yaml so that it works seamlessly
        #  with the existing flow.
        if len(files) == 0:
            default_files = find_files_shallowest_first(
                stepasset_dir, STEP_DEFAULT_FILE_NAME
            )

            # found step_default.yaml from the base step
            if len(default_files) > 0:
                self._thread_local.step_fallback_used = True
                self.step_fallback_used = True
                logger.warning(
                    "=== Handling case: step uri is empty, using step_default.yaml from base step ==="
                )
                actual_default = Path(default_files[0])

                target_dir = stepasset_dir / "gbstep"
                target_dir.mkdir(parents=True, exist_ok=True)

                # name to rename into
                dest = target_dir / STEP_FILE_NAME

                # renaming step_default.yaml to step.yaml
                actual_default.replace(dest)

                # Use the newly created path as the step file path
                files = [str(dest)]

        # Scenario 2: step_uri is non-empty (which means by default it is not the builtin base
        # step) but NO step.yaml in it
        # We copy the step_default.yaml from default step in base
        if not files:
            # we are here means we did not get default step from the step uri meaning that the step uri was not empty
            logger.warning(
                f"=== Handling case: NO step.yaml present in the step uri {stepuri}..using step_default.yaml from base step ==="
            )
            self._thread_local.step_fallback_used = True
            self.step_fallback_used = True
            default_path = CODE_GBSERVER_BUILTINS_STEPS_GBSTEP_DIR

            builtin_default = default_path / STEP_DEFAULT_FILE_NAME
            assert (
                builtin_default.exists()
            ), f"Builtin default step not found at {builtin_default}"

            for p in stepasset_dir.iterdir():
                if p.is_dir() and p.name != "gbstep":
                    target_step_dir = p
                    break
            else:
                raise ValueError(
                    f"no step found at {URI.get_uristr(stepuri)}; a build is sent "
                    "to the server without the folders beside its build.yaml, so "
                    "a file: step needs a path that exists on the server"
                )

            target_dir = target_step_dir  # step dir NOT containing the step.yaml
            dest = target_dir / STEP_FILE_NAME

            shutil.copy(builtin_default, dest)

            files = [str(dest)]

        # if both step.yaml and step_default.yaml not found -> raise Assertion Error
        assert len(files) > 0, (
            f"failed to find a {STEP_FILE_NAME} or {STEP_DEFAULT_FILE_NAME} "
            f"for uri {URI.get_uristr(stepuri)} in {stepasset_dir}"
        )

        step_yaml_path = Path(files[0])
        assert step_yaml_path.is_file(), f"expected {step_yaml_path} to be a file"
        self.step_yaml_path = step_yaml_path
        try:
            config = StepConfig.from_yaml(step_yaml_path, context=context)
            super().__init__(
                type="step",
                config=config,
                dir=stepasset_dir,
                force_fetch=force_fetch,
                **kwargs,  # type: ignore[arg-type]
            )
        except Exception as e:
            raise ValueError(f"file {step_yaml_path} is invalid") from e

        if not is_debug_mode():
            # TODO: The step may be coming from a space repo, which might have a large experiments directory.
            # TODO: for now only remove the experiments directory to be safe, but longterm we should be removing the whole stepasset_dir
            exp_dirs = glob.glob(
                str(stepasset_dir / "**" / "experiments"), recursive=True
            )
            for dir in exp_dirs:
                if not "step" in str(
                    dir
                ):  # Make sure not to remove anything step-related though
                    shutil.rmtree(dir)

    def urihash(self: Self) -> str:
        return self.stepasset.urihash()

    def _render_step_template(
        self: Self, stepasset_dir: Path, stepuri: Union[URI, str]
    ) -> Optional[Path]:
        """Render a catalogue step's ``step-template.yaml`` into the synced copy.

        The resolver recorded, for a URI that resolved to a template-only
        catalogue implementation, where the template and the tree its
        ``gb-include`` paths resolve in live, and which image reference fills
        ``${IMAGE_REF}`` (``SpaceURI.catalogue_step_template``).  The
        ``step.yaml`` is rendered from the catalogue tree — the template's
        includes are relative to it, not to this synced copy — and written
        beside the synced ``step-template.yaml``, so this cache and every
        working copy made from it hold a ``step.yaml`` like any other step.

        Args:
            stepasset_dir: The directory the step asset was synced to.
            stepuri: The step URI as given (the key of the resolver's
                record).

        Returns:
            The rendered ``step.yaml``'s path, or ``None`` when the URI did
            not resolve from a template-only catalogue implementation or the
            synced copy holds no template (the caller then falls back to the
            base step's ``step_default.yaml``).

        Raises:
            ValueError: If the template cannot be rendered; the message
                names the template file.
        """
        record = SpaceURI.catalogue_step_template(URI.get_uristr(stepuri))
        if record is None:
            return None
        templates = find_files_shallowest_first(stepasset_dir, STEP_TEMPLATE_FILE_NAME)
        if not templates:
            return None
        target = Path(templates[0]).parent / STEP_FILE_NAME
        try:
            text = render_step_template_text(
                Path(record["template"]),
                image_ref=record.get("image_ref") or None,
                root=Path(record["root"]),
            )
        except (StepTemplateError, OSError) as exc:
            raise ValueError(
                f"cannot render the step of {URI.get_uristr(stepuri)}: {exc}"
            ) from None
        target.write_text(text, encoding="utf-8")
        return target

    def assimilate(self: Self) -> None:
        pass
