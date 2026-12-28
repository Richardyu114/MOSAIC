"""URL and secret redaction helpers shared by Runner, probes, and installer."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_LINE_BREAK_RE = re.compile(r"[\r\n]")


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
    """Incrementally sanitizes streaming text with bounded pending memory.

    Flushes on `\\n` or `\\r`, and caps the unfinished line buffer at
    `max_pending_chars` so multi-megabyte no-newline output cannot grow memory
    without bound while still keeping URLs intact across chunk boundaries.
    """

    def __init__(self, max_pending_chars: int = 16384) -> None:
        self._max_pending_chars = max(1024, max_pending_chars)
        self._pending = ""

    @property
    def pending_size(self) -> int:
        return len(self._pending)

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._pending += chunk
        emitted: list[str] = []

        # Emit everything up to and including the last newline / carriage return.
        last_break = -1
        for match in _LINE_BREAK_RE.finditer(self._pending):
            last_break = match.start()
        if last_break != -1:
            complete = self._pending[: last_break + 1]
            self._pending = self._pending[last_break + 1 :]
            emitted.append(sanitize_text(complete))

        # Bound any very long unfinished token/line while avoiding splitting an active URL.
        if len(self._pending) > self._max_pending_chars:
            cut = self._pending.rfind(" ", 0, self._max_pending_chars)
            if cut == -1:
                cut = self._max_pending_chars
                # If an open URL starts in the trailing window, keep it together unless huge.
                last_http = max(
                    self._pending.rfind("https://", 0, cut),
                    self._pending.rfind("http://", 0, cut),
                )
                if last_http > 0:
                    cut = last_http
                elif last_http == 0:
                    # Single gigantic unbroken URL token: sanitize what we have so far
                    # without leaking query/userinfo by redacting from '?' onward.
                    q_idx = self._pending.find("?")
                    if q_idx != -1:
                        emitted.append(sanitize_url(self._pending[:cut]))
                        self._pending = "[REDACTED]"
                        return "".join(emitted)
                    cut = self._max_pending_chars
            prefix = self._pending[:cut]
            self._pending = self._pending[cut:]
            emitted.append(sanitize_text(prefix))

        return "".join(emitted)

    def flush(self) -> str:
        if not self._pending:
            return ""
        out = sanitize_text(self._pending)
        self._pending = ""
        return out
