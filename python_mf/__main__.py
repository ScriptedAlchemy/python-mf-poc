"""python -m python_mf host|remote ..."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in {"-h", "--help"}:
        print("usage: python -m python_mf {host|remote} [options]", file=sys.stderr)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "host":
        from .host import main as host_main

        return host_main(rest)
    if cmd == "remote":
        from .remote_server import main as remote_main

        return remote_main(rest)
    print(f"unknown command {cmd!r}; use host or remote", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
