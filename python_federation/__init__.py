"""python-federation — Module Federation container protocol for Python."""

__version__ = "0.2.0"

from .container import RemoteContainer
from .runtime import Federation
from .share_scope import create_share_scope

__all__ = [
    "Federation",
    "RemoteContainer",
    "create_share_scope",
    "__version__",
]
