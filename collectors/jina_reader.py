"""Shared Jina Reader transport for public web sources."""

from __future__ import annotations

import re

import requests

import config
from collectors.retry import fetch_with_retry


class JinaReaderError(ValueError):
    """Jina returned a successful HTTP response that is not usable content."""


def _reader_url(source_url: str) -> str:
    return f"{config.JINA_READER_BASE_URL.rstrip('/')}/{source_url}"


def _validate_markdown(text: str, source_url: str) -> str:
    stripped = text.strip()
    if not stripped:
        raise JinaReaderError("jina_empty_response")
    lowered = stripped.casefold()
    challenge_markers = (
        "title: just a moment",
        "requiring captcha",
        "captcha challenge",
        "access denied",
        "cf-chl-",
    )
    if any(marker in lowered for marker in challenge_markers):
        raise JinaReaderError("jina_challenge_response")
    if len(stripped.encode("utf-8")) > config.JINA_READER_MAX_BODY_BYTES:
        raise JinaReaderError("jina_response_oversize")
    if "markdown content:" not in lowered:
        raise JinaReaderError(
            f"jina_missing_markdown_envelope:{source_url}"
        )
    return stripped


def fetch_jina_markdown(
    source_url: str,
    *,
    timeout: float,
    label: str,
) -> str:
    """Fetch one public URL as Jina markdown with bounded transient retry."""

    def attempt() -> str:
        session = requests.Session()
        session.headers.update({
            "Accept": "text/markdown",
            "X-No-Cache": "true",
            "X-Respond-With": "markdown",
            "Connection": "close",
        })
        response = None
        try:
            response = session.get(
                _reader_url(source_url), timeout=timeout, stream=True
            )
            if response.status_code != 200:
                raise requests.HTTPError(
                    f"Jina Reader returned status {response.status_code}"
                )
            cap = int(config.JINA_READER_MAX_BODY_BYTES)
            headers = getattr(response, "headers", {}) or {}
            declared = headers.get("Content-Length")
            if declared is not None:
                try:
                    declared_bytes = int(str(declared).strip())
                except (TypeError, ValueError):
                    declared_bytes = None
                if declared_bytes is not None and declared_bytes > cap:
                    raise JinaReaderError("jina_response_oversize:declared")
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > cap:
                    raise JinaReaderError("jina_response_oversize:streamed")
                chunks.append(chunk)
            body = b"".join(chunks)
            if not body.strip():
                raise JinaReaderError("jina_empty_response")
            encoding = getattr(response, "encoding", None) or "utf-8"
            return _validate_markdown(body.decode(encoding, errors="replace"), source_url)
        finally:
            # Close response and session on every exit path — success,
            # non-200, timeout, malformed stream, oversize. Do this
            # BEFORE returning so the caller never sees an open socket.
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
            try:
                session.close()
            except Exception:
                pass

    return fetch_with_retry(attempt, label=label)


_MARKDOWN_HEADING_MARKER = "markdown content:"


def extract_markdown_body(raw_response: str) -> str:
    """Strip the Jina Reader envelope and return the stable markdown body.

    Change detection must hash semantics, not the transport envelope: Jina
    responses carry volatile metadata (Title / URL Source ordering, cache
    hints, blank-line jitter) above the "Markdown Content:" heading that
    has nothing to do with the page content. Collectors hash this
    normalized body for change detection and keep hashing the FULL raw
    response separately for audit (raw_payload_sha256).

    Input without the marker (e.g. direct-transport readable text) is still
    newline-normalized so both transports produce comparable bodies.
    """
    lowered = raw_response.casefold()
    idx = lowered.find(_MARKDOWN_HEADING_MARKER)
    if idx != -1:
        line_end = raw_response.find("\n", idx)
        raw_response = raw_response[line_end + 1:] if line_end != -1 else ""
    body = raw_response.replace("\r\n", "\n").replace("\r", "\n")
    # Collapse blank-line runs: cosmetic spacing jitter must not flip hashes.
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body.strip()


def html_to_readable_text(html: str) -> str:
    """Convert fallback HTML to source-order readable text without code parsing."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for element in soup(["script", "style", "noscript", "svg"]):
        element.decompose()
    return soup.get_text("\n", strip=True)


__all__ = [
    "JinaReaderError",
    "extract_markdown_body",
    "fetch_jina_markdown",
    "html_to_readable_text",
]
