"""Exception taxonomy shared by the kernel, the core services and the HTTP layer.

Contract: ``docs/ctx-contracts.md`` §0.7 (verbatim codes) and
``docs/http-api.md`` §1.4 (exception → HTTP status mapping, implemented in
``trellis.services.http``).

Rules:

* every error carries a stable, machine readable ``code``;
* ``details`` is an optional JSON-safe mapping that the HTTP layer echoes in the
  error envelope (never a traceback, never a secret);
* codes are *contract*: renaming one is a breaking change.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

__all__ = [
    "ActivationClosedError",
    "ActivationScopeError",
    "CapabilityUnavailableError",
    "ConfigError",
    "ConfigInvalidError",
    "ConfigVersionError",
    "EffectClosedError",
    "HttpError",
    "IncompatibleError",
    "InvalidRequestError",
    "JobCancelledError",
    "JobError",
    "JobQueueFullError",
    "JobTimeoutError",
    "LauncherError",
    "MissingParamError",
    "OpenFailedError",
    "PluginApplyError",
    "PluginError",
    "PluginImportError",
    "PluginMetaError",
    "PluginRequiredError",
    "PluginWriteBusyError",
    "ReservedServiceError",
    "ServiceMismatchError",
    "ServiceUnavailableError",
    "TrellisError",
    "UnknownEntityError",
]


class TrellisError(Exception):
    """Base class for every error Trellis raises on purpose."""

    code: str = "internal_error"

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message: str = message
        self.details: dict[str, Any] = dict(details) if details else {}

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe projection used by the HTTP error envelope."""
        payload: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = dict(self.details)
        return payload

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"{type(self).__name__}(code={self.code!r}, message={self.message!r})"


#: Backward-compatible alias for :class:`TrellisError`. It deliberately does not
#: emit a ``DeprecationWarning``: ``pyproject.toml`` turns those from
#: ``trellis.*`` into test failures, so a warning would break every suite that
#: still imports the pre-rename name.
LauncherError = TrellisError


# ── configuration ────────────────────────────────────────────────────────────


class ConfigError(TrellisError):
    """Base class for layered-configuration failures."""

    code = "config_error"


class ConfigInvalidError(ConfigError):
    """A layer could not be parsed/validated. ``details.pointer`` = JSON Pointer."""

    code = "config_invalid"


class ConfigVersionError(ConfigError):
    """``schema_version`` missing/unsupported. No implicit migration in M0."""

    code = "config_version"


# ── plugins ──────────────────────────────────────────────────────────────────


class PluginError(TrellisError):
    """Base class for plugin lifecycle failures."""

    code = "plugin_error"


class ActivationScopeError(PluginError):
    """A plugin registration/teardown write ran off its owning execution lane."""

    code = "activation_scope"


class ActivationClosedError(PluginError):
    """A plugin used a context whose activation generation is no longer open."""

    code = "activation_closed"


class PluginMetaError(PluginError):
    """``PluginMeta`` / ``Config`` model / plugin shape is invalid."""

    code = "plugin_meta"


class PluginImportError(PluginError):
    """The plugin module could not be imported."""

    code = "plugin_import"


class PluginApplyError(PluginError):
    """``apply()`` raised."""

    code = "plugin_apply"


class IncompatibleError(PluginError):
    """``requires_launcher`` is not satisfied by this launcher build."""

    code = "incompatible"


class PluginRequiredError(PluginError):
    """The operation would remove a capability the running app cannot live without.

    The first user is the UI provider: the only enabled plugin that provides
    ``webui`` must not be disabled (baseui 0.8.1 — disabling it turns ``/`` into
    ``404`` with no way back through the UI). A replacement UI plugin overrides it
    by priority instead; then both are enabled and either may be toggled.
    """

    code = "plugin_required"


# ── managed background jobs (T2) ──────────────────────────────────────────────


class JobError(TrellisError):
    """Base class for a managed job's control/query failures."""

    code = "job_error"


class JobCancelledError(JobError):
    """The job was cancelled cooperatively (queued, user or unload)."""

    code = "job_cancelled"


class JobTimeoutError(JobError):
    """The job's execution budget expired; the function should exit promptly."""

    code = "job_timeout"


class JobQueueFullError(JobError):
    """The plugin's bounded job queue has no room for another submitted job."""

    code = "job_queue_full"


class PluginWriteBusyError(PluginError):
    """Another plugin write still holds the manager lock past the admission deadline.

    Raised **before** the caller reads a snapshot or writes anything, so a busy
    response means this request did not run and will not run later. It does not
    cancel the write that is already holding the lock.
    """

    code = "plugin_write_busy"


class ReservedServiceError(PluginError):
    """A plugin tried to provide a kernel-reserved ``ctx`` key."""

    code = "reserved_service"


class ServiceMismatchError(PluginError):
    """The winning service does not satisfy the registered protocol."""

    code = "service_mismatch"


# ── services / request handling ──────────────────────────────────────────────


class ServiceUnavailableError(TrellisError):
    code = "service_unavailable"


class CapabilityUnavailableError(TrellisError):
    code = "capability_unavailable"


class UnknownEntityError(TrellisError):
    code = "not_found"


class InvalidRequestError(TrellisError):
    code = "invalid_request"


class OpenFailedError(TrellisError):
    code = "open_failed"


class MissingParamError(TrellisError):
    code = "missing_param"


class EffectClosedError(TrellisError):
    """``EffectStack.add()`` after the stack was disposed (architecture §3.2)."""

    code = "effect_closed"


class HttpError(TrellisError):
    """An error that already knows its HTTP status (``http-api.md`` §2)."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.status: int = int(status)
        self.code = code
