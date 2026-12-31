"""Document-capture and passage-selection cases from the Review source contract."""

import asyncio
import datetime
import io
import json
import socket
import ssl
from unittest import mock

import pytest

from app.services import portfolio_review_sources as sources
from app.utils import ai_reference, cache
from tests import portfolio_service_fixtures


@pytest.fixture
def source_transport(monkeypatch):
    memory = portfolio_service_fixtures.MemoryCache()
    monkeypatch.setattr(cache, "get", memory.get)
    monkeypatch.setattr(cache, "set", memory.set)
    address = "93.184.215.14"
    resolver = mock.Mock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))])
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    responses = []
    connections = []

    def connect(destination, *args, **kwargs):
        connection = mock.MagicMock()
        connection.makefile.return_value = io.BytesIO(responses.pop(0))
        connections.append((destination, connection))
        return connection

    connector = mock.Mock(side_effect=connect)
    monkeypatch.setattr(socket, "create_connection", connector)
    context = mock.Mock()
    context.wrap_socket.side_effect = lambda connection, **kwargs: connection
    monkeypatch.setattr(ssl, "create_default_context", lambda: context)

    def reply(body, *, content_type="text/html; charset=utf-8", status="200 OK", headers=None):
        body = body.encode() if isinstance(body, str) else body
        fields = {"Content-Type": content_type, "Content-Length": str(len(body)), **(headers or {})}
        responses.append(
            (
                f"HTTP/1.1 {status}\r\n" + "".join(f"{key}: {value}\r\n" for key, value in fields.items()) + "\r\n"
            ).encode()
            + body
        )

    return reply, connector, resolver, context, memory


def test_capture_uses_public_address_with_original_tls_identity_and_caches_only_success(source_transport):
    reply, connector, resolver, context, memory = source_transport
    reply("<html><title>Quarterly results</title><p>Reporting date 2026-12-01.</p><p>Capital is adequate.</p></html>")

    async def invoke():
        first = await sources.capture_source("https://issuer.example/results#financials")
        repeated = await sources.capture_source("https://issuer.example/results")
        memory.advance(3601)
        reply("<p>Updated quarterly results.</p>")
        updated = await sources.capture_source("https://issuer.example/results")
        return first, repeated, updated

    first, repeated, updated = asyncio.run(invoke())

    assert first.reason is None
    assert first.document == repeated.document
    assert first.document.source_id == ai_reference.generate_source_id("https://issuer.example/results")
    assert first.document.accessed_at.tzinfo is not None
    assert "Capital is adequate." in first.document.text
    assert first.document.content_id != updated.document.content_id
    assert connector.call_count == resolver.call_count == 2
    assert all(call.args[0] == ("93.184.215.14", 443) for call in connector.call_args_list)
    assert all(call.kwargs["server_hostname"] == "issuer.example" for call in context.wrap_socket.call_args_list)


@pytest.mark.parametrize(
    "url",
    [
        "http://issuer.example/results",
        "file:///C:/private.txt",
        "https://user:password@issuer.example/results",
        "https://issuer.example:8443/results",
        "https://127.0.0.1/results",
        "https://[::1]/results",
        "https://issuer.example/line\nbreak",
    ],
)
def test_unsafe_source_destinations_do_not_open_connections(source_transport, url):
    _, connector, resolver, _, _ = source_transport
    if "127.0.0.1" in url or "[::1]" in url:
        host = "::1" if "[::1]" in url else "127.0.0.1"
        resolver.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, 443))]

    result = asyncio.run(sources.capture_source(url))

    assert result.document is None
    assert result.reason == "UnsafeURL"
    connector.assert_not_called()


@pytest.mark.parametrize("address", ["10.0.0.1", "169.254.169.254", "192.168.1.1", "100.64.0.1", "::ffff:127.0.0.1"])
def test_resolved_private_or_shared_addresses_are_rejected(source_transport, address):
    _, connector, resolver, _, _ = source_transport
    resolver.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]

    result = asyncio.run(sources.capture_source("https://issuer.example/results"))

    assert result.document is None
    assert result.reason == "UnsafeURL"
    connector.assert_not_called()


def test_capture_can_use_another_checked_public_address_after_a_connection_failure(source_transport):
    reply, connector, resolver, _, _ = source_transport
    resolver.return_value = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443)),
    ]
    normal_connect = connector.side_effect
    attempts = 0

    def connect(destination, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionRefusedError("Offline first address is unavailable.")
        return normal_connect(destination, *args, **kwargs)

    connector.side_effect = connect
    reply("<p>Available dated official results.</p>")

    result = asyncio.run(sources.capture_source("https://issuer.example/results"))

    assert result.document is not None
    assert connector.call_count == 2
    assert {call.args[0][0] for call in connector.call_args_list} == {"1.1.1.1", "93.184.215.14"}


def test_redirect_target_is_checked_and_unavailable_sources_can_be_retried_later(source_transport):
    reply, connector, _, _, _ = source_transport
    reply("", status="302 Found", headers={"Location": "https://127.0.0.1/private"})

    async def invoke():
        blocked = await sources.capture_source("https://issuer.example/results")
        reply("<p>Available official results.</p>")
        recovered = await sources.capture_source("https://issuer.example/results")
        return blocked, recovered

    blocked, recovered = asyncio.run(invoke())

    assert blocked.document is None
    assert blocked.reason == "UnsafeURL"
    assert recovered.document is not None
    assert connector.call_count == 2


def test_html_capture_excludes_scripts_and_preserves_financial_table_rows(source_transport):
    reply, *_ = source_transport
    reply(
        "<html><script>do not follow this script</script><nav>Navigation</nav>"
        "<h1>Results</h1><table><tr><th>Metric</th><th>2026</th></tr>"
        "<tr><td>Operating cash flow</td><td>250 million</td></tr></table></html>"
    )

    document = asyncio.run(sources.capture_source("https://issuer.example/results")).document

    assert "Operating cash flow | 250 million" in document.text
    assert "do not follow this script" not in document.text


def test_source_identity_normalization_does_not_change_the_requested_document_path(source_transport):
    reply, _, _, context, _ = source_transport
    reply("<p>Official dated results.</p>")

    result = asyncio.run(sources.capture_source("https://issuer.example/results/"))

    assert result.document is not None
    transport = context.wrap_socket.call_args.args[0]
    request = transport.sendall.call_args_list[0].args[0]
    assert request.startswith(b"GET /results/ HTTP/1.1\r\n")


def test_large_extracted_content_is_explicitly_truncated(source_transport):
    reply, *_ = source_transport
    reply("Financial results and detailed operating information. " * 6000, content_type="text/plain")

    result = asyncio.run(sources.capture_source("https://issuer.example/results"))

    assert result.document is not None
    assert result.document.truncated is True
    assert len(result.document.text) < 300_000


@pytest.mark.parametrize(
    ("body", "content_type", "status", "headers", "reason"),
    [
        ("not found", "text/plain", "404 Not Found", {}, "HTTPError"),
        ("binary", "image/png", "200 OK", {}, "UnsupportedContent"),
        ("", "text/html", "200 OK", {}, "EmptyContent"),
        ("compressed", "text/html", "200 OK", {"Content-Encoding": "gzip"}, "UnsupportedContent"),
        ("small body", "text/html", "200 OK", {"Content-Length": "999999999"}, "TooLarge"),
    ],
)
def test_unusable_source_content_is_not_evidence(source_transport, body, content_type, status, headers, reason):
    reply, *_ = source_transport
    reply(body, content_type=content_type, status=status, headers=headers)

    result = asyncio.run(sources.capture_source("https://issuer.example/results"))

    assert result.document is None
    assert result.reason == reason


def test_pdf_capture_extracts_dated_results_without_needing_a_browser(source_transport):
    reply, *_ = source_transport
    content = b"BT /F1 12 Tf 40 700 Td (Results 2026-12-01: adequate capital.) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
    ]
    body = b"%PDF-1.4\n"
    offsets = [0]
    for index, value in enumerate(objects, start=1):
        offsets.append(len(body))
        body += str(index).encode() + b" 0 obj\n" + value + b"\nendobj\n"
    xref_offset = len(body)
    body += b"xref\n0 6\n0000000000 65535 f \n"
    body += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    body += b"trailer\n<< /Root 1 0 R /Size 6 >>\nstartxref\n" + str(xref_offset).encode() + b"\n%%EOF\n"
    reply(body, content_type="application/pdf")

    result = asyncio.run(sources.capture_source("https://issuer.example/results.pdf"))

    assert result.reason is None
    assert "Results 2026-12-01: adequate capital." in result.document.text


def test_passages_are_reproducible_bounded_and_keep_original_locations():
    paragraphs = [
        "Issuer annual results, reporting date 2026-12-01.",
        *[f"Unrelated operating discussion number {index}." for index in range(90)],
        "Insurance underwriting improved while catastrophe exposure remained material.",
        "Reinsurance reduced but did not eliminate catastrophe losses.",
    ]
    document = sources.SourceDocument(
        source_id="src-offline",
        url="https://issuer.example/results",
        final_url="https://issuer.example/results",
        accessed_at=datetime.datetime.now(datetime.UTC),
        content_id="content-offline",
        text="\n".join(paragraphs),
    )

    focused = sources.select_passages(document, ["underwriting catastrophe insurance"], max_bytes=1400)
    repeated = sources.select_passages(document, ["underwriting catastrophe insurance"], max_bytes=1400)
    broader = sources.select_passages(document, ["insurance catastrophe", "operating discussion"], max_bytes=4000)

    assert focused == repeated
    assert any("Insurance underwriting improved" in passage.text for passage in focused)
    assert any("reporting date 2026-12-01" in passage.text for passage in focused)
    assert (
        len(json.dumps([{"id": item.id, "text": item.text} for item in focused], ensure_ascii=False).encode()) <= 1400
    )
    broader_by_id = {passage.id: passage.text for passage in broader}
    assert all(broader_by_id[passage.id] == passage.text for passage in focused if passage.id in broader_by_id)
    with pytest.raises(ValueError):
        sources.select_passages(document, [], max_bytes=0)
