import asyncio
import hashlib
import socket
from io import BytesIO

import httpx
import pypdf
import pytest
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.retrieval.config import RetrievalSettings
from app.retrieval.contracts import RetrievalError
from app.retrieval.documents import LocalDocumentStore, SecurePDF

URL = "https://papers.example/start"
PUBLIC = "93.184.216.34"


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    hosts = {"papers.example": [PUBLIC], "cdn.example": ["2606:4700:4700::1111"]}

    def resolve(host, *args):
        return [(0, socket.SOCK_STREAM, 0, "", (ip, 443)) for ip in hosts[host]]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    return hosts


def processor(handler=lambda request: pytest.fail("Unexpected request"), **options):
    return SecurePDF(
        RetrievalSettings(_env_file=None, **options),
        transport=httpx.MockTransport(handler),
    )


def pdf_bytes(*, text=True, encrypted=False):
    writer = pypdf.PdfWriter()
    if text:
        page = writer.add_blank_page(width=300, height=200)
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
        })
        content = DecodedStreamObject()
        content.set_data(
            b"BT /F1 12 Tf 12 180 Td (First  sentence.) Tj 0 -20 Td (Second sentence.) Tj ET"
        )
        page[NameObject("/Contents")] = content
    writer.add_blank_page(width=300, height=200)
    if encrypted:
        writer.encrypt("secret")
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_outline_labels_follow_page_destinations():
    writer = pypdf.PdfWriter(clone_from=BytesIO(pdf_bytes()))
    main = writer.add_outline_item("Methods", 0)
    writer.add_outline_item("Materials", 0, parent=main)
    writer.add_outline_item("Results", 1)
    stream = BytesIO()
    writer.write(stream)
    result = processor().extract(stream.getvalue())
    assert [p.section for p in result.pages] == ["Methods / Materials", "Results"]
    assert result.failures == ["pdf_empty_page:2"]


def test_pinned_tls_relative_and_cross_host_redirects_then_page_extraction():
    data = pdf_bytes()
    requests = []

    def respond(request):
        requests.append((
            str(request.url), request.headers["host"], request.extensions["sni_hostname"]
        ))
        assert "cookie" not in request.headers
        assert request.headers["accept-encoding"] == "identity"
        if len(requests) == 1:
            return httpx.Response(302, headers={"location": "/next", "set-cookie": "x=1"})
        if len(requests) == 2:
            return httpx.Response(307, headers={"location": "https://cdn.example:8443/p?q=1"})
        return httpx.Response(
            200, headers={"content-type": "Application/PDF; charset=binary"},
            stream=httpx.ByteStream(data),
        )

    pdf = processor(respond)
    assert pdf.download(URL) == data
    assert requests == [
        (f"https://{PUBLIC}/start", "papers.example", "papers.example"),
        (f"https://{PUBLIC}/next", "papers.example", "papers.example"),
        ("https://[2606:4700:4700::1111]:8443/p?q=1", "cdn.example:8443", "cdn.example"),
    ]
    result = pdf.extract(data)
    assert pypdf.__version__ in result.parser_version
    assert [p.number for p in result.pages] == [1, 2]
    assert result.pages[0].raw == "First  sentence.\nSecond sentence."
    assert result.pages[0].normalized == "First sentence. Second sentence."
    assert result.pages[1].raw == result.pages[1].normalized == ""
    assert result.failures == ["pdf_empty_page:2"]


@pytest.mark.parametrize("url", [
    "http://papers.example", "file:///tmp/secret", "https://user:pass@papers.example",
    "https://localhost", "https://a.LOCALHOST.", "https://127.0.0.1", "https://0.0.0.0",
    "https://169.254.169.254", "https://10.0.0.1", "https://192.168.0.2", "https://[::1]",
    "https://[::ffff:127.0.0.1]", "https://[fc00::1]", "https://224.0.0.1",
])
def test_unsafe_destinations_rejected_before_connection(url):
    with pytest.raises(RetrievalError, match="^pdf_unsafe_url$"):
        processor().download(url)


def test_mixed_dns_and_rebinding_on_same_host_redirect(dns):
    def redirect(request):
        dns["papers.example"].append("192.168.0.5")
        return httpx.Response(301, headers={"location": "/new"})

    with pytest.raises(RetrievalError, match="pdf_unsafe_url"):
        processor(redirect).download(URL)
    with pytest.raises(RetrievalError, match="pdf_unsafe_url"):
        processor().download(URL)


@pytest.mark.parametrize(("target", "code"), [
    ("http://papers.example", "pdf_unsafe_url"),
    ("//127.0.0.1/admin", "pdf_unsafe_url"),
    ("/loop", "pdf_redirect_limit"),
])
def test_redirects_are_checked_and_bounded(target, code):
    pdf = processor(lambda request: httpx.Response(302, headers={"location": target}))
    with pytest.raises(RetrievalError, match=code):
        pdf.download(URL)


@pytest.mark.parametrize(("status", "headers", "body", "code"), [
    (403, {}, b"", "pdf_download_failed"),
    (200, {"content-type": "text/html"}, b"%PDF-", "pdf_content_type"),
    (200, {"content-encoding": "gzip"}, b"%PDF-", "pdf_content_type"),
    (200, {"content-length": "20"}, b"%PDF-", "pdf_too_large"),
    (200, {}, b"%PDF-012345", "pdf_too_large"),
    (200, {}, b"html", "pdf_invalid"),
])
def test_http_failures_and_response_limits(status, headers, body, code):
    def respond(request):
        return httpx.Response(
            status, headers={"content-type": "application/pdf", **headers},
            stream=httpx.ByteStream(body),
        )

    with pytest.raises(RetrievalError, match=code):
        processor(respond, pdf_max_bytes=10).download(URL)


def test_total_deadline_and_sanitized_connection_failure():
    async def stall(request):
        await asyncio.Event().wait()

    with pytest.raises(RetrievalError, match="^pdf_download_timeout$"):
        processor(stall, pdf_timeout_seconds=0.05).download(URL)

    def fail(request):
        raise httpx.ConnectError("untrusted publisher details")

    with pytest.raises(RetrievalError, match="^pdf_download_failed$"):
        processor(fail).download(URL)


def test_empty_malformed_encrypted_and_blank_documents():
    pdf = processor()
    with pytest.raises(RetrievalError, match="pdf_empty"):
        pdf.extract(b"")
    with pytest.raises(RetrievalError, match="pdf_invalid"):
        pdf.extract(b"%PDF-not-a-valid-document")
    with pytest.raises(RetrievalError, match="pdf_encrypted"):
        pdf.extract(pdf_bytes(encrypted=True))
    result = pdf.extract(pdf_bytes(text=False))
    assert result.failures == ["pdf_empty_page:1"]
    assert result.pages[0].normalized == ""


def test_page_parse_failure_cannot_become_evidence(monkeypatch):
    extract = pypdf.PageObject.extract_text

    def fail_on_second_page(page):
        if "/Contents" not in page:
            raise ValueError("untrusted document content")
        return extract(page)

    monkeypatch.setattr(pypdf.PageObject, "extract_text", fail_on_second_page)
    result = processor().extract(pdf_bytes())
    assert result.failures == ["pdf_page_failed:2"]
    assert result.pages[0].normalized == "First sentence. Second sentence."
    assert result.pages[1].raw == result.pages[1].normalized == ""


@pytest.mark.parametrize("invalid", ["text\x00suffix", "text\ud800suffix"])
def test_invalid_database_text_is_a_reported_page_failure(monkeypatch, invalid):
    monkeypatch.setattr(pypdf.PageObject, "extract_text", lambda page: invalid)
    result = processor().extract(pdf_bytes(text=False))
    assert result.failures == ["pdf_page_failed:1"]
    assert result.pages[0].raw == result.pages[0].normalized == ""


def test_private_storage_content_identity_integrity_and_path_validation(tmp_path):
    store = LocalDocumentStore(tmp_path / "private")
    data = pdf_bytes()
    key = store.save(data)
    assert key == hashlib.sha256(data).hexdigest() == store.save(data)
    assert store.read(key) == data
    path, = (tmp_path / "private").iterdir()
    for invalid in ("../secret", "C:\\secret", f"{key}.pdf", key + "/.."):
        with pytest.raises(RetrievalError, match="document_invalid_key"):
            store.read(invalid)
    path.write_bytes(b"corrupt")
    with pytest.raises(RetrievalError, match="document_corrupt"):
        store.read(key)
    with pytest.raises(RetrievalError, match="document_corrupt"):
        store.save(data)
