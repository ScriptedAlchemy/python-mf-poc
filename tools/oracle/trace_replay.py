"""Replay the focused multi-package/scope, replacement and error traces."""

from __future__ import annotations

import logging
import re
from typing import Any

from module_federation import LoadShareExtraOptions, ModuleFederation, Remote, ShareArgs, ShareConfig
from module_federation.runtime.global_state import reset_federation_global_info


def message(error: BaseException) -> str:
    return re.sub(r"^\[ [^\]]+ \]:\s*", "", str(error).split("\n")[0])


def run_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    reset_federation_global_info()
    instances: dict[str, ModuleFederation] = {}
    events: list[dict[str, Any]] = []

    def make_share(owner, package, value):
        def get():
            if value.get("fail"):
                raise RuntimeError(value["fail"])
            return lambda: f"{owner}/{package}@{value['version']}"

        return ShareArgs(version=value["version"], scope=value.get("scope", ["default"]), get=get,
                         share_config=ShareConfig(singleton=value.get("singleton", False), strict_version=value.get("strict", False),
                                                  required_version=value.get("required", "*")))

    def plugin(definition):
        def share(args):
            selected = args["selected_shared"]
            events.append({"kind": "share", "host": definition["name"], "package": args["pkg_name"],
                           "provider": selected.from_ if selected else None, "version": selected.version if selected else None})

        def share_error(args):
            events.append({"kind": "share_error", "host": definition["name"], "package": args["pkg_name"],
                           "error": message(args["error"]) if args.get("error") else None, "recovered": bool(args.get("recovered"))})

        def remote(args):
            events.append({"kind": "remote", "host": definition["name"], "id": args["id"],
                           "error": message(args["error"]) if args.get("error") else None, "recovered": bool(args.get("recovered"))})

        return {"name": "trace", "after_load_share": share, "error_load_share": share_error, "after_load_remote": remote,
                "error_load_remote": lambda args: {"marker": definition["recover"]} if definition.get("recover") else None}

    for definition in scenario["instances"]:
        shared = {package: [make_share(definition["name"], package, value) for value in values]
                  for package, values in definition.get("shared", {}).items()}
        instances[definition["name"]] = ModuleFederation({"name": definition["name"], "share_strategy": definition.get("strategy", "version-first"),
                                                        "shared": shared, "plugins": [plugin(definition)]})

    def wire(link):
        host, remote = instances[link["host"]], instances[link["remote"]]
        name, scope = link.get("name", link["remote"]), link.get("scope", "default")
        url = f"http://oracle/{link['remote']}/remoteEntry.js"

        class Container:
            def init(self, share_scope, init_scope=None, options=None):
                remote.init_options({"name": remote.name, "remotes": []})
                remote.init_share_scope_map(scope, share_scope, getattr(options, "share_scope_map", None) or {})
                remote.initialize_sharing(scope, init_scope=init_scope, strategy=remote.options.share_strategy)

            def get(self, expose):
                if expose == "./broken":
                    raise RuntimeError("expose unavailable")
                return lambda: {"marker": f"{link['remote']}:{expose}"}

        host.register_remotes([Remote(name, url, alias=link.get("alias"), share_scope=scope)], force=link.get("force", False))
        host.init_raw_container(name, url, Container())

    for link in scenario.get("links", []):
        wire(link)

    class Warnings(logging.Handler):
        def __init__(self):
            super().__init__(logging.WARNING)
            self.count = 0

        def emit(self, record):
            self.count += 1

    warnings = Warnings()
    logger = logging.getLogger()
    logger.addHandler(warnings)
    results = []
    try:
        for step in scenario["steps"]:
            before, start = warnings.count, len(events)
            instance = instances.get(step.get("instance"))
            result = {}
            try:
                if step["op"] == "initialize":
                    instance.initialize_sharing(step.get("scope", "default"))
                    result["value"] = None
                elif step["op"] == "loadShare":
                    custom = {}
                    if step.get("scope"):
                        custom["scope"] = [step["scope"]]
                    config = {}
                    if "required" in step:
                        config["required_version"] = step["required"]
                    if "singleton" in step:
                        config["singleton"] = step["singleton"]
                    if config:
                        custom["share_config"] = config
                    factory = instance.load_share(step["package"], LoadShareExtraOptions(custom_share_info=custom) if custom else None)
                    result["value"] = factory() if factory else False
                elif step["op"] == "loadRemote":
                    result["value"] = instance.load_remote(step["id"])["marker"]
                elif step["op"] == "registerShare":
                    instance.register_shared({step["package"]: make_share(step["instance"], step["package"], step["record"])})
                    result["value"] = None
                elif step["op"] == "wire":
                    wire(step)
                    result["value"] = None
                else:
                    raise ValueError(f"Unknown operation {step['op']}")
            except Exception as error:
                result["error"] = message(error)
            result.update(warned=warnings.count > before, events=events[start:])
            results.append(result)
    finally:
        logger.removeHandler(warnings)
    scopes = {
        name: {scope: {package: {version: {"provider": value.from_, "loaded": bool(value.loaded), "consumers": sorted(value.use_in)}
                                for version, value in versions.items()}
                       for package, versions in packages.items()}
               for scope, packages in instance.share_scope_map.items()}
        for name, instance in instances.items()
    }
    return {"id": scenario["id"], "results": results, "scopes": scopes}
