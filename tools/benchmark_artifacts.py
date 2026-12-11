"""Measure verified artifact loading over loopback HTTP; print reproducible JSON.

Run from an installed checkout, for example:
    python tools/benchmark_artifacts.py --remotes 1 10 50 --repeats 3

Artificial latency is optional and reported explicitly. Timings include share
negotiation and the selected provider's first import, but exclude fixture builds.
The warm case starts a new host/import scope with only verified bytes retained.
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
from collections import Counter
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import perf_counter, sleep

from module_federation import ArtifactCache, Remote, ShareArgs, create_instance, manifest_plugin
from module_federation.build import _write_archive
from module_federation.container import Manifest, ManifestShared, OwnedModule
from module_federation.runtime.global_state import reset_federation_global_info


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remotes", type=int, nargs="+", default=[1, 10, 50])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--payload-kib", type=int, default=64)
    parser.add_argument("--latency-ms", type=float, default=0)
    parser.add_argument("--parallel", type=int, default=4)
    args = parser.parse_args()
    if min(*args.remotes, args.repeats, args.payload_kib, args.parallel) < 1 or args.latency_ms < 0:
        parser.error("counts and sizes must be positive; latency must be non-negative")
    counts: Counter[str] = Counter()
    lock = Lock()

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            path = Path(self.translate_path(self.path))
            with lock:
                counts["archive_requests" if path.suffix == ".zip" else "manifest_requests"] += 1
                counts["bytes"] += path.stat().st_size if path.is_file() else 0
            if args.latency_ms:
                sleep(args.latency_ms / 1000)
            super().do_GET()

    rows = []
    with TemporaryDirectory(prefix="federation-bench-") as temporary:
        root = Path(temporary)
        for index in range(max(args.remotes)):
            project = root / f"remote{index}"
            project.mkdir()
            output = project / "dist"
            output.mkdir()
            contents = f"version = {index + 1}\n#" + "x" * (args.payload_kib * 1024) + "\n"
            archive = _write_archive(output, f"remote{index}", {"dependency.py": contents.encode()})
            manifest = Manifest(
                f"remote{index}", f"remote{index}", "1.0.0", "version-first", "default",
                {"./api": "dependency"}, [ManifestShared("dependency", f"{index + 1}.0.0", "bundled")], [],
                archive, {"dependency": OwnedModule("dependency", "dependency.py", False)},
            )
            (output / "mf-manifest.json").write_text(json.dumps(manifest.to_json()), encoding="utf-8")
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=root))
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.025}, daemon=True)
        thread.start()
        try:
            for count in args.remotes:
                observed: dict[str, list[dict[str, int | float]]] = {}
                for _ in range(args.repeats):
                    cache = ArtifactCache(max(64 * 1024 * 1024, count * args.payload_kib * 2048))
                    for mode in ("eager-cold", "lazy-cold", "prefetch-cold", "lazy-warm"):
                        reset_federation_global_info()
                        with lock:
                            counts.clear()
                        loader = manifest_plugin(
                            lazy_archives=mode != "eager-cold",
                            artifact_cache=cache if mode in ("prefetch-cold", "lazy-warm") else None,
                            max_parallel_fetches=args.parallel,
                        )
                        host = create_instance({
                            "name": "benchmark",
                            "remotes": [Remote(f"remote{i}", f"http://127.0.0.1:{server.server_port}/remote{i}/dist/mf-manifest.json") for i in range(count)],
                            "shared": {"dependency": ShareArgs(version="0.0.0", get=lambda: lambda: None, share_config={"required_version": False})},
                            "plugins": [loader],
                        })
                        started = perf_counter()
                        if mode == "prefetch-cold":
                            loader.prefetch(host)
                        assert host.load_share("dependency")().version == count
                        elapsed = (perf_counter() - started) * 1000
                        with lock:
                            result = {"ms": elapsed, **dict(counts)}
                        result["cache_bytes"] = cache.snapshot()["bytes"] if loader.policy.cache else 0
                        observed.setdefault(mode, []).append(result)
                for mode, samples in observed.items():
                    rows.append({
                        "remotes": count, "mode": mode, "median_ms": round(median(row["ms"] for row in samples), 3),
                        "archive_requests": samples[-1].get("archive_requests", 0),
                        "manifest_requests": samples[-1].get("manifest_requests", 0),
                        "bytes": samples[-1]["bytes"], "cache_bytes": samples[-1]["cache_bytes"],
                        "samples_ms": [round(row["ms"], 3) for row in samples],
                    })
        finally:
            reset_federation_global_info()
            server.shutdown()
            server.server_close()
            thread.join()
    print(json.dumps({"python": sys.version.split()[0], "platform": platform.platform(), "parameters": vars(args), "results": rows}, indent=2))


if __name__ == "__main__":
    main()
