"""URL and secret redaction helpers shared by Runner, probes, and installer."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_LINE_BREAK_RE = re.compile(r"[\r\n]")
_URL_END_RE = re.compile(r"[\s'\"<>]")
_SCHEME_PREFIXES: tuple[str, ...] = tuple(
    sorted(
        {
            *(f"https://"[:i] for i in range(1, len("https://"))),
            *(f"http://"[:i] for i in range(1, len("http://"))),
        },
        key=len,
        reverse=True,
    )
)


def _trailing_scheme_prefix_len(text: str) -> int:
    """Return length of the longest proper prefix of `http://` or `https://` at end of `text`."""
    for prefix in _SCHEME_PREFIXES:
        if text.endswith(prefix):
            return len(prefix)
    return 0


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
    """Incrementally sanitizes streaming text with strictly bounded pending memory.

    Flushes on `\\n` or `\\r`, guarantees forward progress when no delimiter is
    present, and retains redaction state across chunk boundaries for overlong
    URLs so trailing query/token fragments can never leak into logs or tails.
    """

    def __init__(self, max_pending_chars: int = 16384) -> None:
        self._max_pending_chars = max(1024, max_pending_chars)
        self._pending = ""
        self._in_redacted_url = False

    @property
    def pending_size(self) -> int:
        return len(self._pending)

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ""
        self._pending += chunk
        emitted: list[str] = []

        while self._pending:
            # If we are inside an already-redacted overlong URL, discard until its delimiter.
            if self._in_redacted_url:
                end_match = _URL_END_RE.search(self._pending)
                if end_match is None:
                    self._pending = ""
                    break
                # Keep the delimiter and anything after it for normal processing.
                self._pending = self._pending[end_match.start() :]
                self._in_redacted_url = False
                continue

            # Emit everything up to and including the last newline / carriage return.
            last_break = -1
            for match in _LINE_BREAK_RE.finditer(self._pending):
                last_break = match.start()
            if last_break != -1:
                complete = self._pending[: last_break + 1]
                self._pending = self._pending[last_break + 1 :]
                emitted.append(sanitize_text(complete))
                continue

            if len(self._pending) <= self._max_pending_chars:
                break

            # Guarantee strictly positive progress: ignore cut == 0 (e.g., leading space).
            cut = self._pending.rfind(" ", 0, self._max_pending_chars)
            if cut <= 0:
                cut = self._max_pending_chars
                last_http = max(
                    self._pending.rfind("https://", 0, cut),
                    self._pending.rfind("http://", 0, cut),
                )
                if last_http > 0:
                    cut = last_http
                elif last_http == 0:
                    end_match = _URL_END_RE.search(self._pending)
                    if end_match is not None:
                        # Complete overlong URL is present in this buffer: redact only the
                        # URL span and immediately reprocess the delimiter and suffix.
                        emitted.append(sanitize_url(self._pending[: end_match.start()]))
                        self._pending = self._pending[end_match.start() :]
                        continue
                    # Delimiter has not arrived yet: emit redacted base URL and discard
                    # subsequent chunks until a URL delimiter is seen.
                    sanitized = sanitize_url(self._pending[:cut])
                    if "?" in self._pending[:cut] or "#" in self._pending[:cut]:
                        emitted.append(sanitized + "[REDACTED]")
                    else:
                        emitted.append(sanitized)
                    self._pending = ""
                    self._in_redacted_url = True
                    continue
                else:
                    # Keep any partial `http://` or `https://` scheme prefix across the cut.
                    scheme_len = _trailing_scheme_prefix_len(self._pending[:cut])
                    if 0 < scheme_len < cut:
                        cut -= scheme_len

            # Even when splitting on space, never cut right inside an open URL token
            # that started before `cut`.
            if cut > 0:
                last_http = max(
                    self._pending.rfind("https://", 0, cut),
                    self._pending.rfind("http://", 0, cut),
                )
                if last_http != -1 and _URL_END_RE.search(self._pending, last_http, cut) is None:
                    if last_http > 0:
                        cut = last_http
                    else:
                        end_match = _URL_END_RE.search(self._pending)
                        if end_match is not None:
                            emitted.append(sanitize_url(self._pending[: end_match.start()]))
                            self._pending = self._pending[end_match.start() :]
                            continue
                        sanitized = sanitize_url(self._pending[: self._max_pending_chars])
                        if "?" in self._pending[: self._max_pending_chars] or "#" in self._pending[: self._max_pending_chars]:
                            emitted.append(sanitized + "[REDACTED]")
                        else:
                            emitted.append(sanitized)
                        self._pending = ""
                        self._in_redacted_url = True
                        continue

            prefix = self._pending[:cut]
            self._pending = self._pending[cut:]
            emitted.append(sanitize_text(prefix))

        return "".join(emitted)

    def flush(self) -> str:
        if self._in_redacted_url:
            self._in_redacted_url = False
            self._pending = ""
            return ""
        if not self._pending:
            return ""
        out = sanitize_text(self._pending)
        self._pending = ""
        return out
