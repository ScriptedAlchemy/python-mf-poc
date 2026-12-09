"""Data shapes of runtime-core (src/type/config.ts), in Python form.

Records are ``eq=False`` dataclasses: like JS objects they compare by identity,
and the share scope stores the same record objects every container sees.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from typing import Any, Literal, Protocol, TypedDict, Union

from .errors import LOG_CATEGORY, FederationError

DEFAULT_SCOPE = "default"

ShareStrategy = Literal["version-first", "loaded-first"]
CallFrom = Literal["build", "runtime"]
RemoteEntryType = str

Factory = Callable[[], Any]
SharedGetter = Callable[[], Factory]


class CircularLoading(FederationError):
    """Waiting for ``loading`` would never end: its acquisition waits, directly or not, on the caller."""

    def __init__(self, message: str, loading: Loading) -> None:
        super().__init__(f"{LOG_CATEGORY}: {message}")
        self.loading = loading


class Loading:
    """The JS ``loading: Promise``: one acquisition, run at most once, outcome kept.

    The first thread to ask for the result runs the acquisition. Any other
    thread waits for that run and holds no lock while it waits. A failed
    acquisition stays failed; callers get the same exception again.
    """

    __slots__ = ("_fn", "_state", "_value", "_owner", "_done", "__weakref__")

    # Which Loading each blocked thread waits on. Together with each Loading's
    # owner this is the wait-for graph a new waiter checks for a cycle.
    _graph = threading.Lock()
    _blocked: dict[int, Loading] = {}

    def __init__(self, fn: Callable[[], Any]) -> None:
        self._fn: Callable[[], Any] | None = fn
        self._state = "pending"
        self._value: Any = None
        self._owner: int | None = threading.get_ident()
        self._done = threading.Event()

    @classmethod
    def resolved(cls, value: Any) -> Loading:
        done = cls(lambda: value)
        done._settle("fulfilled", value)
        return done

    @property
    def settled(self) -> bool:
        return self._state in ("fulfilled", "rejected")

    @property
    def fulfilled_value(self) -> Any:
        return self._value if self._state == "fulfilled" else None

    @property
    def running_here(self) -> bool:
        return self._state == "running" and self._owner == threading.get_ident()

    @property
    def in_flight_elsewhere(self) -> bool:
        """Created or being run by another thread, and not settled yet."""
        return self._state in ("pending", "running") and self._owner != threading.get_ident()

    def result(self) -> Any:
        if self._state == "fulfilled":
            return self._value
        if self._state == "rejected":
            raise self._value
        me = threading.get_ident()
        with Loading._graph:
            run = self._state == "pending"
            wait = self._state == "running"
            if run:
                self._state, self._owner = "running", me
            elif wait:
                owner = self._owner
                if owner == me:
                    raise CircularLoading(
                        "Circular shared acquisition: a shared getter requested its own share.", self
                    )
                while (blocker := Loading._blocked.get(owner)) is not None:
                    owner = blocker._owner
                    if owner == me:
                        raise CircularLoading(
                            "Circular acquisition across threads: this thread would wait for an "
                            "acquisition that is waiting for this thread.",
                            self,
                        )
                Loading._blocked[me] = self
        if run:
            assert self._fn is not None
            try:
                value = self._fn()
            except BaseException as exc:
                self._settle("rejected", exc)
                raise
            self._settle("fulfilled", value)
            return value
        if wait:
            try:
                self._done.wait()
            finally:
                with Loading._graph:
                    del Loading._blocked[me]
        return self.result()

    def _settle(self, state: str, value: Any) -> None:
        self._fn = None
        self._value = value
        self._state = state
        self._owner = None
        self._done.set()


@dataclass
class ShareConfig:
    singleton: bool = False
    required_version: str | Literal[False] | None = None
    eager: bool = False
    strict_version: bool = False


@dataclass(eq=False, kw_only=True)
class _ShareState:
    from_: str = ""
    use_in: list[str] = field(default_factory=list)
    deps: list[str] = field(default_factory=list)
    lib: Factory | None = None
    loaded: bool | None = None
    loading: Loading | None = None


@dataclass(eq=False, kw_only=True)
class ShareArgs(_ShareState):
    """A share declaration supplied by the caller."""

    version: str | None = None
    get: SharedGetter | None = None
    share_config: ShareConfig | Mapping[str, Any] | None = None
    scope: str | list[str] | None = None
    strategy: ShareStrategy | None = None


@dataclass(eq=False, kw_only=True)
class Shared(_ShareState):
    """A formatted provider in instance options or a share scope."""

    version: str
    get: SharedGetter | None
    share_config: ShareConfig
    scope: list[str]
    strategy: ShareStrategy
    _provider: object | None = field(default=None, repr=False)
    _consumers: dict[object, str] = field(default_factory=dict, repr=False)


@dataclass(eq=False, kw_only=True)
class ShareRequest(_ShareState):
    """A load-time merge can have no local declaration to supply provider fields."""

    version: str | None = None
    get: SharedGetter | None = None
    share_config: ShareConfig | None = None
    scope: str | list[str] | None = None
    strategy: ShareStrategy | None = None
    _provider: object | None = field(default=None, repr=False)
    _consumers: dict[object, str] = field(default_factory=dict, repr=False)


class ShareOverride(TypedDict, total=False):
    version: str
    get: SharedGetter
    share_config: ShareConfig | Mapping[str, Any]
    scope: str | list[str]
    strategy: ShareStrategy | None
    from_: str
    use_in: list[str]
    deps: list[str]
    lib: Factory
    loaded: bool
    loading: Loading


ShareScope = dict[str, dict[str, Shared]]
ShareScopeMap = dict[str, ShareScope]
ShareInfos = dict[str, list[Shared]]


@dataclass(eq=False)
class Remote:
    """A configured remote with an entry interpreted by its loader."""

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
    type: RemoteEntryType | None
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
    RUNTIME-014) and ``dispose()`` (called after the final release).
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
    shared: Mapping[str, ShareArgs | list[ShareArgs]] | None = None
    plugins: list[Any] | None = None
    share_strategy: ShareStrategy | None = None


@dataclass(eq=False)
class LoadShareExtraOptions:
    from_: CallFrom | None = None
    custom_share_info: ShareOverride | None = None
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
            k: [_build(ShareArgs, a) for a in v] if isinstance(v, list) else _build(ShareArgs, v)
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
