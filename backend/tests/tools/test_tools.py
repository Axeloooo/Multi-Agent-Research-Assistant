import ipaddress
import socket
from unittest.mock import Mock

import pytest

from src.tools import tools

PUBLIC_IP = "93.184.216.34"
REFUSED = (
    "Refusing to scrape this URL because it does not point to a public web address."
)


def _response(
    html: str = "<html><body></body></html>",
    status_code: int = 200,
    location: str | None = None,
) -> Mock:
    response = Mock()
    response.status_code = status_code
    response.is_redirect = location is not None
    response.headers = {"location": location} if location is not None else {}
    response.encoding = "utf-8"
    response.iter_content.return_value = iter([html.encode()])
    response.raise_for_status.return_value = None
    return response


def _serve(monkeypatch: pytest.MonkeyPatch, *responses: Mock) -> Mock:
    """Replace the HTTP session so scrape_url never touches the network."""
    session = Mock()
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=None)
    session.get.side_effect = list(responses)
    monkeypatch.setattr(tools, "_new_session", Mock(return_value=session))
    return session


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Resolve hostnames offline; IP literals resolve to themselves."""
    records: dict[str, list[str]] = {}

    def getaddrinfo(host: str, port: int, *args: object, **kwargs: object):
        try:
            addresses = [str(ipaddress.ip_address(host))]
        except ValueError:
            if host not in records and host.endswith(".invalid"):
                raise socket.gaierror("unknown host")
            addresses = records.get(host, [PUBLIC_IP])
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (address, port),
            )
            for address in addresses
        ]

    monkeypatch.setattr(tools.socket, "getaddrinfo", getaddrinfo)
    return records


def test_web_search_requires_api_key_when_invoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.setattr(tools, "load_dotenv", Mock())

    with pytest.raises(RuntimeError, match="TAVILY_API_KEY is not set"):
        tools.web_search.invoke({"query": "test topic"})


def test_tavily_client_uses_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    client_type = Mock()
    expected_client = Mock()
    client_type.return_value = expected_client
    monkeypatch.setenv("TAVILY_API_KEY", "test-key")
    monkeypatch.setattr(tools, "load_dotenv", Mock())
    monkeypatch.setattr(tools, "TavilyClient", client_type)

    client = tools._get_tavily_client()

    assert client is expected_client
    client_type.assert_called_once_with(api_key="test-key")


def test_web_search_formats_results_and_limits_snippets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_snippet = "x" * 350
    client = Mock()
    client.search.return_value = {
        "results": [
            {
                "title": "First result",
                "url": "https://example.com/first",
                "content": long_snippet,
            },
            {
                "title": "Second result",
                "url": "https://example.com/second",
                "content": "Short summary",
            },
        ]
    }
    monkeypatch.setattr(tools, "_get_tavily_client", lambda: client)

    result = tools.web_search.invoke({"query": "test topic"})

    assert result == (
        "Title: First result\n"
        "URL: https://example.com/first\n"
        f"Snippet: {'x' * 300}\n\n"
        "----\n"
        "Title: Second result\n"
        "URL: https://example.com/second\n"
        "Snippet: Short summary\n"
    )
    client.search.assert_called_once_with(query="test topic", max_results=5, timeout=30)


def test_scrape_url_uses_trafilatura_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    extracted = ("Primary   article\ncontent " * 250).strip()
    _serve(monkeypatch, _response())
    monkeypatch.setattr(tools.trafilatura, "extract", Mock(return_value=extracted))

    result = tools.scrape_url.invoke({"url": "https://example.com/article"})

    assert result == " ".join(extracted.split())[:5000]
    assert len(result) <= 5000


def test_scrape_url_falls_back_to_readability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    readable_text = "Readable article content " * 20
    document = Mock()
    document.summary.return_value = f"<article>{readable_text}</article>"
    _serve(monkeypatch, _response())
    monkeypatch.setattr(tools.trafilatura, "extract", Mock(return_value=None))
    monkeypatch.setattr(tools, "Document", Mock(return_value=document))

    result = tools.scrape_url.invoke({"url": "https://example.com/article"})

    assert result == readable_text.strip()


def test_scrape_url_falls_back_to_full_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page_text = "Fallback page content " * 20
    html = f"<html><script>ignore me</script><main>{page_text}</main></html>"
    document = Mock()
    document.summary.return_value = "<p>Too short</p>"
    _serve(monkeypatch, _response(html))
    monkeypatch.setattr(tools.trafilatura, "extract", Mock(return_value=None))
    monkeypatch.setattr(tools, "Document", Mock(return_value=document))

    result = tools.scrape_url.invoke({"url": "https://example.com/article"})

    assert result == page_text.strip()
    assert "ignore me" not in result


def test_scrape_url_reports_empty_content(monkeypatch: pytest.MonkeyPatch) -> None:
    document = Mock()
    document.summary.return_value = "<html><body></body></html>"
    _serve(monkeypatch, _response())
    monkeypatch.setattr(tools.trafilatura, "extract", Mock(return_value=None))
    monkeypatch.setattr(tools, "Document", Mock(return_value=document))

    result = tools.scrape_url.invoke({"url": "https://example.com/empty"})

    assert result == "Could not extract meaningful content from the page."


def test_scrape_url_reports_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _serve(monkeypatch)
    session.get.side_effect = tools.requests.exceptions.Timeout

    result = tools.scrape_url.invoke({"url": "https://example.com/slow"})

    assert result == "Request timed out while scraping the URL."


def test_scrape_url_reports_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _response()
    response.raise_for_status.side_effect = tools.requests.exceptions.HTTPError(
        "403 Client Error for https://example.com/?token=secret-value"
    )
    _serve(monkeypatch, response)

    result = tools.scrape_url.invoke({"url": "https://example.com/forbidden"})

    assert result == "HTTP error occurred while scraping the URL."
    assert "secret-value" not in result


def test_scrape_url_reports_unexpected_extraction_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve(monkeypatch, _response())
    monkeypatch.setattr(
        tools.trafilatura,
        "extract",
        Mock(side_effect=ValueError("broken extractor: secret-value")),
    )

    result = tools.scrape_url.invoke({"url": "https://example.com/article"})

    assert result == "Could not scrape URL due to an unexpected extraction error."
    assert "secret-value" not in result


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file.txt",
        "gopher://example.com:70/_payload",
        "javascript:alert(1)",
        "//example.com/no-scheme",
        "https://",
    ],
)
def test_scrape_url_rejects_non_http_urls(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    session = _serve(monkeypatch)

    assert tools.scrape_url.invoke({"url": url}) == REFUSED
    session.get.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/admin",
        "http://localhost/",
        "http://0.0.0.0/",
        "http://10.0.0.5/",
        "http://172.16.3.4/",
        "http://192.168.1.1/router",
        "http://100.64.0.1/",
        "http://224.0.0.1/",
        "http://239.1.1.1/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[fc00::1]/",
        "http://[ff02::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[64:ff9b::7f00:1]/",
        "http://2130706433/",
    ],
)
def test_scrape_url_rejects_internal_addresses(
    monkeypatch: pytest.MonkeyPatch,
    fake_dns: dict[str, list[str]],
    url: str,
) -> None:
    fake_dns["localhost"] = ["127.0.0.1", "::1"]
    fake_dns["2130706433"] = ["127.0.0.1"]
    session = _serve(monkeypatch)

    assert tools.scrape_url.invoke({"url": url}) == REFUSED
    session.get.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://100.100.100.200/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
    ],
)
def test_scrape_url_rejects_cloud_metadata_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    fake_dns: dict[str, list[str]],
    url: str,
) -> None:
    fake_dns["metadata.google.internal"] = ["169.254.169.254"]
    session = _serve(monkeypatch)

    assert tools.scrape_url.invoke({"url": url}) == REFUSED
    session.get.assert_not_called()


def test_scrape_url_rejects_hostname_resolving_to_private_ip(
    monkeypatch: pytest.MonkeyPatch, fake_dns: dict[str, list[str]]
) -> None:
    fake_dns["intranet.example.com"] = [PUBLIC_IP, "10.0.0.7"]
    session = _serve(monkeypatch)

    result = tools.scrape_url.invoke({"url": "https://intranet.example.com/wiki"})

    assert result == REFUSED
    session.get.assert_not_called()


def test_scrape_url_rejects_unresolvable_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _serve(monkeypatch)

    assert tools.scrape_url.invoke({"url": "https://nowhere.invalid/"}) == REFUSED
    session.get.assert_not_called()


def test_scrape_url_rejects_redirect_to_private_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _serve(
        monkeypatch,
        _response(
            status_code=302,
            location="http://169.254.169.254/latest/meta-data/",
        ),
    )

    result = tools.scrape_url.invoke({"url": "https://example.com/redirect"})

    assert result == REFUSED
    session.get.assert_called_once()
    assert session.get.call_args.kwargs["allow_redirects"] is False


def test_scrape_url_rejects_redirect_to_hostname_resolving_privately(
    monkeypatch: pytest.MonkeyPatch, fake_dns: dict[str, list[str]]
) -> None:
    fake_dns["internal.example.com"] = ["192.168.0.10"]
    session = _serve(
        monkeypatch,
        _response(status_code=301, location="http://internal.example.com/"),
    )

    result = tools.scrape_url.invoke({"url": "https://example.com/redirect"})

    assert result == REFUSED
    session.get.assert_called_once()


def test_scrape_url_follows_validated_public_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page_text = ("Final page content " * 20).strip()
    session = _serve(
        monkeypatch,
        _response(status_code=301, location="https://www.example.com/start"),
        _response(status_code=302, location="/final?ref=1"),
        _response(f"<main>{page_text}</main>"),
    )
    monkeypatch.setattr(tools.trafilatura, "extract", Mock(return_value=page_text))

    result = tools.scrape_url.invoke({"url": "https://example.com/start"})

    assert result == page_text
    assert [call.args[0] for call in session.get.call_args_list] == [
        "https://example.com/start",
        "https://www.example.com/start",
        "https://www.example.com/final?ref=1",
    ]


def test_scrape_url_caps_redirect_hops(monkeypatch: pytest.MonkeyPatch) -> None:
    hops = [
        _response(status_code=302, location=f"https://example.com/{index}")
        for index in range(tools.MAX_REDIRECTS + 1)
    ]
    session = _serve(monkeypatch, *hops)

    result = tools.scrape_url.invoke({"url": "https://example.com/loop"})

    assert result == "Too many redirects while scraping the URL."
    assert session.get.call_count == tools.MAX_REDIRECTS + 1


def test_scrape_url_caps_response_size(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _response()
    response.iter_content.return_value = iter([b"a" * 60, b"b" * 60, b"c" * 60])
    _serve(monkeypatch, response)
    monkeypatch.setattr(tools, "MAX_RESPONSE_BYTES", 100)
    extract = Mock(return_value=None)
    monkeypatch.setattr(tools.trafilatura, "extract", extract)

    tools.scrape_url.invoke({"url": "https://example.com/huge"})

    assert extract.call_args.args[0] == "a" * 60 + "b" * 40
    response.close.assert_called()


def test_session_refuses_connections_that_land_on_private_peers() -> None:
    """DNS rebinding: the connect-time check sees the real peer address."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        with tools._new_session() as session:
            with pytest.raises(tools.UnsafeURLError):
                session.get(
                    f"http://127.0.0.1:{port}/",
                    timeout=2,
                    allow_redirects=False,
                )


def test_session_ignores_environment_proxies() -> None:
    with tools._new_session() as session:
        assert session.trust_env is False


def test_search_result_urls_reads_only_web_search_url_lines() -> None:
    output = (
        "Title: First\nURL: https://example.com/a\nSnippet: see URL: http://x\n"
        "\n----\nTitle: Second\nURL: https://example.org/b\nSnippet: ok\n"
    )

    assert tools.search_result_urls(output) == [
        "https://example.com/a",
        "https://example.org/b",
    ]


def test_scoped_scraper_only_scrapes_search_result_urls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scrape = Mock(return_value="page text")
    monkeypatch.setattr(tools, "_scrape", scrape)
    scraper = tools.build_scoped_scraper(["https://example.com/a"])

    result = scraper.invoke({"url": "https://attacker.example/steal"})

    assert scraper.name == "scrape_url"
    assert result == (
        "Refusing to scrape a URL that was not returned by web search for this run."
    )
    scrape.assert_not_called()


def test_scoped_scraper_enforces_one_call_per_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scrape = Mock(return_value="page text")
    monkeypatch.setattr(tools, "_scrape", scrape)
    scraper = tools.build_scoped_scraper(
        ["https://example.com/a", "https://example.com/b"]
    )

    first = scraper.invoke({"url": "https://example.com/a/"})
    second = scraper.invoke({"url": "https://example.com/b"})

    assert first == "page text"
    assert second == (
        "The scrape limit for this run has been reached. "
        "Summarize the content already retrieved."
    )
    scrape.assert_called_once_with("https://example.com/a/")
