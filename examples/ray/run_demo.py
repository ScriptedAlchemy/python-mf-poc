"""Roll out a scoring remote to Ray actors pinned to two distinct nodes."""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from urllib.parse import urlsplit

import msgpack
import ray
from ray.util.scheduling_strategies import NodeAffinitySchedulingStrategy

from module_federation import Remote, create_instance
from module_federation.build import build_project
from module_federation.server import serve_in_thread

HERE = Path(__file__).resolve().parent
# Each actor scores one region. Order line counts determine the work in its picking queue.
PARTITIONS = (
    ({"site": "RNO", "pickers": 2, "lines": [2, 6, 3, 1, 4]},
     {"site": "SLC", "pickers": 3, "lines": [1, 1, 4]},
     {"site": "PDX", "pickers": 2, "lines": []}),
    ({"site": "ATL", "pickers": 3, "lines": [5, 2, 4, 1]},
     {"site": "CLT", "pickers": 1, "lines": [2, 3]},
     {"site": "BNA", "pickers": 2, "lines": [4, 4, 1, 2]}),
)
V1 = (("1.0.0", {"RNO": 21, "SLC": 9, "PDX": 5}), ("1.0.0", {"ATL": 13, "CLT": 15, "BNA": 16}))
V2 = (("2.0.0", {"RNO": 36, "SLC": 16, "PDX": 7}), ("2.0.0", {"ATL": 21, "CLT": 19, "BNA": 21}))


class Batch(NamedTuple):
    actor_id: str | None
    node_id: str
    batches_processed: int
    version: str
    estimates: dict[str, int]
    planning_version: str
    wave_library_version: str
    decoder_version: str


@ray.remote(num_cpus=1, max_restarts=0)
class ScoringWorker:
    def __init__(self, manifest_url: str) -> None:
        self.federation = create_instance({
            "name": "scoring-worker",
            "remotes": [Remote("scoring", manifest_url)],
        })
        self.model = self.federation.load_remote("scoring/model")
        self.batches_processed = 0

    def promote(self, manifest_url: str) -> None:
        self.federation.register_remotes([Remote("scoring", manifest_url)], force=True)
        self.model = self.federation.load_remote("scoring/model")

    def score(self, payload: bytes) -> Batch:
        estimates = self.model.estimate_batch(payload)
        planning = self.model.planning
        assert planning.umsgpack.__name__.startswith("__mf__.")
        assert planning.more_itertools.__name__.startswith("__mf__.")
        self.batches_processed += 1
        context = ray.get_runtime_context()
        return Batch(context.get_actor_id(), context.get_node_id(), self.batches_processed,
                     self.model.VERSION, estimates, planning.VERSION, planning.more_itertools.__version__,
                     planning.umsgpack.__version__)


def score_phase(label, workers, expected, batch_number, node_ids, actor_ids=None):
    batches = ray.get([
        worker.score.remote(msgpack.packb(partition, use_bin_type=True))
        for worker, partition in zip(workers, PARTITIONS, strict=True)
    ], timeout=60)
    for batch in batches:
        print(f"{label}: node={batch.node_id} actor={batch.actor_id} batch={batch.batches_processed} "
              f"scoring={batch.version} warehouse={batch.planning_version} more-itertools={batch.wave_library_version} u-msgpack-python={batch.decoder_version} "
              f"eta_minutes={batch.estimates}", flush=True)

    assert tuple((batch.version, batch.estimates) for batch in batches) == expected, batches
    assert all((batch.planning_version, batch.wave_library_version, batch.decoder_version) ==
               ("1.0.0", "10.8.0", "2.8.0") for batch in batches)
    assert tuple(batch.node_id for batch in batches) == node_ids, batches
    assert all(batch.batches_processed == batch_number for batch in batches), batches
    current_actor_ids = tuple(batch.actor_id for batch in batches)
    assert all(current_actor_ids) and len(set(current_actor_ids)) == 2, batches
    if actor_ids is not None:
        assert current_actor_ids == actor_ids, batches
    return current_actor_ids


def run(address: str, v1_url: str, v2_url: str) -> None:
    ray.init(address=address)
    workers = []
    try:
        node_ids = tuple(sorted(
            node["NodeID"] for node in ray.nodes() if node["Alive"] and node["Resources"].get("CPU", 0) >= 1
        )[:2])
        if len(set(node_ids)) != 2:
            raise RuntimeError("The example needs two live Ray nodes with at least one CPU each")
        for node_id in node_ids:
            workers.append(ScoringWorker.options(
                scheduling_strategy=NodeAffinitySchedulingStrategy(node_id=node_id, soft=False)
            ).remote(v1_url))

        actor_ids = score_phase("baseline", workers, V1, 1, node_ids)
        ray.get(workers[0].promote.remote(v2_url), timeout=60)
        score_phase("canary", workers, (V2[0], V1[1]), 2, node_ids, actor_ids)
        ray.get(workers[1].promote.remote(v2_url), timeout=60)
        score_phase("promoted", workers, V2, 3, node_ids, actor_ids)
    finally:
        try:
            for worker in workers:
                ray.kill(worker)
        finally:
            ray.shutdown()


@contextmanager
def local_cluster(directory: Path):
    from ray.cluster_utils import Cluster

    # Cluster writes its discovery file under RAY_TMPDIR and uses the supplied auth token.
    env = {"RAY_TMPDIR": str(directory), "RAY_AUTH_TOKEN": secrets.token_hex(32)}
    previous = {key: os.environ.get(key) for key in env}
    os.environ.update(env)
    cluster = Cluster()
    try:
        # Ray canonicalizes loopback bootstrap addresses to the host's node IP.
        # Let both nodes choose that same address so the driver can reach GCS.
        cluster.add_node(num_cpus=1, include_dashboard=False)
        cluster.add_node(num_cpus=1)
        yield cluster.address
    finally:
        try:
            cluster.shutdown()
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def run_local() -> None:
    # Ray's Unix-domain sockets need a short pathname, including on macOS.
    with TemporaryDirectory(prefix="mf-ray-", dir="/tmp" if sys.platform == "darwin" else None) as tmp, ExitStack() as resources:
        directory = Path(tmp)
        address = resources.enter_context(local_cluster(directory))
        artifacts = directory / "artifacts"
        for release in ("warehouse", "scoring_v1", "scoring_v2"):
            build_project(HERE / release, artifacts / release)
        server, base = serve_in_thread(artifacts)
        resources.callback(server.server_close)
        resources.callback(server.shutdown)
        run(address, f"{base}scoring_v1/mf-manifest.json", f"{base}scoring_v2/mf-manifest.json")


def http_url(value: str) -> str:
    url = urlsplit(value)
    if url.scheme not in {"http", "https"} or not url.hostname:
        raise argparse.ArgumentTypeError("expected an HTTP(S) manifest URL reachable by the Ray nodes")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", help="existing Ray cluster address, such as 'auto' from the head node")
    parser.add_argument("--v1-url", type=http_url, help="scoring 1.0.0 manifest URL")
    parser.add_argument("--v2-url", type=http_url, help="scoring 2.0.0 manifest URL")
    args = parser.parse_args()
    if args.address and args.v1_url and args.v2_url:
        run(args.address, args.v1_url, args.v2_url)
    elif args.address or args.v1_url or args.v2_url:
        parser.error("pass --address, --v1-url and --v2-url together for an existing cluster")
    else:
        run_local()


if __name__ == "__main__":
    main()
