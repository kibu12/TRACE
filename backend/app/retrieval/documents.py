"""Bounded open-access downloads, page-preserving extraction and local storage."""

import asyncio
import hashlib
import os
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx
import pypdf

from .config import RetrievalSettings
from .contracts import Extraction, Page, RetrievalError

_MAX_REDIRECTS = 5
# asyncio.run waits for its default executor at shutdown. Keep blocking OS
# lookups separate so a stalled resolver cannot hold up the caller's deadline.
_DNS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pdf-dns")


def _public_ip(address: str) -> str:
    ip = ip_address(address)
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise RetrievalError("pdf_unsafe_url")
    if isinstance(ip, IPv6Address) and (
        ip.scope_id or ip.is_site_local or ip.ipv4_mapped or ip.sixtofour or ip.teredo
    ):
        raise RetrievalError("pdf_unsafe_url")
    return str(ip)


async def _pinned_request(url: httpx.URL) -> httpx.Request:
    host = url.raw_host.decode("ascii")
    name = host.rstrip(".")
    if (
        url.scheme != "https" or not name or url.userinfo or url.port == 0
        or "%" in host or "\\" in host or name == "localhost" or name.endswith(".localhost")
    ):
        raise RetrievalError("pdf_unsafe_url")
    try:
        literal = ip_address(host)
    except ValueError:
        answers = await asyncio.get_running_loop().run_in_executor(
            _DNS, socket.getaddrinfo, host, url.port or 443, 0, socket.SOCK_STREAM
        )
        addresses = [_public_ip(answer[4][0]) for answer in answers]
        if not addresses:
            raise RetrievalError("pdf_download_failed")
        address = addresses[0]
    else:
        address = _public_ip(str(literal))

    # Connect only to a vetted numeric IP. Keep the original authority for HTTP,
    # TLS SNI and certificate verification, including on relative redirects.
    return httpx.Request(
        "GET",
        url.copy_with(host=address),
        headers={
            "Host": url.netloc.decode("ascii"),
            "Accept": "application/pdf",
            "Accept-Encoding": "identity",
        },
        extensions={"sni_hostname": host},
    )


async def _pdf_body(response: httpx.Response, limit: int) -> bytes:
    if response.status_code != 200:
        raise RetrievalError("pdf_download_failed")
    media_types = response.headers.get_list("content-type")
    media_type = media_types[0].partition(";")[0] if len(media_types) == 1 else ""
    encoding = response.headers.get("content-encoding", "identity")
    if media_type.strip().lower() != "application/pdf" or encoding.lower() != "identity":
        raise RetrievalError("pdf_content_type")
    length = response.headers.get("content-length")
    if length is not None:
        if not re.fullmatch("[0-9]{1,20}", length):
            raise RetrievalError("pdf_download_failed")
        if int(length) > limit:
            raise RetrievalError("pdf_too_large")
    data = bytearray()
    async for chunk in response.aiter_raw():
        if len(data) + len(chunk) > limit:
            raise RetrievalError("pdf_too_large")
        data.extend(chunk)
    if length is not None and len(data) != int(length):
        raise RetrievalError("pdf_download_failed")
    if not data.startswith(b"%PDF-"):
        raise RetrievalError("pdf_invalid")
    return bytes(data)


def _sections(reader: pypdf.PdfReader) -> dict[int, str]:
    """Collect PDF outline labels at their actual destination pages."""
    labels: dict[int, list[str]] = {}
    stack = list(reversed(reader.outline))
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(reversed(item))
            continue
        index = reader.get_destination_page_number(item)
        title = item.title
        if index is None or index < 0 or not title or re.search(r"[\x00\ud800-\udfff]", title):
            continue
        labels.setdefault(index + 1, []).append(title)
    return {number: " / ".join(titles) for number, titles in labels.items()}


class SecurePDF:
    parser_version = f"pypdf-{pypdf.__version__}-whitespace-v1"

    def __init__(
        self, settings: RetrievalSettings, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        self.settings = settings
        self.transport = transport

    def download(self, url: str) -> bytes:
        try:
            return asyncio.run(self._download(url))
        except (TimeoutError, httpx.TimeoutException):
            raise RetrievalError("pdf_download_timeout") from None
        except (ValueError, httpx.InvalidURL):
            raise RetrievalError("pdf_unsafe_url") from None
        except (OSError, httpx.HTTPError):
            raise RetrievalError("pdf_download_failed") from None

    async def _download(self, url: str) -> bytes:
        async with asyncio.timeout(self.settings.pdf_timeout_seconds):
            current = httpx.URL(url)
            for hop in range(_MAX_REDIRECTS + 1):
                request = await _pinned_request(current)
                # Never reuse a TLS session for two names sharing a pinned IP.
                # A direct transport avoids environment proxies and cookie forwarding.
                async with self.transport or httpx.AsyncHTTPTransport(trust_env=False) as tx:
                    response = await tx.handle_async_request(request)
                    try:
                        if not response.has_redirect_location:
                            return await _pdf_body(response, self.settings.pdf_max_bytes)
                        if hop == _MAX_REDIRECTS:
                            raise RetrievalError("pdf_redirect_limit")
                        current = current.join(response.headers["location"])
                    finally:
                        await response.aclose()
        raise RetrievalError("pdf_download_failed")

    def extract(self, data: bytes) -> Extraction:
        if len(data) > self.settings.pdf_max_bytes:
            raise RetrievalError("pdf_too_large")
        if not data:
            raise RetrievalError("pdf_empty")
        try:
            reader = pypdf.PdfReader(BytesIO(data), strict=True)
            if reader.is_encrypted:
                raise RetrievalError("pdf_encrypted")
            count = len(reader.pages)
        except RetrievalError:
            raise
        except Exception:
            raise RetrievalError("pdf_invalid") from None
        if not count:
            raise RetrievalError("pdf_empty")

        pages = []
        failures = []
        try:
            sections = _sections(reader)
        except Exception:
            sections = {}
            failures.append("pdf_outline_failed")
        section = None
        for number in range(1, count + 1):
            section = sections.get(number, section)
            try:
                raw = reader.pages[number - 1].extract_text()
                # PostgreSQL text cannot store NUL or invalid Unicode. Never
                # silently rewrite the raw source to make a broken page fit.
                if re.search(r"[\x00\ud800-\udfff]", raw):
                    raise ValueError
                normalized = " ".join(raw.split())
                page = Page(number=number, raw=raw, normalized=normalized, section=section)
                if not normalized:
                    failures.append(f"pdf_empty_page:{number}")
            except Exception:
                page = Page(number=number, raw="", normalized="", section=section)
                failures.append(f"pdf_page_failed:{number}")
            pages.append(page)
        return Extraction(
            parser_version=self.parser_version,
            pages=pages,
            failures=failures,
        )


class LocalDocumentStore:
    """Content-addressed storage in a trusted private development directory."""

    def __init__(self, root: Path):
        self.root = root.absolute()

    def _path(self, key: str) -> Path:
        if not re.fullmatch("[0-9a-f]{64}", key):
            raise RetrievalError("document_invalid_key")
        path = self.root / f"{key}.pdf"
        if self.root.is_symlink() or self.root.is_junction() or path.is_symlink():
            raise RetrievalError("document_unsafe_path")
        return path

    def save(self, data: bytes) -> str:
        key = hashlib.sha256(data).hexdigest()
        try:
            path = self._path(key)
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Publish only a complete file. Hard linking fails atomically if
            # another writer has already stored this fingerprint.
            with NamedTemporaryFile(dir=self.root, delete_on_close=False) as tmp:
                tmp.write(data)
                tmp.close()
                try:
                    os.link(tmp.name, path)
                except FileExistsError:
                    self.read(key)
            return key
        except OSError:
            raise RetrievalError("document_save_failed") from None

    def read(self, key: str) -> bytes:
        try:
            path = self._path(key)
            if not path.is_file():
                raise RetrievalError("document_read_failed")
            data = path.read_bytes()
        except OSError:
            raise RetrievalError("document_read_failed") from None
        if hashlib.sha256(data).hexdigest() != key:
            raise RetrievalError("document_corrupt")
        return data
