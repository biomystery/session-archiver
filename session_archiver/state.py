"""Small JSON state files (atomic writes) for incremental backup / sync."""
from __future__ import annotations

import json
from pathlib import Path

from .util import atomic_write_bytes


class JsonState:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {}
        if path.exists():
            try:
                self.data = json.loads(path.read_text())
            except json.JSONDecodeError:
                self.data = {}
        self._orig = json.dumps(self.data, sort_keys=True)

    def get(self, k, default=None):
        return self.data.get(k, default)

    def __setitem__(self, k, v):
        self.data[k] = v

    def __contains__(self, k):
        return k in self.data

    def pop(self, k, default=None):
        return self.data.pop(k, default)

    def save(self) -> bool:
        cur = json.dumps(self.data, sort_keys=True)
        if cur == self._orig:
            return False
        atomic_write_bytes(self.path, json.dumps(self.data, sort_keys=True, indent=0).encode())
        self._orig = cur
        return True
