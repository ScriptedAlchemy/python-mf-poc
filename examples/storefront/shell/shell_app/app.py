"""A FastAPI shell that promotes verified remote routers while serving orders."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

import module_federation
from module_federation import FederationRuntimePlugin, Remote
from module_federation.config import load_config

from .orders import OrderStore
from .plugin import StorefrontPlugin

SHELL_DIR = Path(__file__).resolve().parents[1]


class SwapRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    release: str


@dataclass
class Release:
    remote: Remote
    app: FastAPI
    degraded: str | None
    requests: int = 0


class Service:
    """Requests pin a release until the ASGI response, including streaming, finishes."""

    def __init__(self, active: Release, remove: Callable[[Remote], None]) -> None:
        self.active = active
        self.remove = remove

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        release = self.active
        release.requests += 1
        try:
            await release.app(scope, receive, send)
        finally:
            release.requests -= 1
            if release is not self.active and release.requests == 0:
                await run_in_threadpool(self.remove, release.remote)

    async def promote(self, candidate: Release) -> None:
        previous, self.active = self.active, candidate
        if not previous.requests:
            await run_in_threadpool(self.remove, previous.remote)


def create_app(
    remotes: dict[str, str] | None = None,
    releases: dict[str, Remote] | None = None,
    *,
    database: Path,
    plugins: list[FederationRuntimePlugin] | None = None,
) -> FastAPI:
    plugin = StorefrontPlugin()
    allowed_releases = dict(releases or {})
    options = load_config(SHELL_DIR).user_options(remotes=remotes, plugins=[plugin, *(plugins or [])])
    federation = module_federation.create_instance(options)
    orders = OrderStore(database)

    def load(remote: Remote, service: str) -> Release:
        routes = federation.load_remote(f"{remote.name}/routes")
        if not isinstance(getattr(routes, "router", None), APIRouter):
            raise ValueError(f"{service}/routes must export a FastAPI router")
        api = FastAPI(title=service)
        api.state.orders = orders
        api.include_router(routes.router)
        api.openapi()  # Reject invalid route schemas before serving any traffic.
        return Release(remote, api, getattr(routes, "unavailable_reason", None))

    app = FastAPI(title="storefront shell")
    app.state.federation = federation
    app.state.plugin = plugin
    services = {}
    for remote in options.remotes:
        service = Service(load(remote, remote.name), federation.remove_remote)
        services[remote.name] = service
        app.mount(f"/{remote.name}", service)

    @app.get("/")
    async def index() -> dict:
        return {
            "shell": "storefront",
            "remotes": {name: service.active.remote.entry for name, service in services.items()},
            "degraded": {f"{name}/routes": s.active.degraded for name, s in services.items() if s.active.degraded},
        }

    deployment = asyncio.Lock()
    attempts = itertools.count(1)

    @app.post("/admin/remotes")
    async def swap_remote(swap: SwapRequest) -> dict:
        target = allowed_releases.get(swap.release)
        if target is None or target.name not in services:
            raise HTTPException(status_code=404, detail="Unknown remote release")
        async with deployment:
            # Give the candidate its own registration while the live router still owns its imports.
            remote = replace(target, name=f"{target.name}@{next(attempts)}", alias=None)

            def prepare() -> Release:
                try:
                    federation.register_remotes([remote])
                    candidate = load(remote, target.name)
                    if candidate.degraded:
                        raise ValueError(candidate.degraded)
                    return candidate
                except Exception:
                    federation.remove_remote(remote)
                    raise

            try:
                candidate = await run_in_threadpool(prepare)
            except Exception as exc:
                reason = str(exc).partition("\n")[0] or type(exc).__name__
                raise HTTPException(status_code=409, detail=f"Release rejected: {reason}") from exc
            await services[target.name].promote(candidate)
            return {"swapped": target.name, "release": swap.release}

    return app
