"""Data shapes of runtime-core (src/type/config.ts), in Python form.

Records are ``eq=False`` dataclasses: like JS objects they compare by identity,
and the share scope stores the same record objects every container sees.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from typing import Any, Literal, Protocol, Union

DEFAULT_SCOPE = "default"
DEFAULT_REMOTE_TYPE = "manifest"

ShareStrategy = Literal["version-first", "loaded-first"]
CallFrom = Literal["build", "runtime"]
RemoteEntryType = Literal["manifest", "module"]

Factory = Callable[[], Any]
SharedGetter = Callable[[], Factory]


class Loading:
    """The JS ``loading: Promise``: one acquisition, run at most once, outcome kept.

    A failed acquisition stays failed; callers get the same exception again.
    """

    __slots__ = ("_fn", "_state", "_value", "__weakref__")

    def __init__(self, fn: Callable[[], Any]) -> None:
        self._fn = fn
        self._state = "pending"
        self._value: Any = None

    @classmethod
    def resolved(cls, value: Any) -> Loading:
        done = cls(lambda: value)
        done._state, done._value = "fulfilled", value
        return done

    @property
    def settled(self) -> bool:
        return self._state in ("fulfilled", "rejected")

    def result(self) -> Any:
        if self._state == "fulfilled":
            return self._value
        if self._state == "rejected":
            raise self._value
        if self._state == "running":
            from .errors import error

            error("Circular shared acquisition: a shared getter requested its own share.")
        self._state = "running"
        try:
            self._value = self._fn()
        except BaseException as exc:
            self._state, self._value = "rejected", exc
            raise
        self._state = "fulfilled"
        return self._value


@dataclass
class ShareConfig:
    singleton: bool = False
    required_version: str | Literal[False] | None = None
    eager: bool = False
    strict_version: bool = False


@dataclass(eq=False)
class Shared:
    """One provider record in a share scope (JS ``Shared``), and the user input for one.

    As input (JS ``ShareArgs``) ``share_config`` may be a partial mapping, ``scope``
    a string, and ``get``/``lib`` absent; ``format_share`` fills the rest.
    ``get_target_shared_options`` can produce a partial record exactly as the
    JS object merge can, so the formatted fields stay optional.
    """

    version: str | None = None
    get: SharedGetter | None = None
    share_config: ShareConfig | Mapping[str, Any] | None = None
    scope: str | list[str] | None = None
    from_: str = ""
    use_in: list[str] = field(default_factory=list)
    deps: list[str] = field(default_factory=list)
    strategy: ShareStrategy | None = None
    lib: Factory | None = None
    loaded: bool | None = None
    loading: Loading | None = None
    _provider: object | None = field(default=None, repr=False)
    _consumers: dict[object, str] = field(default_factory=dict, repr=False)


ShareScope = dict[str, dict[str, Shared]]
ShareScopeMap = dict[str, ShareScope]
ShareInfos = dict[str, list[Shared]]


@dataclass(eq=False)
class Remote:
    """A configured remote. ``entry`` is a manifest URL or path, or for
    ``type="module"`` an object exporting ``init``/``get`` or a ``pkg.mod:attr`` string."""

    name: str
    entry: Any = ""
    alias: str | None = None
    share_scope: str | list[str] | None = None
    type: RemoteEntryType | None = None
    version: str | None = None


@dataclass(eq=False)
class RemoteInfo:
    name: str
    entry: Any
    type: RemoteEntryType
    share_scope: str | list[str]
    alias: str | None = None
    version: str | None = None


@dataclass(eq=False)
class RemoteEntryInitOptions:
    version: str
    share_scope_keys: str | list[str]
    # JS defines shareScopeMap as non-enumerable so container init does not copy it into options.
    share_scope_map: ShareScopeMap = field(repr=False, default_factory=dict)


@dataclass(eq=False)
class InitToken:
    from_: str


InitScope = list[InitToken]


class RemoteEntryExports(Protocol):
    """What a remote entry provides (JS ``RemoteEntryExports``).

    Optional members a Python entry may also define: ``exposes`` (names listed in
    RUNTIME-014) and ``dispose()`` (called when the remote is removed).
    """

    def init(
        self,
        share_scope: ShareScope,
        init_scope: InitScope | None = None,
        remote_entry_init_options: RemoteEntryInitOptions | None = None,
    ) -> Any: ...

    def get(self, expose: str) -> Factory | None: ...


@dataclass(eq=False)
class Options:
    name: str
    id: str | None = None
    version: str | None = None
    remotes: list[Remote] = field(default_factory=list)
    shared: ShareInfos = field(default_factory=dict)
    plugins: list[Any] = field(default_factory=list)
    share_strategy: ShareStrategy | None = None


@dataclass(eq=False)
class UserOptions:
    name: str
    id: str | None = None
    version: str | None = None
    remotes: list[Remote] | None = None
    shared: Mapping[str, Shared | list[Shared]] | None = None
    plugins: list[Any] | None = None
    share_strategy: ShareStrategy | None = None


@dataclass(eq=False)
class LoadShareExtraOptions:
    from_: CallFrom | None = None
    custom_share_info: Mapping[str, Any] | None = None
    resolver: Callable[[list[Shared] | None], Shared | None] | None = None
    context: dict[str, Any] | None = None


@dataclass(eq=False)
class PreloadRemoteArgs:
    name_or_alias: str


UserOptionsInput = Union[UserOptions, Mapping[str, Any]]


def js_falsy(value: Any) -> bool:
    """JavaScript falsiness. Unlike Python, an empty dict, list or other object is truthy in JS."""
    if value is None or value is False:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return value == 0 or value != value
    if isinstance(value, str):
        return value == ""
    return False


def _build(cls: type, value: Any) -> Any:
    if value is None or isinstance(value, cls):
        return value
    if isinstance(value, Mapping):
        return cls(**value)
    raise TypeError(f"expected {cls.__name__} or a mapping, got {type(value).__name__}")


def as_user_options(value: UserOptionsInput) -> UserOptions:
    opts: UserOptions = _build(UserOptions, value)
    if opts.remotes is not None:
        opts.remotes = [_build(Remote, r) for r in opts.remotes]
    if opts.shared is not None:
        opts.shared = {
            k: [_build(Shared, a) for a in v] if isinstance(v, list) else _build(Shared, v)
            for k, v in opts.shared.items()
        }
    return opts


def as_shared_config(value: ShareConfig | Mapping[str, Any] | None) -> dict[str, Any]:
    """Fields the caller actually set, so defaults can be merged under them like a JS spread."""
    if value is None:
        return {}
    if isinstance(value, ShareConfig):
        return {f.name: getattr(value, f.name) for f in fields(value) if getattr(value, f.name) is not None}
    return {k: v for k, v in value.items() if v is not None}
