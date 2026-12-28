"""URL and secret redaction helpers shared by Runner, probes, and installer."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

_URL_RE = re.compile(r"https?://[^\s'\"<>]+")


def sanitize_url(url: str) -> str:
    """Strip userinfo, query string, and fragment from a URL before recording/export."""
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return url
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def sanitize_text(text: str) -> str:
    """Redact credentials and query strings inside any URL embedded in `text`."""
    return _URL_RE.sub(lambda m: sanitize_url(m.group(0)), text)


def sanitize_tail(text: str, limit: int = 2000) -> str:
    """Sanitize the full diagnostic stream before truncating to the last `limit` chars."""
    if limit <= 0:
        return ""
    return sanitize_text(text)[-limit:]


class LineBufferSanitizer:
    """Incrementally sanitizes streaming text without splitting URLs across chunk boundaries.

    Buffers the trailing incomplete line until a newline arrives or `flush()` is
    called at EOF, so a URL spanning two read chunks is always sanitized as a unit.
    """

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._pending += chunk
        last_nl = self._pending.rfind("\n")
        if last_nl == -1:
            return ""
        complete = self._pending[: last_nl + 1]
        self._pending = self._pending[last_nl + 1 :]
        return sanitize_text(complete)

    def flush(self) -> str:
        if not self._pending:
            return ""
        out = sanitize_text(self._pending)
        self._pending = ""
        return out
