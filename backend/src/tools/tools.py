import ipaddress
import os
import re
import socket
from collections.abc import Iterable
from threading import Lock
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests
import trafilatura
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from langchain.tools import tool
from langchain_core.tools import BaseTool
from readability import Document
from requests import Response
from requests.adapters import HTTPAdapter
from tavily import TavilyClient
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

ALLOWED_SCHEMES = frozenset({"http", "https"})
MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 2_000_000
REQUEST_TIMEOUT_SECONDS = 15

# Cloud metadata services. Most are already non-global, but they are listed
# explicitly so the intent survives changes to ``ipaddress`` classification.
_METADATA_NETWORKS = (
    ipaddress.ip_network("169.254.169.254/32"),
    ipaddress.ip_network("fd00:ec2::254/128"),
    ipaddress.ip_network("100.100.100.200/32"),
)
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_SEARCH_URL_LINE = re.compile(r"^URL: (\S+)$", re.MULTILINE)
_REQUEST_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.google.com/",
}


class UnsafeURLError(ValueError):
    """Raised when a URL does not point to a public HTTP(S) address."""


def _is_public_address(address: str) -> bool:
    """Return whether an IP address is safe for server-side requests."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in _NAT64_PREFIX:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    if ip.is_multicast or not ip.is_global:
        return False
    return not any(ip in network for network in _METADATA_NETWORKS)


def _validate_url(url: str) -> None:
    """Reject non-HTTP(S) URLs and hosts that resolve to non-public addresses."""
    parts = urlsplit(url)
    if parts.scheme.lower() not in ALLOWED_SCHEMES or not parts.hostname:
        raise UnsafeURLError
    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        addresses = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError, ValueError) as error:
        raise UnsafeURLError from error
    if not addresses or not all(
        _is_public_address(str(address[4][0])) for address in addresses
    ):
        raise UnsafeURLError


def _ensure_public_peer(sock: socket.socket) -> socket.socket:
    """Close sockets connected to non-public peers, defeating DNS rebinding."""
    if not _is_public_address(str(sock.getpeername()[0])):
        sock.close()
        raise UnsafeURLError
    return sock


class _PublicHTTPConnection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        return _ensure_public_peer(super()._new_conn())


class _PublicHTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        return _ensure_public_peer(super()._new_conn())


class _PublicHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class _PublicOnlyAdapter(HTTPAdapter):
    """Transport adapter whose connections may only reach public peers."""

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _PublicHTTPConnectionPool,
            "https": _PublicHTTPSConnectionPool,
        }


def _new_session() -> requests.Session:
    """Create a session that ignores environment proxies and private peers."""
    session = requests.Session()
    session.trust_env = False
    adapter = _PublicOnlyAdapter(max_retries=0)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def _read_capped(response: Response) -> str:
    """Read at most MAX_RESPONSE_BYTES of a streamed response body."""
    body = bytearray()
    for chunk in response.iter_content(chunk_size=65536):
        body.extend(chunk[: MAX_RESPONSE_BYTES - len(body)])
        if len(body) >= MAX_RESPONSE_BYTES:
            break
    return body.decode(response.encoding or "utf-8", errors="replace")


def _fetch_html(url: str) -> str:
    """Fetch a public page, validating the target before every redirect hop."""
    current = url
    with _new_session() as session:
        for _ in range(MAX_REDIRECTS + 1):
            _validate_url(current)
            response: Response = session.get(
                current,
                headers=_REQUEST_HEADERS,
                timeout=REQUEST_TIMEOUT_SECONDS,
                allow_redirects=False,
                stream=True,
            )
            try:
                if response.is_redirect:
                    current = urljoin(current, response.headers["location"])
                    continue
                response.raise_for_status()
                return _read_capped(response)
            finally:
                response.close()
    raise requests.exceptions.TooManyRedirects


def _get_tavily_client() -> TavilyClient:
    """Create a Tavily client from the local environment."""
    load_dotenv()
    api_key = os.getenv("TAVILY_API_KEY")
    if not api_key:
        raise RuntimeError("TAVILY_API_KEY is not set")
    return TavilyClient(api_key=api_key)


@tool
def web_search(query: str) -> str:
    """Search the web for recent, reliable information with Tavily.

    Args:
        query (str): The topic to search for.

    Returns:
        A formatted list of titles, URLs, and content snippets.
    """
    results: dict[str, Any] = _get_tavily_client().search(
        query=query, max_results=5, timeout=30
    )

    out: list[str] = []

    for result in results["results"]:
        out.append(
            f"Title: {result['title']}\n"
            f"URL: {result['url']}\n"
            f"Snippet: {result['content'][:300]}\n"
        )

    return "\n----\n".join(out)


def _scrape(url: str) -> str:
    """Fetch a public page and extract readable text, never raising."""
    try:
        # ── Fetch page ─────────────────────────────────────
        html: str = _fetch_html(url)

        # ──────────────────────────────────────────────────
        # Strategy 1 → trafilatura (BEST for articles/blogs)
        # ──────────────────────────────────────────────────
        extracted: str | None = trafilatura.extract(
            html, include_comments=False, include_tables=False
        )

        if extracted and len(extracted.strip()) > 200:
            cleaned: str = re.sub(r"\s+", " ", extracted)
            return cleaned[:5000]

        # ──────────────────────────────────────────────────
        # Strategy 2 → readability
        # ──────────────────────────────────────────────────
        doc: Document = Document(html)
        clean_html: Any = doc.summary()

        soup: BeautifulSoup = BeautifulSoup(clean_html, "html.parser")

        for tag in soup(
            ["script", "style", "nav", "footer", "header", "aside", "form"]
        ):
            tag.decompose()

        text: str = soup.get_text(separator=" ", strip=True)

        if text and len(text.strip()) > 200:
            cleaned: str = re.sub(r"\s+", " ", text)
            return cleaned[:5000]

        # ──────────────────────────────────────────────────
        # Strategy 3 → fallback full page extraction
        # ──────────────────────────────────────────────────
        soup: BeautifulSoup = BeautifulSoup(html, "html.parser")

        for tag in soup(
            ["script", "style", "nav", "footer", "header", "aside", "form"]
        ):
            tag.decompose()

        text: str = soup.get_text(separator=" ", strip=True)

        cleaned: str = re.sub(r"\s+", " ", text)

        if cleaned:
            return cleaned[:5000]

        return "Could not extract meaningful content from the page."

    except UnsafeURLError:
        return (
            "Refusing to scrape this URL because it does not point to a public "
            "web address."
        )

    except requests.exceptions.TooManyRedirects:
        return "Too many redirects while scraping the URL."

    except requests.exceptions.Timeout:
        return "Request timed out while scraping the URL."

    except requests.exceptions.HTTPError:
        return "HTTP error occurred while scraping the URL."

    except Exception:
        return "Could not scrape URL due to an unexpected extraction error."


@tool
def scrape_url(url: str) -> str:
    """Extract readable content from a URL with multiple fallback strategies.

    Args:
        url: The HTTP or HTTPS page to retrieve.

    Returns:
        Cleaned page text or an agent-readable error message.
    """
    return _scrape(url)


def search_result_urls(search_output: str) -> list[str]:
    """Return the URLs listed in ``web_search`` output, in order."""
    return _SEARCH_URL_LINE.findall(search_output)


def _normalize_url(url: str) -> str:
    return url.strip().split("#", 1)[0].rstrip("/")


def build_scoped_scraper(allowed_urls: Iterable[str], max_calls: int = 1) -> BaseTool:
    """Build a per-run ``scrape_url`` limited to search results and a call budget."""
    allowed = {_normalize_url(url) for url in allowed_urls}
    lock = Lock()
    calls = 0

    @tool("scrape_url")
    def scoped_scrape_url(url: str) -> str:
        """Extract readable content from a URL with multiple fallback strategies.

        Args:
            url: The HTTP or HTTPS page to retrieve, taken from the search results.

        Returns:
            Cleaned page text or an agent-readable error message.
        """
        nonlocal calls
        with lock:
            if calls >= max_calls:
                return (
                    "The scrape limit for this run has been reached. "
                    "Summarize the content already retrieved."
                )
            calls += 1
        if _normalize_url(url) not in allowed:
            return (
                "Refusing to scrape a URL that was not returned by web search for "
                "this run."
            )
        return _scrape(url)

    return scoped_scrape_url
