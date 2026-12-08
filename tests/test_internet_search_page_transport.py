from __future__ import annotations

import gzip
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from averon_import.services.sourcing.web_page_transport import (
    MAX_PAGE_BODY_BYTES,
    PageDownloadError,
    SafeWebPageTransport,
    _PinnedHTTPConnection,
    _PinnedHTTPSConnection,
    _Target,
)
from averon_import.services.sourcing.internet_search_http import DeadlineSocket, connect_deadline_socket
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


class _SocketPairAdapter:
    def __init__(self, sock):
        self._sock = sock

    def connect_ex(self, _address):
        return 0

    def setblocking(self, value):
        self._sock.setblocking(value)

    def settimeout(self, value):
        self._sock.settimeout(value)

    def send(self, data, flags=0):
        return self._sock.send(data, flags)

    def recv_into(self, buffer, nbytes=0, flags=0):
        if not nbytes:
            return self._sock.recv_into(buffer)
        return self._sock.recv_into(buffer, nbytes, flags)

    def fileno(self):
        return self._sock.fileno()

    def close(self):
        self._sock.close()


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


def test_slow_drip_http_headers_obey_absolute_page_deadline():
    client, server = socket.socketpair()
    finished = threading.Event()

    def serve_slow_headers():
        try:
            header = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nX-Slow: drip\r\n\r\n"
            for byte in header:
                server.sendall(bytes((byte,)))
                time.sleep(0.02)
            server.sendall(_HTML)
        except OSError:
            pass
        finally:
            server.close()
            finished.set()

    worker = threading.Thread(target=serve_slow_headers, name="fixture-slow-http-headers")
    worker.start()
    transport = SafeWebPageTransport(
        resolver=_resolver_for(),
        socket_factory=lambda *_args: _SocketPairAdapter(client),
        total_timeout_s=0.12,
        connect_timeout_s=0.5,
    )
    started = time.monotonic()
    with pytest.raises(PageDownloadError) as caught:
        transport.page_html("http://supplier.example/item")
    elapsed = time.monotonic() - started

    worker.join(timeout=1)
    assert caught.value.code == "timeout"
    assert elapsed < 0.5
    assert finished.wait(0.1)
    assert not worker.is_alive()


def test_dns_timeout_returns_by_deadline_and_does_not_open_a_socket():
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_resolver(host, port, *_args):
        entered.set()
        release.wait(1)
        finished.set()
        return [_record(socket.AF_INET, _PUBLIC_A, port)]

    transport = SafeWebPageTransport(
        resolver=slow_resolver,
        socket_factory=lambda *_args: pytest.fail("socket opened after DNS deadline"),
        total_timeout_s=0.06,
    )
    started = time.monotonic()
    with pytest.raises(PageDownloadError) as caught:
        transport.page_html("https://supplier.example/item")
    elapsed = time.monotonic() - started

    assert entered.wait(0.1)
    assert caught.value.code == "timeout"
    assert elapsed < 0.5
    release.set()
    assert finished.wait(0.5)


def test_tls_handshake_wait_is_bounded_by_absolute_deadline():
    client, server = socket.socketpair()

    class SlowTLS:
        def __init__(self, sock):
            self.sock = sock

        def setblocking(self, value):
            self.sock.setblocking(value)

        def fileno(self):
            return self.sock.fileno()

        def do_handshake(self):
            raise ssl.SSLWantReadError(ssl.SSL_ERROR_WANT_READ, "fixture wants read")

        def close(self):
            self.sock.close()

    class Context:
        def wrap_socket(self, sock, *, server_hostname, do_handshake_on_connect=False):
            assert server_hostname == "supplier.example"
            return SlowTLS(sock)

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        connect_deadline_socket(
            _SocketPairAdapter(client), (_PUBLIC_A, 443), host="supplier.example",
            deadline=started + 0.06, connect_timeout_s=0.5, clock=time.monotonic,
            tls_context=Context(),
        )
    elapsed = time.monotonic() - started
    server.close()
    assert elapsed < 0.5


def test_slow_socket_send_obeys_absolute_deadline():
    now = [0.0]

    class SlowSendSocket:
        def settimeout(self, _timeout):
            return None

        def send(self, data, _flags=0):
            now[0] += 0.04
            return min(1, len(data))

    wrapped = DeadlineSocket(SlowSendSocket(), 0.1, lambda: now[0])
    with pytest.raises(socket.timeout):
        wrapped.sendall(b"slow")
    assert now[0] >= 0.1


def test_page_download_reports_final_redirect_url():
    target_url = "https://supplier.example/final/item"
    transport, _ = _downloader([
        _Response(status=302, headers={"Location": "/final/item"}),
        _Response(_HTML, headers={"Content-Type": "text/html"}),
    ])

    result = transport.page_html_result("https://supplier.example/start")

    assert result.body == _HTML
    assert result.final_url == target_url


def test_redirect_target_host_is_serialized_across_distinct_origins():
    redirect_barrier = threading.Barrier(2)
    entered_shared = threading.Event()
    release_shared = threading.Event()
    lock = threading.Lock()
    active_shared = 0
    maximum_shared = 0

    class RedirectResponse(_Response):
        def getheader(self, name):
            if name.casefold() == "location":
                redirect_barrier.wait(timeout=2)
            return super().getheader(name)

    class SharedResponse(_Response):
        def read1(self, size):
            entered_shared.set()
            release_shared.wait(1)
            return super().read1(size)

    class CountedConnection(_Connection):
        def close(self):
            nonlocal active_shared
            super().close()
            with lock:
                active_shared -= 1

    def factory(_scheme, host, _port, _target, _timeout):
        nonlocal active_shared, maximum_shared
        if host != "shared.example":
            return _Connection(RedirectResponse(status=302, headers={
                "Location": "https://shared.example/final",
            }))
        with lock:
            active_shared += 1
            maximum_shared = max(maximum_shared, active_shared)
        return CountedConnection(SharedResponse(_HTML, headers={"Content-Type": "text/html"}))

    transport = SafeWebPageTransport(
        resolver=_resolver_for(), connection_factory=factory, total_timeout_s=3,
    )
    release_worker = threading.Thread(
        target=lambda: (entered_shared.wait(1), time.sleep(0.05), release_shared.set()),
        name="fixture-release-shared-host",
    )
    release_worker.start()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda url: transport.page_html_result(url),
            ["https://origin-a.example/start", "https://origin-b.example/start"],
        ))
    release_worker.join(timeout=1)

    assert all(result.final_url == "https://shared.example/final" for result in results)
    assert maximum_shared == 1
    assert active_shared == 0
    assert transport._host_locks == {}


def test_cross_host_redirect_cycle_finishes_without_lock_deadlock():
    connections = []

    def factory(_scheme, host, _port, _target, _timeout):
        connections.append(host)
        target = "b.example" if host == "a.example" else "a.example"
        return _Connection(_Response(status=302, headers={"Location": f"https://{target}/again"}))

    transport = SafeWebPageTransport(resolver=_resolver_for(), connection_factory=factory)
    with pytest.raises(PageDownloadError) as caught:
        transport.page_html("https://a.example/start")

    assert caught.value.code == "redirect_limit"
    assert connections == ["a.example", "b.example", "a.example", "b.example"]
    assert transport._host_locks == {}


def test_page_transport_reads_html_body_after_connection_close():
    client, server = socket.socketpair()
    finished = threading.Event()
    body = _HTML

    def serve():
        request = bytearray()
        try:
            while b"\r\n\r\n" not in request:
                chunk = server.recv(4096)
                if not chunk:
                    return
                request.extend(chunk)
            header = (
                b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                + f"Content-Length: {len(body)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
            )
            server.sendall(header)
            time.sleep(0.03)
            server.sendall(body)
        except OSError:
            pass
        finally:
            server.close()
            finished.set()

    worker = threading.Thread(target=serve, name="fixture-html-close-body")
    worker.start()
    transport = SafeWebPageTransport(
        resolver=_resolver_for(),
        socket_factory=lambda *_args: _SocketPairAdapter(client),
        connect_timeout_s=0.5,
        total_timeout_s=1.0,
    )
    try:
        assert transport.page_html("http://supplier.example/item") == body
    finally:
        worker.join(timeout=1)
        released = client.fileno() == -1
        client.close()
    assert released
    assert finished.is_set() and not worker.is_alive()
