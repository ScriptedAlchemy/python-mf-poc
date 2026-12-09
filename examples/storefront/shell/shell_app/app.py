"""The storefront shell: a FastAPI host whose routers come from remotes at runtime."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from pydantic import BaseModel

import module_federation
from module_federation import Remote
from module_federation.config import load_config

from .plugin import StorefrontPlugin

SHELL_DIR = Path(__file__).resolve().parents[1]
MOUNTS = {"/catalog": "catalog/routes", "/checkout": "checkout/routes", "/recommendations": "recommendations/routes"}


class SwapRequest(BaseModel):
    name: str
    entry: str


def mount_remotes(app: FastAPI) -> None:
    """(Re)mounts every remote router; a swapped remote's new code takes effect here."""
    federation = app.state.federation
    app.router.routes[:] = [r for r in app.router.routes if r not in app.state.mounted]
    before = list(app.router.routes)
    for prefix, request in MOUNTS.items():
        app.include_router(federation.load_remote(request).router, prefix=prefix)
    app.state.mounted = [r for r in app.router.routes if r not in before]
    app.openapi_schema = None


def create_app(remotes: dict[str, str] | None = None) -> FastAPI:
    plugin = StorefrontPlugin()
    options = load_config(SHELL_DIR).user_options(remotes=remotes, plugins=[plugin])
    federation = module_federation.create_instance(options)

    app = FastAPI(title="storefront shell")
    app.state.federation = federation
    app.state.plugin = plugin
    app.state.mounted = []

    @app.get("/")
    def index() -> dict:
        return {
            "shell": "storefront",
            "remotes": {r.name: r.entry for r in federation.options.remotes},
            "degraded": plugin.degraded,
        }

    @app.post("/admin/remotes")
    def swap_remote(swap: SwapRequest) -> dict:
        federation.register_remotes([Remote(name=swap.name, entry=swap.entry)], force=True)
        mount_remotes(app)
        return {"swapped": swap.name, "entry": swap.entry}

    mount_remotes(app)
    return app
