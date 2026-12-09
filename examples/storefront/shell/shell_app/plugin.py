"""The shell's runtime plugin: tags and records every federated fetch, and
degrades a remote that cannot be reached instead of failing the shell."""

from __future__ import annotations

from types import ModuleType
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

UNREACHABLE = {"RUNTIME-003", "RUNTIME-008"}


def fallback_routes(request_id: str, reason: str) -> ModuleType:
    router = APIRouter()

    @router.get("")
    @router.get("/{path:path}")
    def unavailable(path: str = "") -> JSONResponse:
        return JSONResponse({"status": "unavailable", "remote": request_id, "reason": reason}, status_code=503)

    module = ModuleType("storefront_fallback")
    module.router = router
    return module


class StorefrontPlugin:
    name = "storefront-shell"

    def __init__(self) -> None:
        self.fetched: list[tuple[str, str]] = []
        self.degraded: dict[str, str] = {}

    def fetch(self, url: str, init: dict[str, Any], remote_info: Any, context: dict[str, Any]) -> None:
        init["headers"]["User-Agent"] = "storefront-shell"
        self.fetched.append((url, context["resource_type"]))
        return None

    def error_load_remote(self, args: dict[str, Any]) -> ModuleType | None:
        error = args["error"]
        if args["lifecycle"] != "on_load" or getattr(error, "code", None) not in UNREACHABLE:
            return None
        reason = str(error).splitlines()[0]
        self.degraded[args["id"]] = reason
        return fallback_routes(args["id"], reason)
