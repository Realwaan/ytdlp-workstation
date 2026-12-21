"""
Native Rust extension (`ytdlp_rust_core`) runtime bridge and fallback controller.

Provides zero-cost detection of the compiled PyO3 extension module and allows
toggling or forcing pure-Python fallback via `set_rust_enabled(False)`,
`YTDLP_WS_DISABLE_RUST=1`, or `force_python_fallback()` for deterministic
parity testing and benchmarking.
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from typing import Any, Iterator, List, Optional

__all__ = [
    "HAS_RUST_CORE",
    "RUST_CORE_VERSION",
    "rust_core",
    "is_rust_enabled",
    "set_rust_enabled",
    "sync_from_config",
    "get_rust_capabilities",
    "force_python_fallback",
]

try:
    import ytdlp_rust_core as _rust_core  # type: ignore[import-not-found]
    HAS_RUST_CORE: bool = True
    RUST_CORE_VERSION: Optional[str] = getattr(_rust_core, "__version__", "0.3.0")
    rust_core: Optional[Any] = _rust_core
except ImportError:
    HAS_RUST_CORE = False
    RUST_CORE_VERSION = None
    rust_core = None

_ENV_DISABLED: bool = os.environ.get("YTDLP_WS_DISABLE_RUST", "").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
_STATE_LOCK = threading.Lock()
_FORCE_PYTHON: bool = _ENV_DISABLED
_CONTEXT_FALLBACK_DEPTH: int = 0


def is_rust_enabled() -> bool:
    """Return True when `ytdlp_rust_core` is compiled, importable, and not disabled."""
    return HAS_RUST_CORE and not _FORCE_PYTHON and _CONTEXT_FALLBACK_DEPTH == 0


def set_rust_enabled(enabled: bool) -> bool:
    """Enable or disable Rust acceleration at runtime. Returns the new active state."""
    global _FORCE_PYTHON
    with _STATE_LOCK:
        _FORCE_PYTHON = not bool(enabled)
    return is_rust_enabled()


def sync_from_config(enabled: bool) -> bool:
    """Apply persisted `use_rust_core` config unless overridden by env var or fallback context."""
    global _FORCE_PYTHON
    with _STATE_LOCK:
        if not _ENV_DISABLED and _CONTEXT_FALLBACK_DEPTH == 0:
            _FORCE_PYTHON = not bool(enabled)
    return is_rust_enabled()


def get_rust_capabilities() -> List[str]:
    """Return the list of compiled Rust acceleration subsystems."""
    if HAS_RUST_CORE and rust_core is not None and hasattr(rust_core, "capabilities"):
        try:
            return list(rust_core.capabilities())
        except Exception:
            return []
    return []


@contextmanager
def force_python_fallback() -> Iterator[None]:
    """Context manager that temporarily disables Rust acceleration (for tests & benchmarks)."""
    global _CONTEXT_FALLBACK_DEPTH
    with _STATE_LOCK:
        _CONTEXT_FALLBACK_DEPTH += 1
    try:
        yield
    finally:
        with _STATE_LOCK:
            _CONTEXT_FALLBACK_DEPTH = max(0, _CONTEXT_FALLBACK_DEPTH - 1)
