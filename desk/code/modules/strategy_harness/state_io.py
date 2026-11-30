"""Atomic state.json write + restore cascade.

Per doctrine DATABASE.md §3 + §7.B:
  - Write to tmp file in same dir → fsync → os.replace (atomic on Windows + POSIX)
  - Keep state.prev.json as last-known-good fallback
  - Restore cascade: state.json → state.prev.json → None (caller's rebuild path)

Soft size warning at 100KB per state.json (doctrine threshold).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

STATE_SIZE_SOFT_WARN_BYTES = 100 * 1024  # 100 KB


def save_state_atomic(state: dict[str, Any], state_path: Path) -> None:
    """Write state dict to `state_path` atomically.

    Sequence:
      1. Serialize state → JSON bytes
      2. Write to NamedTemporaryFile in same dir
      3. Rename current state.json → state.prev.json (if exists)
      4. os.replace(tmp, state.json) — atomic
    """
    state_path = Path(state_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)

    payload = json.dumps(state, indent=2, default=str).encode("utf-8")
    if len(payload) > STATE_SIZE_SOFT_WARN_BYTES:
        _log.warning(
            "state.json size %d bytes > soft warn threshold %d for %s",
            len(payload),
            STATE_SIZE_SOFT_WARN_BYTES,
            state_path,
        )

    # Write tmp in same dir so os.replace is on same filesystem
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".state.", suffix=".tmp", dir=str(state_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, "wb") as f:
            f.write(payload)
            f.flush()
            # fsync not supported on all FS (network drives etc) — non-fatal
            with contextlib.suppress(OSError):
                os.fsync(f.fileno())

        # Rotate current → prev
        prev_path = state_path.with_name(state_path.stem + ".prev.json")
        if state_path.exists():
            # shutil.copy2 (not move) so we don't lose state.json if rotate fails
            shutil.copy2(state_path, prev_path)

        # Atomic publish of new state
        os.replace(tmp_path, state_path)
        tmp_path = None  # success — don't unlink in finally
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def load_state_with_fallback(state_path: Path) -> dict[str, Any] | None:
    """Restore cascade.

    Returns the state dict from whichever source succeeded, or None if
    both files are missing/corrupt. Caller decides what to do with None
    (boot fresh, rebuild from journals.db, halt, etc.).
    """
    state_path = Path(state_path)
    prev_path = state_path.with_name(state_path.stem + ".prev.json")

    state = _try_read_json(state_path)
    if state is not None:
        return state

    # debug, not warning: a fresh instance has no state.json yet (normal). A genuinely
    # CORRUPT file is already logged at warning level by _try_read_json.
    _log.debug("state.json absent/unreadable at %s, trying prev", state_path)
    state = _try_read_json(prev_path)
    if state is not None:
        return state

    _log.debug("no usable state at %s (fresh instance or first boot)", prev_path)
    return None


def _try_read_json(p: Path) -> dict[str, Any] | None:
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        _log.warning("Cannot read %s: %s", p, e)
        return None
    if not isinstance(data, dict):
        _log.warning("State file %s is not a JSON object: %s", p, type(data).__name__)
        return None
    return data
