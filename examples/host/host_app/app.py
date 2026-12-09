"""Host app: config + Federation.load / get / shared only."""

from __future__ import annotations

from pathlib import Path

from module_federation import Federation

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    fed = Federation.load(ROOT / "pyproject.toml")
    host_math = fed.shared("mathutil")
    print(f"[host] init ok; shared mathutil INSTANCE_ID={host_math.INSTANCE_ID} id={id(host_math)}", flush=True)

    widget = fed.get("remote_app", "remote.widget")
    print("[host] get(remote_app, remote.widget) ok", flush=True)
    rendered = widget.render()
    print(f"[host] widget.render() => {rendered!r}", flush=True)

    remote_id = widget.mathutil_instance_id()
    remote_oid = widget.mathutil_object_id()
    print(f"[remote via widget] mathutil INSTANCE_ID={remote_id} id={remote_oid}", flush=True)

    dedup = host_math.INSTANCE_ID == remote_id and id(host_math) == remote_oid
    print(f"[proof] shared mathutil deduped to ONE instance: {dedup}", flush=True)
    if not dedup:
        raise SystemExit("dedup failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
