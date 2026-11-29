"""Short-lived, attachment-scoped bearer tokens held only in this process."""

import hashlib
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

TTL_SECONDS = 600
MAX_TOKENS = 1000


@dataclass(frozen=True)
class DownloadGrant:
    message_id: str
    attachment_id: int
    expires_monotonic: float


class DownloadTokens:
    def __init__(self) -> None:
        self._tokens: dict[bytes, DownloadGrant] = {}
        self._lock = threading.Lock()

    def issue(self, message_id: str, attachment_id: int) -> tuple[str, datetime]:
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            self._tokens = {k: v for k, v in self._tokens.items() if v.expires_monotonic > now}
            if len(self._tokens) >= MAX_TOKENS:
                raise RuntimeError("too many active download links")
            self._tokens[hashlib.sha256(token.encode()).digest()] = DownloadGrant(
                message_id, attachment_id, now + TTL_SECONDS
            )
        return token, datetime.now(UTC) + timedelta(seconds=TTL_SECONDS)

    def resolve(self, token: str) -> DownloadGrant | None:
        if not token.isascii() or len(token) != 43:
            return None
        with self._lock:
            key = hashlib.sha256(token.encode()).digest()
            grant = self._tokens.get(key)
            if grant is not None and grant.expires_monotonic <= time.monotonic():
                del self._tokens[key]
                return None
            return grant


class RedactDownloadAccess(logging.Filter):
    """Do not write bearer URLs to uvicorn's access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/download/" not in record.getMessage()


download_tokens = DownloadTokens()
