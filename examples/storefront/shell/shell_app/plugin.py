"""The shell's runtime plugin: tags and records every federated fetch, and
degrades a remote that cannot be reached instead of failing the shell."""

from __future__ import annotations

from dataclasses import replace
from types import ModuleType

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from module_federation import FederationRuntimePlugin
from module_federation.runtime.payloads import AfterResolvePayload, ErrorLoadRemotePayload, FetchPayload, ResourceType

UNREACHABLE = {"RUNTIME-003", "RUNTIME-008"}


def fallback_routes(request_id: str, reason: str) -> ModuleType:
    router = APIRouter()

    @router.get("/")
    @router.get("/{path:path}")
    def unavailable(path: str = "") -> JSONResponse:
        return JSONResponse({"status": "unavailable", "remote": request_id, "reason": reason}, status_code=503)

    module = ModuleType("storefront_fallback")
    module.unavailable_reason = reason
    module.router = router
    return module


class StorefrontPlugin(FederationRuntimePlugin):
    name = "storefront-shell"

    def __init__(self) -> None:
        self.fetched: list[tuple[str, ResourceType]] = []

    def after_resolve(self, args: AfterResolvePayload) -> AfterResolvePayload | None:
        # Staging registrations still address the same catalog container as checkout's pinned dependency.
        info = args["remote_info"]
        name, _, attempt = info.name.rpartition("@")
        if attempt.isdecimal():
            return {**args, "remote_info": replace(info, name=name)}
        return None

    def fetch(self, args: FetchPayload) -> None:
        args["init"]["headers"]["User-Agent"] = "storefront-shell"
        self.fetched.append((args["url"], args["resource_context"]["resource_type"]))

    def error_load_remote(self, args: ErrorLoadRemotePayload) -> ModuleType | None:
        error = args["error"]
        if args["lifecycle"] != "on_load" or getattr(error, "code", None) not in UNREACHABLE:
            return None
        reason = str(error).splitlines()[0]
        return fallback_routes(args["id"], reason)
