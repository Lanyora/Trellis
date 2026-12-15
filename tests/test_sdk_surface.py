"""Contract tests for the stable ``trellis.sdk`` re-export surface."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from trellis import sdk
from trellis.kernel import context as context_module
from trellis.kernel import effect as effect_module
from trellis.kernel import errors as errors_module
from trellis.kernel import jobs as jobs_module
from trellis.kernel import plugin as plugin_module
from trellis.kernel import plugin_context as plugin_context_module
from trellis.services import config as config_module
from trellis.services import http as http_module
from trellis.services import paths as paths_module
from trellis.services import plugins as plugins_module
from trellis.services import themes as themes_module
from trellis.services import webui as webui_module

EXPECTED = {
    "ActivationClosedError",
    "ActivationScopeError",
    "CapabilityUnavailableError",
    "ChangeResult",
    "CompatibilityReport",
    "ConfigChange",
    "ConfigConflictError",
    "ConfigDump",
    "ConfigError",
    "ConfigInvalidError",
    "ConfigLayer",
    "ConfigService",
    "ConfigSource",
    "ConfigVersionError",
    "DataConfig",
    "Diagnostic",
    "Disposer",
    "EffectClosedError",
    "EffectiveConfig",
    "Handler",
    "HttpError",
    "HttpHost",
    "HttpRequest",
    "HttpResponse",
    "IconRef",
    "IncompatibleError",
    "InsertEntry",
    "InvalidRequestError",
    "Job",
    "JobCancelledError",
    "JobError",
    "JobErrorInfo",
    "JobInfo",
    "JobQueueFullError",
    "JobState",
    "JobTimeoutError",
    "LoggingConfig",
    "MissingParamError",
    "OpenAction",
    "OpenFailedError",
    "OverrideEntry",
    "PathKey",
    "PathsService",
    "PluginApplyError",
    "PluginConfig",
    "PluginContext",
    "PluginError",
    "PluginErrorInfo",
    "PluginImportError",
    "PluginJobs",
    "PluginManager",
    "PluginMeta",
    "PluginMetaError",
    "PluginRecord",
    "PluginRequiredError",
    "PluginState",
    "PluginWriteBusyError",
    "ReservedServiceError",
    "Router",
    "ServerConfig",
    "ServiceCandidate",
    "ServiceMismatchError",
    "ServiceRecord",
    "ServiceUnavailableError",
    "ServicesSnapshot",
    "SettingPanel",
    "SlotKey",
    "ThemeManifest",
    "ThemeMode",
    "ThemeRecord",
    "ThemeService",
    "TrellisError",
    "UnknownEntityError",
    "WebUICapability",
    "WebUIHost",
    "Widget",
    "bytes_response",
    "error_envelope",
    "error_response",
    "json_response",
    "redirect",
    "text_response",
}

CANONICAL = {
    "PluginMeta": plugin_module.PluginMeta,
    "PluginConfig": plugin_module.PluginConfig,
    "PluginContext": plugin_context_module.PluginContext,
    "Disposer": effect_module.Disposer,
    "PluginJobs": jobs_module.PluginJobs,
    "Job": jobs_module.Job,
    "JobState": jobs_module.JobState,
    "JobInfo": jobs_module.JobInfo,
    "JobErrorInfo": jobs_module.JobErrorInfo,
    "HttpHost": http_module.HttpHost,
    "HttpRequest": http_module.HttpRequest,
    "HttpResponse": http_module.HttpResponse,
    "Router": http_module.Router,
    "Handler": http_module.Handler,
    "json_response": http_module.json_response,
    "text_response": http_module.text_response,
    "bytes_response": http_module.bytes_response,
    "error_envelope": http_module.error_envelope,
    "error_response": http_module.error_response,
    "redirect": http_module.redirect,
    "WebUIHost": webui_module.WebUIHost,
    "Widget": webui_module.Widget,
    "SettingPanel": webui_module.SettingPanel,
    "SlotKey": webui_module.SlotKey,
    "WebUICapability": webui_module.WebUICapability,
    "IconRef": webui_module.IconRef,
    "ServiceCandidate": context_module.ServiceCandidate,
    "ServiceRecord": context_module.ServiceRecord,
    "ConfigService": config_module.ConfigService,
    "ConfigChange": config_module.ConfigChange,
    "ConfigConflictError": config_module.ConfigConflictError,
    "ConfigDump": config_module.ConfigDump,
    "ConfigLayer": config_module.ConfigLayer,
    "ConfigSource": config_module.ConfigSource,
    "DataConfig": config_module.DataConfig,
    "EffectiveConfig": config_module.EffectiveConfig,
    "InsertEntry": config_module.InsertEntry,
    "LoggingConfig": config_module.LoggingConfig,
    "ServerConfig": config_module.ServerConfig,
    "PluginManager": plugins_module.PluginManager,
    "PluginRecord": plugins_module.PluginRecord,
    "PluginState": plugins_module.PluginState,
    "ChangeResult": plugins_module.ChangeResult,
    "CompatibilityReport": plugins_module.CompatibilityReport,
    "Diagnostic": plugins_module.Diagnostic,
    "OverrideEntry": plugins_module.OverrideEntry,
    "PluginErrorInfo": plugins_module.PluginErrorInfo,
    "ServicesSnapshot": plugins_module.ServicesSnapshot,
    "PathsService": paths_module.PathsService,
    "OpenAction": paths_module.OpenAction,
    "PathKey": paths_module.PathKey,
    "ThemeService": themes_module.ThemeService,
    "ThemeManifest": themes_module.ThemeManifest,
    "ThemeMode": themes_module.ThemeMode,
    "ThemeRecord": themes_module.ThemeRecord,
    "TrellisError": errors_module.TrellisError,
    "ConfigError": errors_module.ConfigError,
    "ConfigVersionError": errors_module.ConfigVersionError,
    "EffectClosedError": errors_module.EffectClosedError,
    "HttpError": errors_module.HttpError,
    "IncompatibleError": errors_module.IncompatibleError,
    "InvalidRequestError": errors_module.InvalidRequestError,
    "MissingParamError": errors_module.MissingParamError,
    "OpenFailedError": errors_module.OpenFailedError,
    "PluginError": errors_module.PluginError,
    "PluginImportError": errors_module.PluginImportError,
    "PluginMetaError": errors_module.PluginMetaError,
    "PluginApplyError": errors_module.PluginApplyError,
    "PluginRequiredError": errors_module.PluginRequiredError,
    "ConfigInvalidError": errors_module.ConfigInvalidError,
    "ServiceUnavailableError": errors_module.ServiceUnavailableError,
    "ServiceMismatchError": errors_module.ServiceMismatchError,
    "CapabilityUnavailableError": errors_module.CapabilityUnavailableError,
    "UnknownEntityError": errors_module.UnknownEntityError,
    "JobError": errors_module.JobError,
    "JobCancelledError": errors_module.JobCancelledError,
    "JobTimeoutError": errors_module.JobTimeoutError,
    "JobQueueFullError": errors_module.JobQueueFullError,
    "ActivationScopeError": errors_module.ActivationScopeError,
    "ActivationClosedError": errors_module.ActivationClosedError,
    "PluginWriteBusyError": errors_module.PluginWriteBusyError,
    "ReservedServiceError": errors_module.ReservedServiceError,
}


def test_public_surface_is_the_exact_stable_set() -> None:
    assert set(sdk.__all__) == EXPECTED
    assert len(sdk.__all__) == len(EXPECTED), "duplicate names in __all__"
    assert set(CANONICAL) == EXPECTED
    public_attributes = {
        name for name in vars(sdk) if not name.startswith("_")
    }
    assert public_attributes == EXPECTED


def test_every_export_is_the_same_object_as_its_canonical_source() -> None:
    for name, canonical in CANONICAL.items():
        assert getattr(sdk, name) is canonical, name


def test_protocol_signature_dtos_are_part_of_the_sdk() -> None:
    """Exported protocols/facades refer only to exported DTO/error types."""
    referenced = {
        "ConfigService": {
            "ConfigChange",
            "ConfigDump",
            "ConfigLayer",
            "ConfigSource",
            "EffectiveConfig",
            "ServerConfig",
            "DataConfig",
            "LoggingConfig",
            "InsertEntry",
        },
        "PluginManager": {
            "CompatibilityReport",
            "Diagnostic",
            "OverrideEntry",
            "PluginErrorInfo",
            "PluginRecord",
            "PluginState",
            "ServicesSnapshot",
            "ServiceRecord",
            "ServiceCandidate",
        },
        "PluginContext": {"ServiceRecord", "ServiceCandidate"},
        "PathsService": {"OpenAction", "PathKey"},
        "ThemeService": {"ThemeManifest", "ThemeMode", "ThemeRecord"},
    }
    for protocol, names in referenced.items():
        assert hasattr(sdk, protocol), protocol
        for name in names:
            assert name in sdk.__all__, f"{protocol} signature references {name}"


def test_internal_implementation_types_are_not_exported() -> None:
    excluded = [
        "Context",
        "Loader",
        "EffectStack",
        "JobHub",
        "ReloadQueue",
        "PluginDefinition",
        "Publication",
        "LauncherError",
        "DefaultConfigService",
        "DefaultPluginManager",
        "DefaultHttpHost",
        "DefaultWebUIHost",
        "DefaultThemeService",
        "DefaultPathsService",
        "build_plugin_meta",
        "build_plugin_config",
        "validate_config_model",
        "validate_plugin_id",
        "resolve_plugin_definition",
        "mount_plugin_api",
        "mount_theme_api",
        "KERNEL_PRIORITY",
        "PRIORITY_MIN",
        "PRIORITY_MAX",
        "CSRF_HEADER",
        "JSON_MEDIA_TYPE",
        "DEFAULT_MAX_WORKERS",
    ]
    for name in excluded:
        assert not hasattr(sdk, name), name


def test_plugin_config_rejects_unknown_fields_and_subclasses_inherit_it() -> None:
    assert plugin_module.PluginConfig.model_config.get("extra") == "forbid"

    class ExampleConfig(sdk.PluginConfig):
        value: int = 1

    assert ExampleConfig(value=3).value == 3
    with pytest.raises(ValidationError):
        ExampleConfig(unknown=True)  # type: ignore[call-arg]

    class ChildConfig(ExampleConfig):
        label: str = "ok"

    with pytest.raises(ValidationError):
        ChildConfig(value=2, unknown=True)  # type: ignore[call-arg]


def test_key_public_enums_and_error_hierarchy_are_locked() -> None:
    assert [state.value for state in sdk.JobState] == [
        "queued",
        "running",
        "succeeded",
        "failed",
        "cancelled",
        "timed_out",
    ]
    assert [state.value for state in sdk.PluginState] == [
        "active",
        "overridden",
        "disabled",
        "failed",
        "waiting",
        "applying",
        "reloading",
    ]
    assert [capability.value for capability in sdk.WebUICapability] == [
        "widgets",
        "settings",
        "themes",
        "search",
    ]

    assert issubclass(sdk.PluginError, sdk.TrellisError)
    for name in (
        "PluginMetaError",
        "PluginApplyError",
        "ActivationScopeError",
        "ActivationClosedError",
        "PluginWriteBusyError",
        "ReservedServiceError",
        "ServiceMismatchError",
    ):
        assert issubclass(getattr(sdk, name), sdk.PluginError), name
    assert issubclass(sdk.ConfigInvalidError, sdk.TrellisError)
    assert issubclass(sdk.ServiceUnavailableError, sdk.TrellisError)
    assert issubclass(sdk.CapabilityUnavailableError, sdk.TrellisError)
    for name in ("JobCancelledError", "JobTimeoutError", "JobQueueFullError"):
        assert issubclass(getattr(sdk, name), sdk.JobError), name
    assert issubclass(sdk.JobError, sdk.TrellisError)

    assert sdk.PluginError.code == "plugin_error"
    assert sdk.PluginMetaError.code == "plugin_meta"
    assert sdk.PluginApplyError.code == "plugin_apply"
    assert sdk.PluginWriteBusyError.code == "plugin_write_busy"
    assert sdk.ActivationScopeError.code == "activation_scope"
    assert sdk.ActivationClosedError.code == "activation_closed"
    assert sdk.JobTimeoutError.code == "job_timeout"
    assert sdk.JobCancelledError.code == "job_cancelled"
    assert sdk.ReservedServiceError.code == "reserved_service"
    assert sdk.ServiceMismatchError.code == "service_mismatch"


def test_plugin_meta_round_trips_through_the_sdk() -> None:
    meta = sdk.PluginMeta(
        id="acme.sdk",
        name="SDK",
        version="1.0.0",
        requires_launcher="~=0.1.0",
    )
    assert meta.id == "acme.sdk"
    assert meta.requires_launcher == "~=0.1.0"

    class Config(sdk.PluginConfig):
        greeting: str = "hi"

    assert Config().model_dump() == {"greeting": "hi"}
