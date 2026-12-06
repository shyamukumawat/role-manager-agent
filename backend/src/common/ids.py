"""UUIDv7 generation (time-ordered UUIDs). Python 3.12 has no uuid.uuid7, so we build it."""

import os
import threading
import time
import uuid

_lock = threading.Lock()
_last_ms = 0
_counter = 0


def uuid7() -> uuid.UUID:
    """Return a monotonic UUIDv7: 48-bit unix-ms timestamp, then a 12-bit counter, then random."""
    global _last_ms, _counter
    with _lock:
        ms = time.time_ns() // 1_000_000
        if ms <= _last_ms:
            ms = _last_ms
            _counter += 1
            if _counter > 0xFFF:  # counter overflow: move to the next millisecond
                ms += 1
                _counter = 0
        else:
            _counter = int.from_bytes(os.urandom(2), "big") & 0x3FF  # random start, room to grow
        _last_ms = ms
        rand_b = int.from_bytes(os.urandom(8), "big") & ((1 << 62) - 1)
        value = (
            (ms & ((1 << 48) - 1)) << 80
            | 0x7 << 76
            | (_counter & 0xFFF) << 64
            | 0b10 << 62
            | rand_b
        )
    return uuid.UUID(int=value)
