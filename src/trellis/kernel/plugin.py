"""Plugin description: ``PluginMeta``, shape resolution, version gates.

Contract: ``docs/plugin-api.md`` §1–§3 and ``docs/ctx-contracts.md`` §0.1/§0.3.

This module deliberately has **no dependency on ``packaging``**: ``requires_launcher``
is a PEP 440 version specifier and M0 ships a small, self-contained parser that
supports the operators plugins actually need (``==``, ``!=``, ``>=``, ``<=``,
``>``, ``<``, ``~=``, ``===``) plus comma-separated combinations, wildcards
(``==1.2.*``) and PEP 440 ordering (epoch, pre/post/dev releases, local
segments).
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from types import ModuleType
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from .errors import ConfigInvalidError, PluginMetaError

__all__ = [
    "KERNEL_PRIORITY",
    "KEY_RE",
    "PLATFORM_VALUES",
    "PRIORITY_MAX",
    "PRIORITY_MIN",
    "InvalidSpecifierError",
    "InvalidVersionError",
    "ParsedVersion",
    "PluginConfig",
    "PluginDefinition",
    "PluginMeta",
    "SpecifierSet",
    "build_plugin_config",
    "build_plugin_meta",
    "changed_restart_fields",
    "check_requires_launcher",
    "current_platform",
    "field_is_secret",
    "field_restart_required",
    "is_valid_plugin_id",
    "is_valid_service_key",
    "json_pointer",
    "matches_platform",
    "parse_version",
    "plugin_config_schema",
    "resolve_plugin_definition",
    "validate_config_model",
    "validate_plugin_id",
    "validate_semver",
    "validate_service_key",
    "validate_specifier",
]

# ── identifiers ──────────────────────────────────────────────────────────────

#: Service keys and plugin ids share one grammar (``ctx-contracts.md`` §0.1).
KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
MAX_KEY_LENGTH = 64

#: SemVer 2.0.0 (https://semver.org) — strict, no ``v`` prefix, no partials.
SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*))*))?"
    r"(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$"
)

PLATFORM_VALUES = ("windows", "darwin", "linux")
PLATFORM_ALIASES: dict[str, tuple[str, ...]] = {
    "windows": ("win", "cygwin", "msys"),
    "darwin": ("darwin",),
    "linux": ("linux",),
}

PRIORITY_MIN = -10_000
PRIORITY_MAX = 999_999
KERNEL_PRIORITY = 1_000_000


def is_valid_service_key(key: object) -> bool:
    return isinstance(key, str) and len(key) <= MAX_KEY_LENGTH and bool(KEY_RE.match(key))


def is_valid_plugin_id(plugin_id: object) -> bool:
    return is_valid_service_key(plugin_id)


def validate_service_key(key: Any, *, field: str = "service key") -> str:
    """Raise :class:`PluginMetaError` unless ``key`` matches the key grammar."""
    if not isinstance(key, str) or not is_valid_service_key(key):
        raise PluginMetaError(
            f"{field}: expected a dotted lowercase key matching "
            f"{KEY_RE.pattern} (max {MAX_KEY_LENGTH} chars), got {key!r}",
            details={"field": field, "value": repr(key)},
        )
    return key


def validate_plugin_id(plugin_id: Any, *, field: str = "id") -> str:
    return validate_service_key(plugin_id, field=field)


def validate_semver(version: Any, *, field: str = "version") -> str:
    """Raise :class:`PluginMetaError` unless ``version`` is SemVer 2.0.0."""
    if not isinstance(version, str) or not SEMVER_RE.match(version):
        raise PluginMetaError(
            f"{field}: expected SemVer 2.0.0 'MAJOR.MINOR.PATCH[-PRERELEASE][+BUILD]' "
            f"(e.g. '1.0.0', not '1.0' or 'v1.0.0'), got {version!r}",
            details={"field": field, "value": repr(version)},
        )
    return version


# ── PEP 440 versions ─────────────────────────────────────────────────────────


class InvalidVersionError(ValueError):
    """Not a PEP 440 version."""


class InvalidSpecifierError(ValueError):
    """Not a PEP 440 version specifier."""


_PEP440_RE = re.compile(
    r"""^\s*v?
    (?:(?P<epoch>\d+)!)?
    (?P<release>\d+(?:\.\d+)*)
    (?:[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>\d+)?)?
    (?:-(?P<post_n1>\d+)|[-_.]?(?P<post_l>post|rev|r)[-_.]?(?P<post_n2>\d+)?)?
    (?:[-_.]?(?P<dev_l>dev)[-_.]?(?P<dev_n>\d+)?)?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?
    \s*$""",
    re.VERBOSE | re.IGNORECASE,
)

_PRE_RANK = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}


@dataclass(frozen=True)
class ParsedVersion:
    """A PEP 440 version plus its total-ordering key."""

    text: str
    epoch: int
    release: tuple[int, ...]
    pre: tuple[int, int] | None
    post: int | None
    dev: int | None
    local: tuple[str, ...] | None

    @property
    def is_prerelease(self) -> bool:
        return self.pre is not None or self.dev is not None

    @property
    def public_release(self) -> tuple[int, ...]:
        return self.release

    def sort_key(self) -> tuple[Any, ...]:
        release = tuple(reversed(list(_dropwhile_zero(reversed(self.release))))) or (0,)
        if self.pre is None and self.post is None and self.dev is not None:
            pre_key: tuple[Any, ...] = (0,)
        elif self.pre is None:
            pre_key = (2,)
        else:
            pre_key = (1, self.pre[0], self.pre[1])
        post_key: tuple[Any, ...] = (0,) if self.post is None else (1, self.post)
        dev_key: tuple[Any, ...] = (0,) if self.dev is None else (1, self.dev)
        if self.local is None:
            local_key: tuple[Any, ...] = (0,)
        else:
            local_key = (
                1,
                tuple(
                    (1, int(part), "") if part.isdigit() else (0, 0, part)
                    for part in self.local
                ),
            )
        return (self.epoch, release, pre_key, post_key, dev_key, local_key)

    def base_key(self) -> tuple[Any, ...]:
        """Ordering key with pre/post/dev/local stripped (used by ``>``/``<``)."""
        return (self.epoch, self.release, self.pre)

    def __str__(self) -> str:  # pragma: no cover - debugging aid
        return self.text


def _dropwhile_zero(values: Iterable[int]) -> list[int]:
    dropped: list[int] = []
    dropping = True
    for value in values:
        if dropping and value == 0:
            continue
        dropping = False
        dropped.append(value)
    return dropped


def parse_version(text: str) -> ParsedVersion:
    """Parse a PEP 440 version (``ValueError`` subclass on failure)."""
    if not isinstance(text, str):
        raise InvalidVersionError(f"version must be a string, got {type(text).__name__}")
    match = _PEP440_RE.match(text)
    if not match:
        raise InvalidVersionError(f"invalid PEP 440 version: {text!r}")
    groups = match.groupdict()
    release = tuple(int(part) for part in groups["release"].split("."))
    pre_label = groups["pre_l"].lower() if groups["pre_l"] else None
    pre: tuple[int, int] | None = None
    if pre_label:
        pre = (_PRE_RANK[pre_label], int(groups["pre_n"] or 0))
    post: int | None = None
    if groups["post_n1"] is not None:
        post = int(groups["post_n1"])
    elif groups["post_l"] is not None:
        post = int(groups["post_n2"] or 0)
    dev: int | None = None
    if groups["dev_l"] is not None:
        dev = int(groups["dev_n"] or 0)
    local: tuple[str, ...] | None = None
    if groups["local"]:
        local = tuple(re.split(r"[-_.]", groups["local"].lower()))
    return ParsedVersion(
        text=text.strip(),
        epoch=int(groups["epoch"] or 0),
        release=release,
        pre=pre,
        post=post,
        dev=dev,
        local=local,
    )


_SPECIFIER_RE = re.compile(r"^(===|==|!=|~=|<=|>=|<|>)\s*(\S(?:.*\S)?)$")
_WILDCARD_RE = re.compile(r"^(.*)\.\*$")


@dataclass(frozen=True)
class _Specifier:
    operator: str
    raw: str
    version: ParsedVersion | None
    prefix: tuple[int, ...] | None = None
    exact_text: str | None = None

    def matches(self, candidate: ParsedVersion) -> bool:
        operator = self.operator
        if operator == "===":
            return (self.exact_text or "").strip() == candidate.text.strip()
        version = self.version
        if version is None:  # pragma: no cover - defensive
            return False
        if operator in ("==", "!="):
            equal = self._equals(candidate, version)
            return equal if operator == "==" else not equal
        if operator == "~=":
            if candidate.sort_key() < version.sort_key():
                return False
            assert self.prefix is not None
            return candidate.release[: len(self.prefix)] == self.prefix
        if operator == ">=":
            return candidate.sort_key() >= version.sort_key()
        if operator == "<=":
            return candidate.sort_key() <= version.sort_key()
        if operator == ">":
            if candidate.sort_key() <= version.sort_key():
                return False
            if version.post is None and candidate.post is not None:
                return candidate.base_key() != version.base_key()
            return True
        if operator == "<":
            if candidate.sort_key() >= version.sort_key():
                return False
            if version.pre is None and candidate.pre is not None:
                return candidate.base_key() != version.base_key()
            return True
        raise InvalidSpecifierError(f"unsupported operator: {operator!r}")

    def _equals(self, candidate: ParsedVersion, version: ParsedVersion) -> bool:
        if self.prefix is not None:
            if candidate.epoch != version.epoch:
                return False
            prefix = self.prefix
            if len(candidate.release) < len(prefix):
                return False
            return candidate.release[: len(prefix)] == prefix
        left = candidate.sort_key()
        right = version.sort_key()
        if version.local is None:
            # A local version identifier never takes part in == (PEP 440).
            left = (*left[:-1], (0,))
            right = (*right[:-1], (0,))
        return left == right

    def mentions_prerelease(self) -> bool:
        if self.version is None:
            return False
        return self.version.is_prerelease

    def __str__(self) -> str:  # pragma: no cover - debugging aid
        return self.raw


class SpecifierSet:
    """A comma-separated PEP 440 specifier set (``""`` accepts every stable)."""

    __slots__ = ("_specs", "_text")

    def __init__(self, specs: Iterable[_Specifier] = (), *, text: str = "") -> None:
        self._specs: tuple[_Specifier, ...] = tuple(specs)
        self._text = text or ",".join(str(spec) for spec in self._specs)

    # ── construction ─────────────────────────────────────────────────────

    @classmethod
    def parse(cls, text: str) -> SpecifierSet:
        """Parse ``">=0.1.0,<2"`` style specifier strings."""
        if not isinstance(text, str):
            raise InvalidSpecifierError(f"version specifier must be a string, got {text!r}")
        raw_parts = [part.strip() for part in text.split(",")] if text.strip() else []
        specs: list[_Specifier] = []
        for part in raw_parts:
            if not part:
                raise InvalidSpecifierError(f"empty version specifier in {text!r}")
            specs.append(_parse_specifier(part))
        return cls(specs, text=text)

    @classmethod
    def any(cls) -> SpecifierSet:
        return cls((), text="")

    # ── introspection ────────────────────────────────────────────────────

    def __bool__(self) -> bool:
        return bool(self._specs)

    def __len__(self) -> int:
        return len(self._specs)

    def __iter__(self) -> Iterator[_Specifier]:
        return iter(self._specs)

    def __str__(self) -> str:  # pragma: no cover - debugging aid
        return self._text

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"SpecifierSet({self._text!r})"

    @property
    def allows_prereleases(self) -> bool:
        return any(spec.mentions_prerelease() for spec in self._specs)

    # ── matching ─────────────────────────────────────────────────────────

    def contains(self, version: str, *, prereleases: bool | None = None) -> bool:
        """``True`` when ``version`` satisfies every specifier in the set."""
        candidate = parse_version(version) if isinstance(version, str) else version
        allow_pre = self.allows_prereleases if prereleases is None else prereleases
        if candidate.is_prerelease and not allow_pre:
            return False
        return all(spec.matches(candidate) for spec in self._specs)


def _parse_specifier(part: str) -> _Specifier:
    match = _SPECIFIER_RE.match(part)
    if not match:
        raise InvalidSpecifierError(f"invalid version specifier: {part!r}")
    operator, operand = match.group(1), match.group(2).strip()
    if operator == "===":
        return _Specifier(operator=operator, raw=part, version=None, exact_text=operand)

    wildcard = _WILDCARD_RE.match(operand)
    if wildcard:
        if operator not in ("==", "!="):
            raise InvalidSpecifierError(
                f"wildcard is only valid with == / !=, got {part!r}"
            )
        prefix_text = wildcard.group(1)
        base = _specifier_version(prefix_text, part=part)
        return _Specifier(
            operator=operator,
            raw=part,
            version=base,
            prefix=base.release,
        )

    version = _specifier_version(operand, part=part)
    if version.local is not None and operator not in ("==", "!="):
        raise InvalidSpecifierError(
            f"local version identifiers are not allowed with {operator!r}: {part!r}"
        )
    if operator == "~=":
        if len(version.release) < 2:
            raise InvalidSpecifierError(
                f"'~=' requires at least two release segments, got {part!r}"
            )
        return _Specifier(
            operator=operator,
            raw=part,
            version=version,
            prefix=version.release[:-1],
        )
    return _Specifier(operator=operator, raw=part, version=version)


def _specifier_version(text: str, *, part: str) -> ParsedVersion:
    """Parse the version half of a specifier, reporting it as a specifier error."""
    try:
        return parse_version(text)
    except InvalidVersionError as exc:
        raise InvalidSpecifierError(f"invalid version specifier {part!r}: {exc}") from exc


def validate_specifier(text: Any, *, field: str = "requires_launcher") -> str:
    """Raise :class:`PluginMetaError` unless ``text`` is a PEP 440 specifier set."""
    if not isinstance(text, str):
        raise PluginMetaError(
            f"{field}: expected a PEP 440 version specifier string, got {text!r}",
            details={"field": field, "value": repr(text)},
        )
    try:
        SpecifierSet.parse(text)
    except InvalidSpecifierError as exc:
        raise PluginMetaError(
            f"{field}: {exc}; expected a PEP 440 specifier such as '>=0.1.0,<1.0.0' "
            f"(operators: ==, !=, >=, <=, >, <, ~=, ===)",
            details={"field": field, "value": text},
        ) from exc
    return text


def check_requires_launcher(
    requires_launcher: str,
    launcher_version: str,
) -> tuple[bool, str, str]:
    """Return ``(compatible, code, reason)`` for a plugin's ``requires_launcher``.

    ``code`` is ``"ok"`` / ``"incompatible"`` / ``"invalid_specifier"`` and
    matches ``CompatibilityReport.code`` (``ctx-contracts.md`` §3.1).
    """
    try:
        specifier = SpecifierSet.parse(requires_launcher)
    except InvalidSpecifierError as exc:
        return False, "invalid_specifier", str(exc)
    try:
        compatible = specifier.contains(launcher_version)
    except InvalidVersionError as exc:  # pragma: no cover - bad launcher build
        return False, "invalid_specifier", str(exc)
    if compatible:
        return True, "ok", f"launcher {launcher_version} satisfies {requires_launcher}"
    return (
        False,
        "incompatible",
        f"launcher {launcher_version} does not satisfy requires_launcher "
        f"{requires_launcher}",
    )


# ── platform gate ────────────────────────────────────────────────────────────


def current_platform() -> str:
    """Normalised host platform: ``windows`` / ``darwin`` / ``linux`` / raw."""
    raw = sys.platform
    for name, prefixes in PLATFORM_ALIASES.items():
        if any(raw.startswith(prefix) for prefix in prefixes):
            return name
    return raw


def matches_platform(
    platforms: Iterable[str] | None,
    *,
    current: str | None = None,
) -> bool:
    """``True`` when ``platforms`` is empty (all platforms) or contains the host."""
    declared = tuple(platforms or ())
    if not declared:
        return True
    host = current if current is not None else sys.platform
    for platform in declared:
        prefixes = PLATFORM_ALIASES.get(platform, (platform,))
        if any(host.startswith(prefix) for prefix in prefixes):
            return True
    return False


# ── PluginConfig / PluginMeta ────────────────────────────────────────────────


class PluginConfig(BaseModel):
    """Base class for plugin configuration models.

    Subclasses inherit ``extra="forbid"`` so unknown configuration keys are
    rejected instead of silently ignored.  This is the same requirement
    :func:`validate_config_model` enforces on plugins.
    """

    model_config = ConfigDict(extra="forbid")


class PluginMeta(BaseModel):
    """The declarative half of a plugin (``docs/plugin-api.md`` §2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    version: str
    description: str = ""
    author: str = ""
    #: Optional identity glyph (baseui 0.8.1): a same-origin image path
    #: (``/assets/plugins/...``) or one of the shell's builtin icon names.
    icon: str | None = None
    requires_launcher: str = ">=0.0.0"
    provides: tuple[str, ...] = ()
    inject: tuple[str, ...] = ()
    priority: int = 0
    platforms: tuple[str, ...] = ()

    def __init__(self, **data: Any) -> None:
        """Construct a meta, surfacing every validation failure as ``PluginMetaError``."""
        try:
            super().__init__(**data)
        except PluginMetaError:
            raise
        except Exception as exc:
            plugin_id = data.get("id", "<unknown>")
            raise PluginMetaError(
                f"plugin {plugin_id!r}: invalid PluginMeta: {_flatten_pydantic(exc)}",
                details={"plugin_id": str(plugin_id), "field": _first_field(exc)},
            ) from exc

    @field_validator("provides", "inject", "platforms", mode="before")
    @classmethod
    def _coerce_tuple(cls, value: Any) -> tuple[Any, ...]:
        if value is None:
            return ()
        if isinstance(value, str):
            return (value,)
        if isinstance(value, (list, tuple, set, frozenset)):
            return tuple(value)
        raise TypeError("expected a sequence of strings")

    @model_validator(mode="after")
    def _validate_semantics(self) -> PluginMeta:
        _validate_meta_fields(self)
        return self

    def __str__(self) -> str:  # pragma: no cover - debugging aid
        return f"{self.id}@{self.version}"


def _validate_meta_fields(meta: PluginMeta) -> None:
    plugin_id = meta.id
    validate_plugin_id(plugin_id)

    if not isinstance(meta.name, str) or not 1 <= len(meta.name) <= 64:
        raise ValueError(
            f"plugin {plugin_id!r} field 'name': expected 1..64 characters, got {meta.name!r}"
        )
    validate_semver(meta.version)
    if not isinstance(meta.description, str) or len(meta.description) > 280:
        raise ValueError(
            f"plugin {plugin_id!r} field 'description': expected at most 280 characters"
        )
    if not isinstance(meta.author, str) or len(meta.author) > 128:
        raise ValueError(
            f"plugin {plugin_id!r} field 'author': expected at most 128 characters"
        )
    validate_specifier(meta.requires_launcher)
    for index, key in enumerate(meta.provides):
        validate_service_key(key, field=f"provides[{index}]")
    for index, key in enumerate(meta.inject):
        validate_service_key(key, field=f"inject[{index}]")
    if not isinstance(meta.priority, int) or isinstance(meta.priority, bool):
        raise ValueError(
            f"plugin {plugin_id!r} field 'priority': expected an int, got {meta.priority!r}"
        )
    if meta.priority == KERNEL_PRIORITY:
        raise ValueError(
            f"plugin {plugin_id!r} field 'priority': {KERNEL_PRIORITY} is reserved for the kernel"
        )
    if not PRIORITY_MIN <= meta.priority <= PRIORITY_MAX:
        raise ValueError(
            f"plugin {plugin_id!r} field 'priority': expected {PRIORITY_MIN}..{PRIORITY_MAX}, "
            f"got {meta.priority}"
        )
    for index, platform in enumerate(meta.platforms):
        if platform not in PLATFORM_VALUES:
            raise ValueError(
                f"plugin {plugin_id!r} field 'platforms[{index}]': expected one of "
                f"{', '.join(PLATFORM_VALUES)}, got {platform!r}"
            )
    _validate_icon(plugin_id, meta.icon)


_ICON_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _validate_icon(plugin_id: str, icon: str | None) -> None:
    """``icon`` is either a same-origin image path or a builtin glyph name.

    It is rendered by the shell (``<img src>`` / inline SVG), so an external URL,
    a scheme, a backslash or markup characters are refused — the same rule the
    webui registration surface applies to ``es_module`` / ``mark``.
    """
    if icon is None:
        return
    if not isinstance(icon, str) or not icon.strip():
        raise ValueError(
            f"plugin {plugin_id!r} field 'icon': expected a non-empty string or null"
        )
    text = icon.strip()
    if text.startswith("/"):
        if text.startswith("//") or "://" in text or "\\" in text:
            raise ValueError(
                f"plugin {plugin_id!r} field 'icon': expected a same-origin image path, "
                f"got {icon!r}"
            )
        if any(char in text for char in "\"'<> \t\n\r"):
            raise ValueError(
                f"plugin {plugin_id!r} field 'icon': path contains characters not allowed "
                f"in an image URL, got {icon!r}"
            )
        return
    if not _ICON_NAME_RE.match(text):
        raise ValueError(
            f"plugin {plugin_id!r} field 'icon': expected a same-origin path (starting '/') "
            f"or a builtin icon name [a-z0-9_-]{{1,32}}, got {icon!r}"
        )


def build_plugin_meta(**kwargs: Any) -> PluginMeta:
    """Construct :class:`PluginMeta`, reporting every failure as ``PluginMetaError``."""
    try:
        return PluginMeta(**kwargs)
    except PluginMetaError:
        raise
    except Exception as exc:  # pydantic.ValidationError and friends
        plugin_id = kwargs.get("id", "<unknown>")
        raise PluginMetaError(
            f"plugin {plugin_id!r}: invalid PluginMeta: {_flatten_pydantic(exc)}",
            details={"plugin_id": str(plugin_id), "field": _first_field(exc)},
        ) from exc


def _flatten_pydantic(exc: Exception) -> str:
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            return "; ".join(
                f"{'.'.join(str(part) for part in error.get('loc', ())) or '<root>'}: "
                f"{error.get('msg', '')}"
                for error in errors()
            )
        except Exception:  # pragma: no cover - defensive
            return str(exc)
    return str(exc)


def _first_field(exc: Exception) -> str | None:
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            found = errors()
        except Exception:  # pragma: no cover - defensive
            return None
        if found:
            loc = found[0].get("loc") or ()
            return ".".join(str(part) for part in loc) or None
    return None


# ── plugin shape resolution ──────────────────────────────────────────────────


@runtime_checkable
class PluginProtocol(Protocol):
    """Class-form plugin contract (``docs/plugin-api.md`` §1)."""

    PLUGIN: Any
    Config: Any

    def apply(self, ctx: Any, config: Any) -> Any: ...


PluginForm = Literal["module", "class"]


@dataclass(frozen=True)
class PluginDefinition:
    """Everything the loader needs from one imported plugin module."""

    meta: PluginMeta
    config_model: type[BaseModel]
    apply: Any
    form: PluginForm
    module: ModuleType


def resolve_plugin_definition(module: ModuleType) -> PluginDefinition:
    """Resolve the module-form or class-form plugin exported by ``module``.

    Mixing both forms, exporting only part of one form, or exporting neither is a
    :class:`PluginMetaError`.
    """
    module_form = tuple(
        name for name in ("PLUGIN", "Config", "apply") if hasattr(module, name)
    )
    class_candidates = _class_form_candidates(module)

    if module_form and class_candidates:
        raise PluginMetaError(
            f"plugin module {module.__name__!r} mixes module form ({', '.join(module_form)}) "
            f"with class form ({', '.join(cls.__name__ for cls in class_candidates)}); "
            "use exactly one form",
            details={"module": module.__name__, "form": "mixed"},
        )
    if len(class_candidates) > 1:
        raise PluginMetaError(
            f"plugin module {module.__name__!r} defines several class-form plugins "
            f"({', '.join(cls.__name__ for cls in class_candidates)}); export exactly one",
            details={"module": module.__name__, "form": "class"},
        )

    if class_candidates:
        return _resolve_class_form(module, class_candidates[0])

    missing = [name for name in ("PLUGIN", "Config", "apply") if not hasattr(module, name)]
    if missing:
        raise PluginMetaError(
            f"plugin module {module.__name__!r} is missing {', '.join(missing)}; "
            "a plugin must export PLUGIN, Config and apply (or one class with those attributes)",
            details={"module": module.__name__, "missing": missing},
        )
    return _build_definition(
        module,
        raw_meta=module.PLUGIN,
        config_model=module.Config,
        apply=module.apply,
        form="module",
    )


def _class_form_candidates(module: ModuleType) -> list[type]:
    found: list[type] = []
    for value in vars(module).values():
        if not isinstance(value, type):
            continue
        if getattr(value, "__module__", None) != module.__name__:
            continue
        if hasattr(value, "PLUGIN") and hasattr(value, "Config") and hasattr(value, "apply"):
            found.append(value)
    return found


def _resolve_class_form(module: ModuleType, plugin_class: type[Any]) -> PluginDefinition:
    try:
        instance = plugin_class()
    except Exception as exc:
        raise PluginMetaError(
            f"plugin class {plugin_class.__name__!r} in {module.__name__!r} could not be "
            f"instantiated: {type(exc).__name__}: {exc}",
            details={"module": module.__name__, "class": plugin_class.__name__},
        ) from exc
    return _build_definition(
        module,
        raw_meta=plugin_class.PLUGIN,
        config_model=plugin_class.Config,
        apply=instance.apply,
        form="class",
    )


def _build_definition(
    module: ModuleType,
    *,
    raw_meta: Any,
    config_model: Any,
    apply: Any,
    form: PluginForm,
) -> PluginDefinition:
    meta = _coerce_meta(raw_meta, module)
    model = validate_config_model(config_model, plugin_id=meta.id)
    if not callable(apply):
        raise PluginMetaError(
            f"plugin {meta.id!r}: 'apply' must be callable, got {type(apply).__name__}",
            details={"plugin_id": meta.id, "field": "apply"},
        )
    return PluginDefinition(meta=meta, config_model=model, apply=apply, form=form, module=module)


def _coerce_meta(raw_meta: Any, module: ModuleType) -> PluginMeta:
    if isinstance(raw_meta, PluginMeta):
        return raw_meta
    if isinstance(raw_meta, Mapping):
        return build_plugin_meta(**dict(raw_meta))
    raise PluginMetaError(
        f"plugin module {module.__name__!r}: PLUGIN must be a PluginMeta instance "
        f"(or a mapping), got {type(raw_meta).__name__}",
        details={"module": module.__name__, "field": "PLUGIN"},
    )


def validate_config_model(config_model: Any, *, plugin_id: str) -> type[BaseModel]:
    """``Config`` must be a ``pydantic.BaseModel`` subclass with ``extra="forbid"``."""
    if not isinstance(config_model, type) or not issubclass(config_model, BaseModel):
        raise PluginMetaError(
            f"plugin {plugin_id!r}: Config must be a pydantic BaseModel subclass, "
            f"got {config_model!r}",
            details={"plugin_id": plugin_id, "field": "Config"},
        )
    extra = config_model.model_config.get("extra")
    if extra != "forbid":
        raise PluginMetaError(
            f"plugin {plugin_id!r}: Config must set model_config = ConfigDict(extra='forbid') "
            f"(got extra={extra!r}); unknown configuration fields are user errors",
            details={"plugin_id": plugin_id, "field": "Config.model_config.extra"},
        )
    return config_model


def json_pointer(location: Iterable[Any]) -> str:
    """Render a pydantic error location as a JSON Pointer (``/plugins/x/port``)."""
    parts = [str(part) for part in location]
    if not parts:
        return ""
    escaped = [part.replace("~", "~0").replace("/", "~1") for part in parts]
    return "/" + "/".join(escaped)


def build_plugin_config(
    model: type[BaseModel],
    raw: Mapping[str, Any] | BaseModel | None,
    *,
    plugin_id: str,
) -> BaseModel:
    """Validate ``raw`` against a plugin ``Config`` model (whole-replace semantics)."""
    if isinstance(raw, BaseModel):
        if isinstance(raw, model):
            return raw
        data: dict[str, Any] = raw.model_dump(mode="python")
    elif raw is None:
        data = {}
    elif isinstance(raw, Mapping):
        data = dict(raw)
    else:
        raise ConfigInvalidError(
            f"plugin {plugin_id!r} config: expected an object, got {type(raw).__name__}",
            details={"plugin_id": plugin_id, "pointer": ""},
        )
    try:
        return model.model_validate(data)
    except Exception as exc:
        errors = getattr(exc, "errors", None)
        detail_errors: list[dict[str, Any]] = []
        pointer = ""
        if callable(errors):
            try:
                raw_errors = errors()
            except Exception:  # pragma: no cover - defensive
                raw_errors = []
            for error in raw_errors:
                location = json_pointer(error.get("loc", ()))
                if not pointer:
                    pointer = location
                detail_errors.append(
                    {
                        "pointer": location,
                        "message": str(error.get("msg", "")),
                        "type": str(error.get("type", "")),
                    }
                )
        raise ConfigInvalidError(
            f"plugin {plugin_id!r} config is invalid: {_flatten_pydantic(exc)}",
            details={"plugin_id": plugin_id, "pointer": pointer, "errors": detail_errors},
        ) from exc


def plugin_config_schema(model: type[BaseModel]) -> dict[str, Any]:
    """JSON Schema 2020-12 for a plugin ``Config`` model."""
    schema = model.model_json_schema(mode="validation")
    schema.setdefault("$schema", "https://json-schema.org/draft/2020-12/schema")
    return schema


def field_restart_required(model: type[BaseModel], field_name: str) -> bool:
    """``True`` when the field is declared ``json_schema_extra={'restart_required': True}``."""
    field = model.model_fields.get(field_name)
    extra = getattr(field, "json_schema_extra", None)
    return bool(isinstance(extra, Mapping) and extra.get("restart_required"))


def field_is_secret(field: Any) -> bool:
    """Secret heuristic: ``Field(repr=False)`` or ``json_schema_extra={'secret': True}``."""
    if field is None:
        return False
    extra = getattr(field, "json_schema_extra", None)
    if isinstance(extra, Mapping) and extra.get("secret"):
        return True
    return getattr(field, "repr", True) is False


def changed_restart_fields(
    model: type[BaseModel],
    before: Mapping[str, Any],
    after: Mapping[str, Any],
) -> list[str]:
    """Fields whose value changed *and* that cannot be hot-reloaded."""
    changed: list[str] = []
    for name in model.model_fields:
        if field_restart_required(model, name) and before.get(name) != after.get(name):
            changed.append(name)
    return changed
