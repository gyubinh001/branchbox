"""Tiny JSON state store for Branchbox.

The store keeps everything Branchbox knows in one JSON document:

    {
      "version": 1,
      "template": {"image": "...", "point": "pnt_...", "boot_disk": "dsk_...", ...},
      "network": "net_...",
      "boxes": {"bx_...": {...}}
    }

Writes are atomic (write to a temp file in the same directory, fsync, rename),
so a crash or a kill in the middle of an operation leaves the previous state
intact rather than half of a document.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any


def _empty() -> dict[str, Any]:
    return {"version": 1, "template": None, "network": None, "boxes": {}}


class Store:
    """A JSON document on disk, with a re-entrant lock around every change."""

    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(path) if path else None
        self.lock = threading.RLock()
        self._data: dict[str, Any] = _empty()
        self._mtime: int | None = None
        if self.path and self.path.exists():
            self._data = self._read(self.path)
            self._mtime = self.path.stat().st_mtime_ns

    def refresh(self) -> None:
        """Re-read the file if another process (another ``bb`` call) changed it."""
        if not self.path:
            return
        with self.lock:
            try:
                mtime = self.path.stat().st_mtime_ns
            except FileNotFoundError:
                return
            if self._mtime != mtime:
                self._data = self._read(self.path)
                self._mtime = mtime

    # -- io -----------------------------------------------------------------
    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:  # a corrupt file must not be silent
            raise RuntimeError(f"state file {path} is unreadable: {error}") from error
        base = _empty()
        base.update(raw)
        return base

    def _flush(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".state-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._data, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
            self._mtime = self.path.stat().st_mtime_ns
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    # -- data ---------------------------------------------------------------
    @property
    def data(self) -> dict[str, Any]:
        return self._data

    def save(self) -> None:
        with self.lock:
            self._flush()

    def get_template(self) -> dict[str, Any] | None:
        return self._data.get("template")

    def set_template(self, template: dict[str, Any] | None) -> None:
        with self.lock:
            self._data["template"] = template
            self._flush()

    def get_network(self) -> str | None:
        return self._data.get("network")

    def set_network(self, network: str | None) -> None:
        with self.lock:
            self._data["network"] = network
            self._flush()

    def boxes(self) -> dict[str, dict[str, Any]]:
        return self._data.setdefault("boxes", {})

    def box(self, box_id: str) -> dict[str, Any] | None:
        return self.boxes().get(box_id)

    def put_box(self, box: dict[str, Any]) -> None:
        with self.lock:
            # Merge with whatever is on disk now, so a write to one box never
            # drops a box another thread or another `bb` process just wrote.
            self.refresh()
            self.boxes()[box["id"]] = box
            self._flush()

    def drop_box(self, box_id: str) -> dict[str, Any] | None:
        with self.lock:
            self.refresh()
            gone = self.boxes().pop(box_id, None)
            if gone is not None:
                self._flush()
            return gone
