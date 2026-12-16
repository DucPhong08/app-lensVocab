from __future__ import annotations

import ctypes
import gc
from typing import Any

try:
    _malloc_trim = ctypes.CDLL("libc.so.6").malloc_trim
    _malloc_trim.argtypes = [ctypes.c_size_t]
    _malloc_trim.restype = ctypes.c_int
except (AttributeError, OSError):
    _malloc_trim = None


def trim_memory() -> None:
    """Release unreachable Python objects and return free glibc heap pages to the OS."""
    gc.collect()
    if _malloc_trim is not None:
        _malloc_trim(0)


def trim_botocore_session(session: Any) -> None:
    """Drop cached raw botocore JSON service definitions after a client is built."""
    inner = getattr(session, "_session", None)
    get_component = getattr(inner, "get_component", None)
    if not callable(get_component):
        return
    try:
        loader = get_component("data_loader")
    except Exception:
        return
    cache = getattr(loader, "_cache", None)
    if isinstance(cache, dict) and cache:
        cache.clear()
        trim_memory()
