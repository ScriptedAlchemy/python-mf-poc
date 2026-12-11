"""Port of @module-federation/error-codes and runtime-core utils/logger."""

from __future__ import annotations

import json
import logging
from typing import Any, NoReturn

LOG_CATEGORY = "[ Federation Runtime ]"

RUNTIME_001 = "RUNTIME-001"
RUNTIME_002 = "RUNTIME-002"
RUNTIME_003 = "RUNTIME-003"
RUNTIME_004 = "RUNTIME-004"
RUNTIME_008 = "RUNTIME-008"
RUNTIME_009 = "RUNTIME-009"
RUNTIME_010 = "RUNTIME-010"
RUNTIME_012 = "RUNTIME-012"
RUNTIME_013 = "RUNTIME-013"
RUNTIME_014 = "RUNTIME-014"
RUNTIME_015 = "RUNTIME-015"
RUNTIME_016 = "RUNTIME-016"

RUNTIME_DESC = {
    RUNTIME_001: "Failed to get remoteEntry exports.",
    RUNTIME_002: 'The remote entry interface does not contain "init"',
    RUNTIME_003: "Failed to get manifest.",
    RUNTIME_004: "Failed to locate remote.",
    RUNTIME_008: "Failed to load script resources.",
    RUNTIME_009: (
        "Call init(...) before using module-level helpers, or call methods on "
        "the instance returned by create_instance(...)."
    ),
    RUNTIME_010: (
        "The name option cannot be changed after initialization. If you want to "
        'create a new instance with a different name, please use "createInstance" api.'
    ),
    RUNTIME_012: (
        "The getter for the shared module is not a function. This may be caused by "
        'setting "shared.import: false" without the host providing the corresponding lib.'
    ),
    RUNTIME_013: "The manifest is not a valid Module Federation manifest.",
    RUNTIME_014: "The remote does not expose the requested module.",
    RUNTIME_015: "Remote container initialization failed.",
    RUNTIME_016: "Source archive integrity check failed.",
}

logger = logging.getLogger("module_federation")


class FederationError(Exception):
    """A federation diagnostic with an optional upstream RUNTIME-0xx code."""

    def __init__(self, message: str, code: str | None = None, *, retry_entry: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retry_entry = retry_entry


def _docs_url(code: str) -> str:
    kind = code.split("-")[0].lower()
    return (
        "View the docs to see how to solve: "
        f"https://module-federation.io/guide/troubleshooting/{kind}#{code.lower()}"
    )


def short_error_msg(code: str, args: dict[str, Any] | None = None, original: str | None = None) -> str:
    """Port of getShortErrorMsg. ``None`` args are dropped like JSON.stringify drops undefined."""
    lines = [f"{RUNTIME_DESC[code]} #{code}"]
    if args is not None:
        clean = {k: v for k, v in args.items() if v is not None}
        lines.append("args: " + json.dumps(clean, separators=(",", ":"), ensure_ascii=False, default=str))
    lines.append(_docs_url(code))
    if original:
        lines.append(f"Original Error Message:\n {original}")
    return "\n".join(lines)


def error(msg: str | BaseException) -> NoReturn:
    """JS ``error()``: an Error is rethrown as the same object, a string becomes a FederationError."""
    if isinstance(msg, BaseException):
        raise msg
    raise FederationError(f"{LOG_CATEGORY}: {msg}")


def coded_error(
    code: str, args: dict[str, Any] | None = None, original: str | None = None, *, retry_entry: bool = False
) -> NoReturn:
    raise FederationError(f"{LOG_CATEGORY}: {short_error_msg(code, args, original)}", code, retry_entry=retry_entry)


def assert_(condition: Any, msg: str) -> None:
    if not condition:
        error(msg)


def warn(msg: object) -> None:
    text = str(msg)
    if not text.startswith(LOG_CATEGORY):
        text = f"{LOG_CATEGORY}: {text}"
    logger.warning(text)
