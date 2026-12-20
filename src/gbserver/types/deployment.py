#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Deployment settings: what one gbserver installation is configured with.

Resolved, lowest to highest precedence, from:

1. built-in standalone-safe defaults (``GBServerDeploymentSettings`` field defaults);
2. a YAML file named by ``GBSERVER_DEPLOYMENT_CONFIG`` (keys are field names);
3. ``GBSERVER_DEPLOYMENT_CONFIG_JSON``: settings forwarded to build runner pods;
4. the ``GBSERVER_*`` env vars in ``ENV_VARS``.

The deprecated ``GB_ENVIRONMENT`` only supplies the deployment name and mode,
when those are unset, plus what the old names implied: ``PROD`` requires
prod-safe artifacts, ``STAGING``/``DEV`` suffix HF resource groups.
"""

import functools
import json
import logging
import os
from pathlib import Path
from typing import Annotated, Any, Dict, List, Literal, Optional, Union
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from gbcommon.catalogue.source import canonical_source, is_relative_local_source
from gbcommon.utils.env import parse_boolean

logger = logging.getLogger(__name__)

ENV_VAR_DEPLOYMENT_CONFIG = "GBSERVER_DEPLOYMENT_CONFIG"
ENV_VAR_DEPLOYMENT_CONFIG_JSON = "GBSERVER_DEPLOYMENT_CONFIG_JSON"
ENV_VAR_MODE = "GBSERVER_MODE"

MODE_STANDALONE = "standalone"
MODE_SHARED = "shared"
_MODES = (MODE_STANDALONE, MODE_SHARED)

ServerMode = Literal["standalone", "shared"]
CataloguePolicy = Literal["fail", "warn", "off"]
CatalogueSpaceSteps = Literal["allow", "refuse"]
CatalogueLocalRecipes = Literal["allow", "refuse"]
CatalogueConfigCoercion = Literal["literal", "off"]

#: Hosts a ``git+http`` mirror location may use: plain-HTTP git carries no
#: transport security, so it is allowed only where the network is the machine
#: itself (the same rule a ``git+http`` catalogue pin follows).
_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


class CatalogueSignerConfig(BaseModel):
    """A signer whose release signatures this server trusts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    public_key_file: str
    """Path to the signer's PEM public key."""

    catalogues: List[str] = []
    """Catalogue identity URIs this signer may sign (a pin's ``uri`` without a
    PyPI ``==version`` or an OCI ``@digest``); empty means any catalogue."""

    sources: List[str] = []
    """Git URIs of the repos this signer may sign releases of, compared with a
    release record's signed ``source`` after canonicalising both (so
    ``git+https://host/o/r.git`` and ``https://host/o/r`` match); empty means
    any source."""

    @field_validator("sources")
    @classmethod
    def _validate_sources(cls, values: List[str]) -> List[str]:
        """Every scope must be a usable source URI.

        A scope that cannot be canonicalised would silently match nothing, and
        a relative local path would resolve against the server's working
        directory, so both are refused at configuration time.
        """
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise ValueError("source must be a non-empty git URI")
            canonical_source(value)
            if is_relative_local_source(value):
                raise ValueError(
                    f"source {value!r} is a relative local path; "
                    "a file source must be absolute"
                )
        return values

    @property
    def unscoped(self) -> bool:
        """Whether the signer may sign any catalogue from any source."""
        return not self.sources and not self.catalogues


class OciRecordSource(BaseModel):
    """Release records published as OCI artifacts, tagged with the version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["oci"]
    registry: str
    """The registry base URL, e.g. ``https://registry.example.com``."""
    repository: str
    """The repository path, e.g. ``acme/catalogue``."""


class PypiRecordSource(BaseModel):
    """Release records published in the wheel of the released version."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["pypi"]
    index: str
    """The PEP 503 simple index URL."""
    package: str
    """The distribution name, e.g. ``gb-catalogue-acme-eval``."""


class GitRecordSource(BaseModel):
    """Release records in a git repo that holds only records."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["git"]
    uri: str
    """The records repo, with the same schemes as a catalogue uri."""
    path: str = ""
    """Directory holding the records inside the repo ("" for the root)."""


RecordSource = Annotated[
    Union[OciRecordSource, PypiRecordSource, GitRecordSource],
    Field(discriminator="kind"),
]
"""Where a catalogue's release records are published (discriminated on ``kind``)."""


class GitApprovalSource(BaseModel):
    """Approvals in a git repo, ``<path>/<catalogue>/<version>.json`` and ``.sig``
    at the tip of its default branch (``<catalogue>`` is the release record's)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["git"]
    uri: str
    """The approvals repo, with the same schemes as a catalogue uri."""
    path: str = ""
    """Directory holding the approvals inside the repo ("" for the root)."""


class OciApprovalSource(BaseModel):
    """Approvals published as OCI 1.1 referrers of the manifest tagged with
    the released version in ``registry``/``repository``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["oci"]
    registry: str
    """The registry base URL, e.g. ``https://registry.example.com``."""
    repository: str
    """The repository path, e.g. ``acme/catalogue``."""


ApprovalSource = Annotated[
    Union[GitApprovalSource, OciApprovalSource],
    Field(discriminator="kind"),
]
"""Where approvals of a catalogue's releases are published (discriminated on ``kind``)."""


class CatalogueRecordSourcesConfig(BaseModel):
    """The record sources of one catalogue uri.

    ``uri`` is matched exactly against the identity URI of a space.yaml
    ``catalogues:`` pin (its ``uri`` without a PyPI ``==version`` or an OCI
    ``@digest``); the pin's release record is fetched from these sources, in
    order, and verified.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    uri: str
    sources: List[RecordSource] = []
    approval_sources: List[ApprovalSource] = []
    """Where approvals of the catalogue's releases are read from, in order."""

    @model_validator(mode="after")
    def _reject_own_repo(self) -> "CatalogueRecordSourcesConfig":
        for source in self.sources:
            if isinstance(source, GitRecordSource) and source.uri == self.uri:
                raise ValueError(
                    f"a record source must not be the catalogue's own repo "
                    f"({self.uri})"
                )
        return self


class CatalogueMirrorConfig(BaseModel):
    """A mirror of a catalogue repo: where to fetch it instead.

    ``source`` names the repo mirrored; a pin whose uri names the same source
    (compared with
    :func:`gbcommon.catalogue.source.same_source`) is fetched only from the
    mirror's ``locations``, in order, never from its own uri.  The tree is
    still stored under the pin's uri, and its signers, record sources,
    approvals and store key are unchanged.  A private pin (one with a
    ``credential``) is never mirrored.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str
    """The repo mirrored, in any git uri form (canonicalised at load)."""

    locations: List[str] = Field(min_length=1)
    """Where to fetch it from, in order: catalogue uris of any scheme, none
    of them local and none of them pinned (no version, commit or digest);
    a ``git+http`` location must be on a loopback host.  A location of the
    pin's own scheme is fetched by the pinned commit or digest; one of
    another scheme (PyPI, OCI) is fetched by the pinned version and must
    carry the signed release record naming the commit."""

    @field_validator("source")
    @classmethod
    def _validate_source(cls, value: str) -> str:
        """The source must be a usable git repo uri.

        A source that cannot be canonicalised would silently match nothing,
        and a relative local path would resolve against the server's working
        directory, so both are refused at configuration time.
        """
        if not isinstance(value, str) or not value.strip():
            raise ValueError("source must be a non-empty git URI")
        canonical_source(value)
        if is_relative_local_source(value):
            raise ValueError(
                f"source {value!r} is a relative local path; "
                "a file source must be absolute"
            )
        return value

    @field_validator("locations")
    @classmethod
    def _validate_locations(cls, values: List[str]) -> List[str]:
        """Every location must be a remote, unpinned catalogue uri.

        A ``file:`` location would bypass the host allowlist (and an
        air-gap), and a pinned one would be fetched by something other than
        the pinned commit or digest; both are refused at configuration time.
        A ``git+http`` location is refused unless its host is loopback, where
        plain-HTTP git is harmless.  User information, a query and a fragment
        are refused too: a location is echoed in errors and lineage, so it
        must carry no credential.
        """
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise ValueError("location must be a non-empty catalogue URI")
            text = value.strip()
            if "://" not in text:
                raise ValueError(
                    f"location {value!r} must be an absolute URI with a scheme"
                )
            parsed = urlparse(text)
            if parsed.scheme.rsplit("+", 1)[-1].lower() == "file":
                raise ValueError(f"location {value!r} must not be a file URI")
            if (
                parsed.scheme.lower() == "git+http"
                and (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS
            ):
                raise ValueError(
                    f"location {value!r}: git+http is allowed only for "
                    "loopback hosts"
                )
            if (
                parsed.username is not None
                or parsed.password is not None
                or "@" in parsed.netloc
            ):
                raise ValueError(
                    f"location {value!r} must not hold user information"
                )
            if parsed.query or parsed.fragment:
                raise ValueError(
                    f"location {value!r} must not have a query or fragment"
                )
            if "==" in parsed.path:
                raise ValueError(f"location {value!r} must not carry a version")
            if "@" in parsed.path:
                raise ValueError(
                    f"location {value!r} must not carry a commit or digest"
                )
        return values


class GBServerDeploymentSettings(BaseModel):
    """Per-deployment server settings. Defaults are for a local standalone server."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    deployment_name: str = "standalone"
    """A label for this deployment (display, ``{{ gb_environment }}``)."""

    mode: ServerMode = "standalone"

    space_config_branch_name: str = "main"
    """The branch in a space repo holding steps, assetstores, etc."""

    branch_assets: str = ""
    """The branch the CLI reads step/template assets from."""

    assets_repo_url: str = ""
    """The repo the CLI lists templates and steps from."""

    default_space: str = "standalone"

    web_ui_url: str = ""
    """The web UI base URL used in build links; standalone defaults to its own."""

    dashboard_instance: str = ""

    public_space_git_uri: str = ""

    public_space_lh_subnamespace: str = "public"
    """Transitional (YAML only): removed with Lakehouse support."""

    buildwatcher_deployment_yaml: str = "k8s/dep-build-runner.yaml"
    """The runner job template, for the k8s job build runner (relative paths:
    the working directory, ``/app`` in the image)."""

    default_pod_namespace: str = "default"
    """The k8s namespace build runner jobs go to."""

    default_sql_schema: str = "standalone"

    server_log_application_name: str = "gbserver-standalone"

    hf_organization: str = ""

    hf_enterprise_organizations: Optional[List[str]] = None
    """HF organizations that use Enterprise resource groups; None means all.
    Unset, a standalone server advertises its bundled hf store's list."""

    hf_resource_group_suffix: str = ""
    """Appended to space resource-group names (``gbspace-<space>-<suffix>``)."""

    image_repository: str = ""
    """The gbserver image without tag, for runner jobs and built-in steps."""

    user_secret_group: str = ""
    """The secret-manager group holding per-user secrets (default from the name)."""

    require_prod_safe_artifacts: bool = False
    """Reject artifact registrations whose URI is not production-safe."""

    catalogues_enabled: bool = False
    """Resolve ``catalogues:`` of a space.yaml; when false they are ignored."""

    catalogue_store_dir: str = ""
    """Where fetched catalogue commits are kept; empty: ``<data dir>/catalogues``,
    the data dir being ``GBSERVER_DATA_DIR`` or ``~/.gbserver``."""

    catalogue_allowed_hosts: List[str] = []
    """Hosts catalogues, their record and approval sources, and every HTTP
    redirect, wheel-link and token-realm host may be on; empty refuses every
    released catalogue."""

    catalogue_trusted_signers: List[CatalogueSignerConfig] = []
    """Signers whose release signatures verify (YAML only).  A signer with a
    non-empty ``catalogues`` list is used only for pins whose identity URI is in
    it; one with a non-empty ``sources`` list only for release records whose
    signed ``source`` is in it.  A record without a source (schema v1) is
    refused under ``fail``."""

    catalogue_record_sources: List[CatalogueRecordSourcesConfig] = []
    """Where each catalogue's release records are published (YAML only),
    keyed by the identity URI of a pin."""

    catalogue_mirrors: List[CatalogueMirrorConfig] = []
    """Mirrors of catalogue repos (YAML only): a pin whose repo a mirror's
    ``source`` names is fetched only from that mirror's ``locations``, in
    order; a location of the pin's scheme by its pinned commit or digest,
    one of another scheme by its version (the signed record it carries must
    name the pinned commit).  Its signers, record sources, approvals and
    store key stay the pin's.  A private pin is never mirrored."""

    accepted_channels: List[Dict[str, Any]] = []
    """Channels this server accepts catalogues from (YAML only): each entry
    holds a channel's ``name`` (its namespace), ``uri`` (its repository),
    ``keys`` (the public key fingerprints allowed to sign its
    ``channel.yaml``) and ``gate`` (how its new versions are admitted).
    Parsed and checked by
    :func:`gbserver.catalogue.channels_config.parse_accepted_channels`."""

    catalogue_policy: CataloguePolicy = "fail"
    """``fail``: a catalogue that does not verify fails the build; ``warn``: the
    failure is logged and recorded in lineage, and the build continues; ``off``:
    no release record is fetched and nothing is verified, the pinned commit's
    tree is served as released by nobody."""

    catalogue_space_steps: CatalogueSpaceSteps = "allow"
    """``allow``: an unqualified ``space://steps/<step>`` resolves the space's
    own steps (legacy resolution, unverified); ``refuse``: a build that uses
    an unqualified reference to a step that is not a builtin is refused, so
    every step comes from a pinned catalogue or the builtins."""

    catalogue_local_recipes: CatalogueLocalRecipes = "allow"
    """``allow``: a build may carry a local recipe (a ``recipe.yaml``
    submitted with the build archive, unpinned); ``refuse``: a build that
    carries one is refused when it is validated, so every recipe comes
    pinned from a repository."""

    catalogue_config_coercion: CatalogueConfigCoercion = "literal"
    """``literal``: before a catalogue step's config is checked against its
    definition schema, a string is converted when the field's declared type
    is integer, number or boolean and the string is exactly a literal of
    that type (``"20"`` -> 20, ``"0.7"`` -> 0.7, ``"true"`` -> true); a
    migration aid, to be turned off by default and removed.  ``off``: no
    conversion happens."""

    catalogue_mappings_locked: bool = False
    """Refuse a build's ``--catalogue`` mapping that differs from the space's
    ``catalogue_mappings:`` default for the same namespace."""

    catalogue_require_approval: bool = False
    """Serve a released catalogue only with an approval of its release, signed
    by one of ``catalogue_approvers`` with a key other than the release's."""

    catalogue_approvers: List[CatalogueSignerConfig] = []
    """Approvers whose approval signatures verify (YAML only), the shape of
    ``catalogue_trusted_signers``; ``catalogues`` limits one to those URIs,
    ``sources`` to releases whose signed ``source`` is one of those repos."""

    development_server: bool = False
    """A development server accepts ``file://`` catalogues (unsigned, read live),
    ``branch:`` pins and ``gb build start --with-step`` overrides (unsigned)."""

    @model_validator(mode="after")
    def _check_approvals(self) -> "GBServerDeploymentSettings":
        if self.catalogue_require_approval:
            if self.catalogue_policy == "off":
                raise ValueError(
                    "approvals cannot be required when catalogue_policy is off"
                )
            if not self.catalogue_approvers:
                raise ValueError(
                    "approvals cannot be required when no catalogue_approvers "
                    "are configured"
                )
        return self

    # Capabilities advertised to clients (they gate which APIs the CLI uses).
    build_update: bool = True
    build_events: bool = True


# Field -> env var. Existing variable names are kept where one already existed.
ENV_VARS: Dict[str, str] = {
    "deployment_name": "GBSERVER_DEPLOYMENT_NAME",
    "mode": ENV_VAR_MODE,
    "space_config_branch_name": "GBSERVER_SPACE_CONFIG_BRANCH_NAME",
    "branch_assets": "GBSERVER_BRANCH_ASSETS",
    "assets_repo_url": "GBSERVER_ASSETS_REPO_URL",
    "default_space": "GBSERVER_DEFAULT_SPACE",
    "web_ui_url": "GBSERVER_WEB_UI_URL",
    "dashboard_instance": "GBSERVER_DASHBOARD_INSTANCE",
    "public_space_git_uri": "GBSERVER_PUBLIC_SPACE_GIT_URI",
    "buildwatcher_deployment_yaml": "GBSERVER_BUILDWATCHER_DEPLOYMENT_YAML",
    "default_pod_namespace": "GBSERVER_BUILDRUNNERJOB_NAMESPACE",
    "default_sql_schema": "GBSERVER_SQL_SCHEMA",
    "server_log_application_name": "GBSERVER_LOG_APPLICATION_NAME",
    "hf_organization": "GBSERVER_HF_ORGANIZATION",
    "hf_enterprise_organizations": "GBSERVER_HF_ENTERPRISE_ORGANIZATIONS",
    "hf_resource_group_suffix": "GBSERVER_HF_RESOURCE_GROUP_SUFFIX",
    "image_repository": "GBSERVER_IMAGE_REPOSITORY",
    "user_secret_group": "GBSERVER_USER_SECRET_GROUP",
    "require_prod_safe_artifacts": "GBSERVER_REQUIRE_PROD_SAFE_ARTIFACTS",
    "catalogues_enabled": "GBSERVER_CATALOGUES_ENABLED",
    "catalogue_store_dir": "GBSERVER_CATALOGUE_STORE_DIR",
    "catalogue_allowed_hosts": "GBSERVER_CATALOGUE_ALLOWED_HOSTS",
    "catalogue_policy": "GBSERVER_CATALOGUE_POLICY",
    "catalogue_space_steps": "GBSERVER_CATALOGUE_SPACE_STEPS",
    "catalogue_local_recipes": "GBSERVER_CATALOGUE_LOCAL_RECIPES",
    "catalogue_config_coercion": "GBSERVER_CATALOGUE_CONFIG_COERCION",
    "catalogue_require_approval": "GBSERVER_CATALOGUE_REQUIRE_APPROVAL",
    "catalogue_mappings_locked": "GBSERVER_CATALOGUE_MAPPINGS_LOCKED",
    "development_server": "GBSERVER_DEVELOPMENT_SERVER",
    "build_update": "GBSERVER_BUILD_UPDATE",
    "build_events": "GBSERVER_BUILD_EVENTS",
}
YAML_ONLY_FIELDS = {
    "public_space_lh_subnamespace",
    "catalogue_trusted_signers",
    "catalogue_record_sources",
    "catalogue_approvers",
    "catalogue_mirrors",
    "accepted_channels",
}

_BOOL_FIELDS = {
    "require_prod_safe_artifacts",
    "catalogues_enabled",
    "catalogue_require_approval",
    "catalogue_mappings_locked",
    "development_server",
    "build_update",
    "build_events",
}

# A shared server must not silently use these standalone defaults.
REQUIRED_WHEN_SHARED = ("deployment_name", "default_sql_schema")
# A shared server usually sets these too; left unset, it warns.
EXPECTED_WHEN_SHARED = (
    "image_repository",
    "default_pod_namespace",
    "server_log_application_name",
    "public_space_git_uri",
    "web_ui_url",
    "dashboard_instance",
)

_warned_gb_environment = False


def _parse_mode(value: str, source: str) -> str:
    mode = value.strip().lower()
    if mode not in _MODES:
        raise ValueError(f"{source}: expected one of {list(_MODES)}, got {value!r}")
    return mode


def legacy_gb_environment(environ=None) -> Optional[str]:
    """The deprecated ``GB_ENVIRONMENT``, upper-cased (``LOCAL`` -> ``STANDALONE``)."""
    return _legacy_name(
        (os.environ if environ is None else environ).get("GB_ENVIRONMENT")
    )


def _legacy_name(raw: Any) -> Optional[str]:
    if not raw or not str(raw).strip():
        return None
    value = str(raw).strip().upper()
    aliases = {"LOCAL": "STANDALONE", "PRODUCTION": "PROD", "DEVELOPMENT": "DEV"}
    return aliases.get(value, value)


def _legacy_mode(legacy: str) -> str:
    return MODE_STANDALONE if legacy == "STANDALONE" else MODE_SHARED


def _warn_gb_environment(value: str) -> None:
    global _warned_gb_environment
    if not _warned_gb_environment:
        _warned_gb_environment = True
        logger.warning(
            "GB_ENVIRONMENT=%s is deprecated; set %s / %s (or the deployment config "
            "file) instead.",
            value,
            ENV_VAR_MODE,
            ENV_VARS["deployment_name"],
        )


def is_standalone_server() -> bool:
    """True when this gbserver process runs in standalone mode.

    Same precedence as ``load_deployment_settings``: ``GBSERVER_MODE``, the YAML
    file or forwarded JSON (a runner pod's only source), the deprecated
    ``GB_ENVIRONMENT``, else standalone. Env is read live, since ``gbserver
    standalone`` sets ``GBSERVER_MODE`` after import.
    """
    raw = os.environ.get(ENV_VAR_MODE, "").strip()
    if raw:
        return _parse_mode(raw, ENV_VAR_MODE) == MODE_STANDALONE
    mode = _configured_mode(
        os.environ.get(ENV_VAR_DEPLOYMENT_CONFIG),
        os.environ.get(ENV_VAR_DEPLOYMENT_CONFIG_JSON),
    )
    if mode:
        return mode == MODE_STANDALONE
    legacy = legacy_gb_environment()
    return legacy is None or legacy == "STANDALONE"


def _file_values(
    config_path: Optional[str], forwarded: Optional[str]
) -> Dict[str, Any]:
    """Settings from the YAML file, then the forwarded JSON over it."""
    values: Dict[str, Any] = {}
    if config_path:
        values.update(_yaml_values(Path(config_path)))
    if forwarded:
        values.update(json.loads(forwarded))
    return values


@functools.lru_cache(maxsize=8)
def _configured_mode(config_path: Optional[str], forwarded: Optional[str]) -> str:
    """``mode`` from the file or forwarded JSON ("" if unset); cached per source.

    An old runtime-config file's ``env`` key counts like ``GB_ENVIRONMENT``.
    """
    values = _file_values(config_path, forwarded)
    if values.get("mode"):
        return _parse_mode(str(values["mode"]), "mode")
    legacy = _legacy_name(values.get("env"))
    return _legacy_mode(legacy) if legacy else ""


def mode_is_explicit() -> bool:
    """Whether any source names the mode (else it is standalone by default)."""
    return bool(
        os.environ.get(ENV_VAR_MODE, "").strip()
        or _configured_mode(
            os.environ.get(ENV_VAR_DEPLOYMENT_CONFIG),
            os.environ.get(ENV_VAR_DEPLOYMENT_CONFIG_JSON),
        )
        or legacy_gb_environment()
    )


def _env_values(environ) -> Dict[str, Any]:
    values: Dict[str, Any] = {}
    for field, name in ENV_VARS.items():
        raw = environ.get(name)
        if raw is None or not raw.strip():
            continue  # blank counts as unset (e.g. an empty placeholder in a secret)
        if field == "mode":
            values[field] = _parse_mode(raw, name)
        elif field in _BOOL_FIELDS:
            values[field] = parse_boolean(raw)
        elif field in ("hf_enterprise_organizations", "catalogue_allowed_hosts"):
            raw = raw.strip()
            # A JSON list, or comma-separated names.
            values[field] = (
                json.loads(raw)
                if raw.startswith("[")
                else [x.strip() for x in raw.split(",") if x.strip()]
            )
        else:
            values[field] = raw
    return values


def _yaml_values(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"{ENV_VAR_DEPLOYMENT_CONFIG}: no such file: '{path}'")
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{ENV_VAR_DEPLOYMENT_CONFIG}: '{path}' is not a mapping")
    return data


def load_deployment_settings(environ=None) -> GBServerDeploymentSettings:
    """Resolve the settings from defaults, the YAML file and env."""
    environ = os.environ if environ is None else environ
    values = _file_values(
        environ.get(ENV_VAR_DEPLOYMENT_CONFIG),
        environ.get(ENV_VAR_DEPLOYMENT_CONFIG_JSON),
    )
    values.update(_env_values(environ))

    legacy = legacy_gb_environment(environ) or _legacy_name(values.get("env"))
    if legacy and ("deployment_name" not in values or "mode" not in values):
        _warn_gb_environment(legacy)
        values.setdefault("deployment_name", legacy)
        values.setdefault("mode", _legacy_mode(legacy))
    # What the legacy names implied before these settings existed.
    if legacy == "PROD":
        values.setdefault("require_prod_safe_artifacts", True)
    elif legacy in ("STAGING", "DEV"):
        values.setdefault("hf_resource_group_suffix", legacy.lower())

    # Defaults that follow from other settings.
    name = values.get("deployment_name", "standalone")
    values.setdefault("user_secret_group", f"_gbuser-{name.upper()}")
    if values.get("mode", MODE_STANDALONE) == MODE_STANDALONE:
        port = environ.get("GBSERVER_PORT", "8080")
        values.setdefault("web_ui_url", f"http://localhost:{port}/dashboard")
    return GBServerDeploymentSettings.model_validate(values)


def forwarded_settings_env(settings: GBServerDeploymentSettings) -> Dict[str, str]:
    """The env var that carries ``settings`` to a build runner pod."""
    data = settings.model_dump(include=settings.model_fields_set)
    # The runner template quotes values with '...'; keep them free of quotes.
    text = json.dumps(data, sort_keys=True).replace("'", "\\u0027")
    return {ENV_VAR_DEPLOYMENT_CONFIG_JSON: text}


def defaulted_shared_settings(settings: GBServerDeploymentSettings) -> Dict[str, Any]:
    """Env var -> standalone default a shared server is left on (empty when standalone)."""
    if settings.mode != MODE_SHARED:
        return {}
    return {
        ENV_VARS[f]: getattr(settings, f)
        for f in EXPECTED_WHEN_SHARED
        if f not in settings.model_fields_set
    }


def unscoped_signers(settings: GBServerDeploymentSettings) -> List[str]:
    """Names of signers and approvers with neither ``sources`` nor ``catalogues``.

    Such a signer's key is trusted for any catalogue from any source.
    """
    return [
        f"{role} {cfg.name}"
        for role, configs in (
            ("signer", settings.catalogue_trusted_signers),
            ("approver", settings.catalogue_approvers),
        )
        for cfg in configs
        if cfg.unscoped
    ]


def missing_shared_settings(settings: GBServerDeploymentSettings) -> List[str]:
    """Env vars a shared server must set but didn't (empty when standalone)."""
    if settings.mode != MODE_SHARED:
        return []
    return [
        ENV_VARS[f] for f in REQUIRED_WHEN_SHARED if f not in settings.model_fields_set
    ]
