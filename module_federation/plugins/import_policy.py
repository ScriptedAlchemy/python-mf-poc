"""Guard external imports in a container. Remote code still runs with full trust."""

from __future__ import annotations

from typing import TypedDict

from ..runtime.payloads import ResolveImportPayload
from ..runtime.plugin import FederationRuntimePlugin


class ImportPolicyOptions(TypedDict, total=False):
    allow: list[str]
    deny: list[str]


def import_policy(options: ImportPolicyOptions) -> FederationRuntimePlugin:
    """Allow or deny external names by package prefix. A deny match wins."""
    return _ImportPolicy(options)


def _matches(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)


class _ImportPolicy(FederationRuntimePlugin):
    name = "import-policy"

    def __init__(self, options: ImportPolicyOptions) -> None:
        self._allow = tuple(options["allow"]) if "allow" in options else None
        self._deny = tuple(options.get("deny", ()))

    def resolve_import(self, args: ResolveImportPayload) -> None:
        if args["kind"] == "external":
            name = args["name"]
            if _matches(name, self._deny) or (self._allow is not None and not _matches(name, self._allow)):
                raise ImportError(f"{self.name} refused external import {name!r} from {args['importer']!r}", name=name)
