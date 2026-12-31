"""Private, reproducible source documents used by Portfolio Review."""

from __future__ import annotations

import asyncio
import collections.abc
import dataclasses
import datetime
import http.client
import io
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
import urllib.parse

import bs4
import pypdf

from ..utils import ai_reference, cache

_CAPTURE_VERSION = "review-source-v1"
_CAPTURE_TTL = 60 * 60
_CAPTURE_TIMEOUT_SECONDS = 45
_MAX_DOWNLOAD_BYTES = 8_000_000
_MAX_TEXT_CHARACTERS = 240_000
_MAX_PDF_PAGES = 60
_MAX_REDIRECTS = 3
_TOKEN_PATTERN = re.compile(r"[^\W_]+", re.UNICODE)
_STOP_WORDS = frozenset(
    "the and for with from that this have has are was were its their into than "
    "financial conditions evidence source dated results current reported".split()
)

# Parser diagnostics may contain unbounded raw document/font data.
_pdf_logger = logging.getLogger("pypdf")
_pdf_logger.addHandler(logging.NullHandler())
_pdf_logger.propagate = False


@dataclasses.dataclass(frozen=True)
class SourceDocument:
    """An application-captured document; its text never enters the public API."""

    source_id: str
    url: str
    final_url: str
    accessed_at: datetime.datetime
    content_id: str
    text: str
    truncated: bool = False


@dataclasses.dataclass(frozen=True)
class SourceCapture:
    """A captured document or an application-owned, content-free failure code."""

    document: SourceDocument | None
    reason: str | None = None


@dataclasses.dataclass(frozen=True)
class SourcePassage:
    """A location in one immutable document, not a model-generated quotation."""

    id: str
    text: str


class _CaptureUnavailable(Exception):
    pass


async def capture_source(url: str) -> SourceCapture:
    """Capture a bounded public HTTPS HTML, text or PDF document once.

    Args:
        url: Source URL proposed by research. Only public HTTPS destinations on
            port 443, without URL credentials, are permitted.

    Returns:
        An immutable document with application-owned identity and access time,
        or a content-free failure reason. Every redirect and resolved address
        is checked; connections use the checked address with the original TLS
        hostname. Successful captures are reused for one hour. Failures are not
        cached across reviews. Downloads, PDF pages and extracted text are
        bounded; truncated captures explicitly identify that limitation.

    Notes:
        No browser, proxy, cookies, credentials or AI generation is used.
        Unsupported, encrypted, scanned or unavailable documents do not become
        evidence. Caller cancellation propagates.
    """
    try:
        request_url = _checked_url(url)
        normalized = ai_reference.normalize_url(request_url)
    except ValueError, _CaptureUnavailable:
        return SourceCapture(document=None, reason="UnsafeURL")
    key = cache.generate_key(_CAPTURE_VERSION, normalized)
    cached = await cache.get(key)
    if isinstance(cached, SourceDocument) and cached.url == normalized:
        return SourceCapture(document=cached)
    try:
        document = await asyncio.wait_for(
            asyncio.to_thread(_capture_document, request_url),
            timeout=_CAPTURE_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return SourceCapture(document=None, reason="Timeout")
    except _CaptureUnavailable as exc:
        return SourceCapture(document=None, reason=str(exc))
    except OSError, ValueError, http.client.HTTPException:
        return SourceCapture(document=None, reason="TransportError")
    await cache.set(key, document, ttl=_CAPTURE_TTL)
    return SourceCapture(document=document)


def _checked_url(url: str) -> str:
    """Reject URL credentials, non-HTTPS destinations and non-public literals."""
    if not isinstance(url, str) or any(ord(char) < 33 or char == "\\" for char in url):
        raise _CaptureUnavailable("UnsafeURL")
    parsed = urllib.parse.urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in {None, 443}
    ):
        raise _CaptureUnavailable("UnsafeURL")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        if parsed.hostname.rstrip(".").casefold().endswith((".localhost", ".local", ".internal")):
            raise _CaptureUnavailable("UnsafeURL") from None
        if parsed.hostname.rstrip(".").casefold() == "localhost":
            raise _CaptureUnavailable("UnsafeURL") from None
    else:
        if not address.is_global or address.is_multicast:
            raise _CaptureUnavailable("UnsafeURL")
    # Identity normalization must not remove a meaningful trailing request slash.
    return urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path or "/", parsed.query, ""))


def _capture_document(url: str) -> SourceDocument:
    """Read a size-limited document through checked, pinned HTTPS connections."""
    original_url = ai_reference.normalize_url(url)
    deadline = time.monotonic() + _CAPTURE_TIMEOUT_SECONDS
    visited = set()
    for _ in range(_MAX_REDIRECTS + 1):
        url = _checked_url(url)
        if url in visited:
            raise _CaptureUnavailable("RedirectLoop")
        visited.add(url)
        parsed = urllib.parse.urlsplit(url)
        addresses = socket.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        if not addresses:
            raise _CaptureUnavailable("TransportError")
        resolved = [ipaddress.ip_address(address[4][0]) for address in addresses]
        if any(not address.is_global or address.is_multicast for address in resolved):
            raise _CaptureUnavailable("UnsafeURL")
        checked_addresses = tuple(str(address) for address in sorted(set(resolved), key=lambda value: value.version))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        connection = http.client.HTTPSConnection(
            parsed.hostname,
            port=443,
            timeout=min(10, remaining),
            context=ssl.create_default_context(),
        )

        def connect_checked(_destination, timeout, source_address=None, *, checked=checked_addresses):
            last_error = None
            for checked_address in checked:
                available = deadline - time.monotonic()
                if available <= 0:
                    raise TimeoutError
                try:
                    return socket.create_connection((checked_address, 443), min(timeout, available), source_address)
                except OSError as exc:
                    last_error = exc
            raise last_error or OSError("No checked public destination was reachable")

        # Pin the checked IP without changing certificate verification or TLS SNI.
        connection._create_connection = connect_checked
        try:
            path = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
            connection.request(
                "GET",
                path,
                headers={
                    "User-Agent": "FinHub-Portfolio-Review/1.0",
                    "Accept": "text/html, application/xhtml+xml, application/pdf, text/plain",
                    "Accept-Encoding": "identity",
                },
            )
            response = connection.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                if not location:
                    raise _CaptureUnavailable("HTTPError")
                url = urllib.parse.urljoin(url, location)
                continue
            if response.status != 200:
                raise _CaptureUnavailable("HTTPError")
            encoding = (response.getheader("Content-Encoding") or "identity").casefold()
            if encoding not in {"", "identity"}:
                raise _CaptureUnavailable("UnsupportedContent")
            content_length = response.getheader("Content-Length")
            if content_length is not None and int(content_length) > _MAX_DOWNLOAD_BYTES:
                raise _CaptureUnavailable("TooLarge")
            content = bytearray()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                if connection.sock is not None:
                    connection.sock.settimeout(min(5, remaining))
                block = response.read1(min(65_536, _MAX_DOWNLOAD_BYTES + 1 - len(content)))
                if not block:
                    break
                content.extend(block)
                if len(content) > _MAX_DOWNLOAD_BYTES:
                    raise _CaptureUnavailable("TooLarge")
            content_type = response.headers.get_content_type()
            charset = response.headers.get_content_charset() or "utf-8"
        finally:
            connection.close()
        text, truncated = _extract_document_text(bytes(content), content_type, charset, deadline=deadline)
        return SourceDocument(
            source_id=ai_reference.generate_source_id(original_url),
            url=original_url,
            final_url=url,
            accessed_at=datetime.datetime.now(datetime.UTC),
            content_id=cache.generate_key(_CAPTURE_VERSION, original_url, text),
            text=text,
            truncated=truncated,
        )
    raise _CaptureUnavailable("TooManyRedirects")


def _extract_document_text(content: bytes, content_type: str, charset: str, *, deadline: float) -> tuple[str, bool]:
    """Extract bounded original text, keeping financial table rows together."""
    truncated = False
    is_pdf = content_type == "application/pdf" or content.startswith(b"%PDF-")
    if is_pdf:
        try:
            reader = pypdf.PdfReader(io.BytesIO(content), strict=False)
            if reader.is_encrypted:
                raise _CaptureUnavailable("UnsupportedContent")
            pieces = []
            size = 0
            truncated = len(reader.pages) > _MAX_PDF_PAGES
            for index, page in enumerate(reader.pages[:_MAX_PDF_PAGES], start=1):
                if time.monotonic() >= deadline:
                    raise TimeoutError
                stream = page.get_contents()
                if stream is not None and len(stream.get_data()) > 2_000_000:
                    truncated = True
                    continue
                piece = f"Page {index}\n{page.extract_text() or ''}"
                pieces.append(piece)
                size += len(piece)
                if size > _MAX_TEXT_CHARACTERS:
                    truncated = True
                    break
            text = "\n".join(pieces)
        except TimeoutError, _CaptureUnavailable:
            raise
        except Exception as exc:
            raise _CaptureUnavailable("UnsupportedContent") from exc
    elif content_type in {"text/html", "application/xhtml+xml", "text/plain"}:
        try:
            text = content.decode(charset, errors="replace")
        except LookupError:
            text = content.decode("utf-8", errors="replace")
        if content_type != "text/plain":
            soup = bs4.BeautifulSoup(text, "html.parser")
            for element in soup(["script", "style", "noscript", "nav", "footer", "form", "svg", "iframe"]):
                element.decompose()
            for row in soup.find_all("tr"):
                row.replace_with(" | ".join(row.stripped_strings) + "\n")
            text = soup.get_text("\n", strip=True)
    else:
        raise _CaptureUnavailable("UnsupportedContent")
    if time.monotonic() >= deadline:
        raise TimeoutError
    normalized = "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())
    truncated = truncated or len(normalized) > _MAX_TEXT_CHARACTERS
    normalized = normalized[:_MAX_TEXT_CHARACTERS]
    if not normalized.strip() or (is_pdf and not any(char.isalpha() for char in normalized.replace("Page", ""))):
        raise _CaptureUnavailable("EmptyContent")
    return normalized, truncated


def select_passages(
    document: SourceDocument,
    queries: collections.abc.Collection[str],
    *,
    max_bytes: int = 8000,
) -> tuple[SourcePassage, ...]:
    """Select bounded, reproducible source context for independent checking.

    Args:
        document: The immutable capture to inspect.
        queries: Proposed facts, issuer identities and source locations to find.
        max_bytes: Maximum UTF-8 size of the selected passage objects.

    Returns:
        Original source passages in document order, with stable location IDs.
        Selection retains opening context and relevant nearby content where it
        fits. Different queries never change a passage's identity or text.
        Empty or insufficient content may return no passages; this is not
        evidence that a fact is true.

    Raises:
        ValueError: If ``max_bytes`` is not positive.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    paragraphs = [
        line[offset : offset + 800]
        for line in document.text.splitlines()
        if line.strip()
        for offset in range(0, len(line), 800)
    ]
    terms = {
        token.casefold()
        for query in queries
        for token in _TOKEN_PATTERN.findall(query)
        if len(token) >= 3 and token.casefold() not in _STOP_WORDS
    }
    scores = [
        len(terms & {token.casefold() for token in _TOKEN_PATTERN.findall(paragraph)}) for paragraph in paragraphs
    ]
    ranked = sorted(range(len(paragraphs)), key=lambda index: (-scores[index], index))
    relevant = [index for index in ranked if scores[index] > 0]
    neighbors = [
        neighbor for index in relevant for neighbor in (index, index - 1, index + 1) if 0 <= neighbor < len(paragraphs)
    ]
    order = list(dict.fromkeys([*range(min(2, len(paragraphs))), *neighbors, *ranked]))
    selected: dict[int, SourcePassage] = {}
    size = 2
    for index in order:
        passage = SourcePassage(
            id=f"{document.source_id}:{document.content_id[:12]}:p{index + 1:05d}", text=paragraphs[index]
        )
        extra = len(json.dumps(dataclasses.asdict(passage), ensure_ascii=False).encode("utf-8"))
        extra += 2 if selected else 0
        if size + extra <= max_bytes:
            selected[index] = passage
            size += extra
    return tuple(selected[index] for index in sorted(selected))
