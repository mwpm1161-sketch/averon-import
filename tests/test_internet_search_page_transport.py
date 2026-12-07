from __future__ import annotations

import gzip
import socket
import ssl

import pytest

from averon_import.services.sourcing.web_page_transport import (
    MAX_PAGE_BODY_BYTES,
    PageDownloadError,
    SafeWebPageTransport,
    _PinnedHTTPConnection,
    _PinnedHTTPSConnection,
    _Target,
)
from averon_import.services.sourcing.internet_search_budget import (
    PageAttemptBudget,
    PageAttemptLimitExceeded,
    SearchExecutionDisabled,
)


_PUBLIC_A = "93.184.216.34"
_PUBLIC_B = "1.1.1.1"
_HTML = b"<html><title>fixture</title></html>"


class _Response:
    def __init__(self, body=b"", *, status=200, headers=None, error=None):
        self.body = body
        self.status = status
        self.headers = {key.casefold(): value for key, value in (headers or {}).items()}
        self.error = error

    def getheader(self, name):
        return self.headers.get(name.casefold())

    def read1(self, size):
        if self.error is not None:
            raise self.error
        chunk, self.body = self.body[:size], self.body[size:]
        return chunk


class _Connection:
    def __init__(self, response):
        self.response = response
        self.request_args = None
        self.closed = False
        self.sock = None

    def request(self, method, target, *, headers):
        self.request_args = (method, target, headers)

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


def _record(family, ip, port):
    sockaddr = (ip, port) if family == socket.AF_INET else (ip, port, 0, 0)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)


def _resolver_for(ip=_PUBLIC_A, family=socket.AF_INET):
    def resolver(host, port, *_args):
        return [_record(family, ip, port)]
    return resolver


def _downloader(responses, *, resolver=None, requests=None, clock=None, **options):
    connections = []
    response_iter = iter(responses)

    def factory(scheme, host, port, target, timeout):
        connection = _Connection(next(response_iter))
        connections.append((scheme, host, port, target, timeout, connection))
        return connection

    def resolver_default(host, port, *_args):
        return [_record(socket.AF_INET, _PUBLIC_A, port)]

    transport = SafeWebPageTransport(
        resolver=resolver or resolver_default,
        connection_factory=factory,
        clock=clock or __import__("time").monotonic,
        **options,
    )
    return transport, connections


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "http://127.0.0.1/",
    "http://10.0.0.1/",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/",
    "http://localhost/",
    "https://user:pass@example.com/",
    "http://example.com:8080/",
])
def test_blocked_url_is_rejected_before_dns_or_connection(url):
    calls = []
    transport = SafeWebPageTransport(
        resolver=lambda *args: calls.append(args),
        connection_factory=lambda *args: calls.append(args),
    )
    with pytest.raises(PageDownloadError):
        transport.page_html(url)
    assert calls == []


def test_dns_with_any_non_public_answer_is_rejected_before_connection():
    records = [_record(socket.AF_INET, _PUBLIC_A, 443), _record(socket.AF_INET, "10.0.0.2", 443)]
    connections = []
    transport = SafeWebPageTransport(
        resolver=lambda *_args: records,
        connection_factory=lambda *args: connections.append(args),
    )
    with pytest.raises(PageDownloadError) as caught:
        transport.page_html("https://supplier.example/item")
    assert caught.value.code == "blocked_address"
    assert connections == []


def test_checked_address_is_pinned_and_not_resolved_again_on_connect():
    lookups = []
    opened = []
    responses = [_Response(_HTML, headers={"Content-Type": "text/html; charset=utf-8"})]

    def resolver(host, port, *_args):
        lookups.append((host, port))
        return [_record(socket.AF_INET, _PUBLIC_A, port)]

    def factory(scheme, host, port, target, timeout):
        opened.append((scheme, host, port, target.ip, target.sockaddr[0]))
        return _Connection(responses.pop())

    transport = SafeWebPageTransport(resolver=resolver, connection_factory=factory)
    assert transport.page_html("https://supplier.example/catalog?q=pump") == _HTML
    assert lookups == [("supplier.example", 443)]
    assert opened == [("https", "supplier.example", 443, _PUBLIC_A, _PUBLIC_A)]


def test_private_redirect_is_rejected_before_second_connection():
    first = _Response(status=302, headers={"Location": "http://127.0.0.1/admin"})
    transport, connections = _downloader([first])
    with pytest.raises(PageDownloadError) as caught:
        transport.page_html("http://supplier.example/item")
    assert caught.value.code == "blocked_address"
    assert len(connections) == 1
    assert all("Authorization" not in item[-1].request_args[2] for item in connections)


def test_each_redirect_host_is_resolved_and_revalidated():
    lookups = []
    records = [
        [_record(socket.AF_INET, _PUBLIC_A, 443)],
        [_record(socket.AF_INET, "192.168.10.8", 443)],
    ]
    first = _Response(status=302, headers={"Location": "https://second.example/item"})
    connections = []

    def resolver(host, port, *_args):
        lookups.append((host, port))
        return records.pop(0)

    def factory(*args):
        connection = _Connection(first)
        connections.append(args)
        return connection

    transport = SafeWebPageTransport(resolver=resolver, connection_factory=factory)
    with pytest.raises(PageDownloadError) as caught:
        transport.page_html("https://first.example/item")
    assert caught.value.code == "blocked_address"
    assert lookups == [("first.example", 443), ("second.example", 443)]
    assert len(connections) == 1


def test_cross_host_redirect_sends_only_fixed_safe_headers():
    first = _Response(status=302, headers={"Location": "https://other.example/item"})
    second = _Response(_HTML, headers={"Content-Type": "application/xhtml+xml"})
    ips = {"first.example": _PUBLIC_A, "other.example": _PUBLIC_B}
    opened = []

    def resolver(host, port, *_args):
        return [_record(socket.AF_INET, ips[host], port)]

    def factory(*args):
        connection = _Connection(first if len(opened) == 0 else second)
        opened.append(connection)
        return connection

    transport = SafeWebPageTransport(resolver=resolver, connection_factory=factory)
    assert transport.page_html("https://first.example/item") == _HTML
    assert len(opened) == 2
    for connection in opened:
        headers = connection.request_args[2]
        assert "Authorization" not in headers
        assert "Cookie" not in headers
        assert set(headers) == {"Host", "User-Agent", "Accept", "Accept-Encoding", "Connection"}


def test_page_download_rejects_non_html_content_and_http_errors():
    for response, code in [
        (_Response(_HTML, headers={"Content-Type": "application/pdf"}), "content_type"),
        (_Response(status=503), "http_status"),
    ]:
        transport, _ = _downloader([response])
        with pytest.raises(PageDownloadError) as caught:
            transport.page_html("https://supplier.example/item")
        assert caught.value.code == code


def test_gzip_body_is_bounded_after_decompression_and_compressed_size_is_bounded():
    expanded = gzip.compress(b"x" * (MAX_PAGE_BODY_BYTES + 1))
    transport, _ = _downloader([_Response(expanded, headers={
        "Content-Type": "text/html", "Content-Encoding": "gzip",
    })])
    with pytest.raises(PageDownloadError) as caught:
        transport.page_html("https://supplier.example/item")
    assert caught.value.code == "decompressed_body_limit"

    transport, _ = _downloader([_Response(b"x" * (512 * 1024 + 1), headers={
        "Content-Type": "text/html",
    })])
    with pytest.raises(PageDownloadError) as caught:
        transport.page_html("https://supplier.example/item")
    assert caught.value.code == "compressed_body_limit"


def test_gzip_valid_body_is_decoded_without_external_resources():
    transport, _ = _downloader([_Response(gzip.compress(_HTML), headers={
        "Content-Type": "text/html", "Content-Encoding": "gzip",
    })])
    assert transport.page_html("https://supplier.example/item") == _HTML


def test_timeout_and_redirect_count_are_fail_closed():
    transport, _ = _downloader([_Response(error=socket.timeout(), headers={"Content-Type": "text/html"})])
    with pytest.raises(PageDownloadError) as caught:
        transport.page_html("https://supplier.example/item")
    assert caught.value.code == "timeout"

    redirects = [_Response(status=302, headers={"Location": "/again"}) for _ in range(4)]
    transport, connections = _downloader(redirects)
    with pytest.raises(PageDownloadError) as caught:
        transport.page_html("https://supplier.example/item")
    assert caught.value.code == "redirect_limit"
    assert len(connections) == 4


def test_redirect_requests_share_the_same_page_attempt_budget():
    first = _Response(status=302, headers={"Location": "/next"})
    second = _Response(_HTML, headers={"Content-Type": "text/html"})
    transport, connections = _downloader([first, second])
    budget = PageAttemptBudget(limit=1)
    with pytest.raises(PageAttemptLimitExceeded):
        transport.page_html("https://supplier.example/item", before_request=budget.reserve_attempt)
    assert budget.count == 1
    assert len(connections) == 1
    assert connections[0][-1].request_args is not None


def test_redirect_is_not_followed_after_source_is_disabled():
    enabled = [True]

    class DisableOnLocation(_Response):
        def getheader(self, name):
            value = super().getheader(name)
            if name.casefold() == "location":
                enabled[0] = False
            return value

    response = DisableOnLocation(status=302, headers={"Location": "/next"})
    transport, connections = _downloader([response, _Response(_HTML)])
    resolved = []

    def resolver(host, port, *_args):
        resolved.append(host)
        return [_record(socket.AF_INET, _PUBLIC_A, port)]

    transport._resolver = resolver

    def require_enabled():
        if not enabled[0]:
            raise SearchExecutionDisabled

    with pytest.raises(SearchExecutionDisabled):
        transport.page_html(
            "https://supplier.example/item",
            before_resolve=require_enabled,
        )
    assert resolved == ["supplier.example"]
    assert len(connections) == 1
    assert connections[0][-1].request_args is not None


def test_page_request_is_not_sent_if_disabled_after_dns_resolution():
    enabled = [True]

    def resolver(host, port, *_args):
        enabled[0] = False
        return [_record(socket.AF_INET, _PUBLIC_A, port)]

    transport, connections = _downloader([_Response(_HTML)], resolver=resolver)

    def require_enabled():
        if not enabled[0]:
            raise SearchExecutionDisabled

    with pytest.raises(SearchExecutionDisabled):
        transport.page_html(
            "https://supplier.example/item",
            before_resolve=require_enabled,
            before_send=require_enabled,
        )
    assert len(connections) == 1
    assert connections[0][-1].request_args is None


def test_failed_connection_consumes_page_attempt_budget():
    budget = PageAttemptBudget(limit=1)

    def fail_connect(*_args):
        raise OSError("fixture connection failure")

    transport = SafeWebPageTransport(
        resolver=_resolver_for(_PUBLIC_A),
        connection_factory=fail_connect,
    )
    with pytest.raises(PageDownloadError):
        transport.page_html("https://supplier.example/item", before_request=budget.reserve_attempt)
    assert budget.count == 1
    with pytest.raises(PageAttemptLimitExceeded):
        transport.page_html("https://supplier.example/other", before_request=budget.reserve_attempt)


def test_https_connection_uses_vetted_ip_and_hostname_verification():
    class FakeSocket:
        def __init__(self):
            self.connected = None
            self.closed = False

        def settimeout(self, _timeout):
            pass

        def connect(self, address):
            self.connected = address

        def close(self):
            self.closed = True

    sock = FakeSocket()
    target = _Target(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, (_PUBLIC_A, 443), _PUBLIC_A)
    conn = _PinnedHTTPConnection("supplier.example", 80, target, timeout=1, socket_factory=lambda *_args: sock)
    conn.connect()
    assert sock.connected == (_PUBLIC_A, 443)

    class FakeTLSContext:
        check_hostname = True
        verify_mode = ssl.CERT_REQUIRED

        def __init__(self):
            self.server_hostname = None

        def wrap_socket(self, raw, *, server_hostname):
            self.server_hostname = server_hostname
            return raw

    sock = FakeSocket()
    context = FakeTLSContext()
    conn = _PinnedHTTPSConnection(
        "supplier.example", 443, target, timeout=1,
        context=context, socket_factory=lambda *_args: sock,
    )
    conn.connect()
    assert sock.connected == (_PUBLIC_A, 443)
    assert context.server_hostname == "supplier.example"

    default_conn = _PinnedHTTPSConnection("supplier.example", 443, target, timeout=1)
    assert default_conn._context.check_hostname is True
    assert default_conn._context.verify_mode == ssl.CERT_REQUIRED
