"""Payload types for FederationRuntimePlugin hooks."""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

from .hooks import PluginSystem
from .types import (
    CallFrom, Factory, InitScope, Loading, Options, PreloadRemoteArgs, Remote,
    RemoteEntryExports, RemoteEntryInitOptions, RemoteInfo, Shared, ShareInfos, ShareRequest,
    ShareScope, ShareScopeMap, UserOptions,
)

if TYPE_CHECKING:
    from .core import ModuleFederation
    from .module import Module


class _Origin(TypedDict):
    origin: "ModuleFederation"


class InitPayload(_Origin):
    options: Options


class BeforeInitPayload(InitPayload):
    user_options: UserOptions
    share_info: ShareInfos


class BeforeInitContainerPayload(_Origin):
    share_scope: ShareScope
    remote_entry_init_options: RemoteEntryInitOptions
    init_scope: InitScope
    remote_info: RemoteInfo


class InitContainerPayload(BeforeInitContainerPayload):
    id: str | None
    remote_entry_exports: RemoteEntryExports


ResourceType = Literal["remote_entry", "manifest", "archive"]


class ResourceContext(TypedDict):
    initiator: NotRequired[Literal["load_remote", "preload_remote", "load_share", "prefetch"]]
    id: NotRequired[str]
    resource_type: ResourceType
    url: str
    expose: NotRequired[str | None]


class FetchOptions(TypedDict):
    method: str
    headers: dict[str, str]


class FetchPayload(TypedDict):
    url: str
    init: FetchOptions
    remote_info: RemoteInfo | None
    resource_context: ResourceContext


ImportKind = Literal["remote", "shared", "owned", "external"]


class ResolveImportPayload(_Origin):
    name: str
    importer: str
    kind: ImportKind


class LoadEntryPayload(_Origin):
    loader_hook: PluginSystem
    remote_info: RemoteInfo
    remote_entry_exports: RemoteEntryExports | None
    resource_context: ResourceContext | None


class LoadEntryErrorPayload(_Origin):
    get_remote_entry: Callable[..., RemoteEntryExports]
    remote_info: RemoteInfo
    remote_entry_exports: RemoteEntryExports | None
    global_loading: dict[str, Loading]
    unique_key: str
    resource_context: ResourceContext | None


class AfterLoadEntryPayload(_Origin):
    remote_info: RemoteInfo
    remote_entry_exports: RemoteEntryExports | None
    resource_context: ResourceContext | None
    error: BaseException | None
    recovered: bool
    cached: bool


class BeforeInitRemotePayload(_Origin):
    id: str | None
    remote_info: RemoteInfo


class AfterInitRemotePayload(BeforeInitRemotePayload):
    remote_entry_exports: RemoteEntryExports
    error: BaseException | None
    cached: bool


class GetModuleFactoryPayload(TypedDict):
    remote_entry_exports: RemoteEntryExports
    expose: str
    module_info: RemoteInfo


class BeforeGetExposePayload(GetModuleFactoryPayload, _Origin):
    id: str


class AfterGetExposePayload(BeforeGetExposePayload):
    module_factory: Factory | None
    error: BaseException | None


class BeforeExecuteFactoryPayload(_Origin):
    id: str
    expose: str
    module_info: RemoteInfo
    load_factory: bool


class AfterExecuteFactoryPayload(BeforeExecuteFactoryPayload):
    expose_module: Any
    error: BaseException | None


class BeforeRegisterRemotePayload(_Origin):
    remote: Remote


class RegisterRemotePayload(BeforeRegisterRemotePayload):
    pass


class BeforeRequestPayload(_Origin):
    id: str
    options: Options


class AfterMatchRemotePayload(BeforeRequestPayload):
    pkg_name_or_alias: str | None
    expose: str | None
    remote: Remote | None
    remote_info: RemoteInfo | None
    error: BaseException | None


class AfterResolvePayload(BeforeRequestPayload):
    pkg_name_or_alias: str
    expose: str
    remote: Remote
    remote_info: RemoteInfo


class ModuleOptions(TypedDict):
    host: "ModuleFederation"
    remote_info: RemoteInfo


class OnLoadPayload(_Origin):
    id: str
    pkg_name_or_alias: str
    expose: str
    expose_module: Any
    expose_module_factory: Factory | None
    remote: Remote
    options: ModuleOptions
    module_instance: "Module"


class ErrorLoadRemotePayload(_Origin):
    id: str
    error: BaseException
    from_: CallFrom
    lifecycle: Literal["on_load", "before_request", "before_load_share"]
    options: Options
    expose: str | None
    remote: RemoteInfo | None


class LoadRemoteOptions(TypedDict):
    load_factory: bool
    from_: CallFrom


class AfterLoadRemotePayload(_Origin):
    id: str
    expose: str | None
    remote: RemoteInfo | None
    options: LoadRemoteOptions
    error: BaseException | None
    recovered: bool


class BeforePreloadRemotePayload(_Origin):
    preload_ops: list[PreloadRemoteArgs | str]
    options: Options


class PreloadResult(TypedDict):
    remote: Remote | None
    id: str
    status: Literal["success", "error"]
    error: NotRequired[BaseException]


class AfterPreloadRemotePayload(BeforePreloadRemotePayload):
    results: list[PreloadResult]
    error: BaseException | None


class BeforeRegisterSharePayload(_Origin):
    pkg_name: str
    shared: Shared


class AfterRegisterSharePayload(BeforeRegisterSharePayload):
    scope: str
    previous_shared: Shared | None
    registered_shared: Shared | None
    trigger: str
    share_scope_map: ShareScopeMap


class BeforeLoadSharePayload(_Origin):
    pkg_name: str
    share_info: Shared | ShareRequest
    shared: ShareInfos
    load_context: dict[str, Any] | None


class LoadSharePayload(BeforeLoadSharePayload):
    pass


class AfterLoadSharePayload(_Origin):
    pkg_name: str
    share_info: Shared | ShareRequest | None
    selected_shared: Shared | None
    shared: ShareInfos
    share_scope_map: ShareScopeMap
    lifecycle: Literal["load_share"]
    load_context: dict[str, Any] | None


class ErrorLoadSharePayload(_Origin):
    pkg_name: str
    share_info: Shared | ShareRequest | None
    shared: ShareInfos
    share_scope_map: ShareScopeMap
    lifecycle: Literal["load_share"]
    error: BaseException | None
    recovered: bool | None
    load_context: dict[str, Any] | None


class ResolveSharePayload(TypedDict):
    share_scope_map: ShareScopeMap
    scope: str
    pkg_name: str
    version: str
    share_info: Shared | ShareRequest
    resolver: Callable[[], Shared | None]
    load_context: dict[str, Any] | None


class InitContainerShareScopeMapPayload(_Origin):
    share_scope: ShareScope
    options: Options
    scope_name: str
    host_share_scope_map: ShareScopeMap | None
