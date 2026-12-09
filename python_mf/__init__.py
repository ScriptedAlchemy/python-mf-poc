"""Python Module Federation — minimal container protocol (init/get + shared scope)."""

__version__ = "0.1.0"

from .container import RemoteContainer
from .host import load_remote, run_host_demo
from .share_scope import create_share_scope

__all__ = [
    "RemoteContainer",
    "create_share_scope",
    "load_remote",
    "run_host_demo",
    "__version__",
]
