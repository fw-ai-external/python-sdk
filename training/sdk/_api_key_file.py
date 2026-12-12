"""A Fireworks API key that its host renews in place.

Some hosts issue short-lived keys and rewrite a mounted file with the new key
before the old one expires, naming the file in ``FIREWORKS_API_KEY_FILE``. A
client that copies the key once stops working after the first renewal.

``RenewedApiKey.resolve`` decides, once per client, whether a key came from
that file: the key is the file's current content, or the process's
``FIREWORKS_API_KEY`` (set from the file at start). Only then does
``current()`` reread the file, on every call. Any other key, including one
passed explicitly that the file never held, stays static.
"""

from __future__ import annotations

import os
import logging
import threading

logger = logging.getLogger(__name__)

API_KEY_FILE_ENV = "FIREWORKS_API_KEY_FILE"


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


class RenewedApiKey:
    """An API key, reread from ``FIREWORKS_API_KEY_FILE`` on each use when it came from there."""

    def __init__(self, key: str, path: str | None = None) -> None:
        self._key = key
        self._path = path
        self._failing = False
        self._lock = threading.Lock()

    @classmethod
    def resolve(cls, key: str) -> RenewedApiKey:
        path = os.environ.get(API_KEY_FILE_ENV, "")
        # A JWT is a credential of its own, not the file's key.
        if not path or not key or key.startswith("eyJ"):
            return cls(key)
        if key in {os.environ.get("FIREWORKS_API_KEY"), _read(path)}:
            return cls(key, path)
        return cls(key)

    @property
    def renews(self) -> bool:
        return self._path is not None

    def current(self) -> str:
        """The key to send now. On a failed or empty read, the last key: the old one stays valid for a while."""
        if self._path is None:
            return self._key
        # A few bytes from a local file: cheaper than a thread hop, even on an event loop.
        key = _read(self._path)
        with self._lock:
            if not key:
                if not self._failing:
                    logger.warning("Cannot read %s; sending the last Fireworks API key", API_KEY_FILE_ENV)
                    self._failing = True
                return self._key
            self._failing = False
            if key != self._key:
                logger.info("%s holds a renewed Fireworks API key; using it", API_KEY_FILE_ENV)
                self._key = key
            return key
