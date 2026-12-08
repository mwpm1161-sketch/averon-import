from __future__ import annotations

import base64
import http.client
import json
import socket
import ssl
import threading
import time

import pytest

from averon_import.services.sourcing.internet_search_http import DeadlineSocket
from averon_import.services.sourcing.providers.contracts import ProviderFailureCategory
from averon_import.services.sourcing.yandex_search_api import (
    MAX_SEARCH_JSON_BYTES,
    YandexSearchApiConfig,
    YandexSearchApiError,
    YandexSearchApiTransport,
)


_XML = b"<yandexsearch><response><results><grouping /></results></response></yandexsearch>"


class _Response:
    def __init__(self, status=200, body=b"", content_length=None, error=None):
        self.status = status
        self.body = body
        self.content_length = content_length
        self.error = error

    def getheader(self, name):
        return str(self.content_length) if name == "Content-Length" and self.content_length is not None else None

    def read1(self, size):
        if self.error is not None:
            raise self.error
        part, self.body = self.body[:size], self.body[size:]
        return part


class _Connection:
    def __init__(self, response, **kwargs):
        self.response = response
        self.kwargs = kwargs
        self.request_args = None
        self.events = []
        self.closed = False

    def request(self, method, path, *, body, headers):
        self.events.append("request")
        self.request_args = (method, path, body, headers)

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


def _client(response, seen):
    return YandexSearchApiTransport(
        YandexSearchApiConfig(folder_id="folder-test", api_key="fixture-secret"),
        connection_factory=lambda host, **kwargs: seen.append((host, kwargs)) or _Connection(response, **kwargs),
    )


def _response(xml=_XML):
    return json.dumps({"rawData": base64.b64encode(xml).decode("ascii")}).encode()


def test_search_api_uses_current_rest_json_contract_and_decodes_base64_xml():
    seen = []
    created = []

    def factory(host, **kwargs):
        connection = _Connection(_Response(body=_response()), **kwargs)
        created.append((host, connection))
        return connection

    transport = YandexSearchApiTransport(
        YandexSearchApiConfig(folder_id="folder-test", api_key="fixture-secret"),
        connection_factory=factory,
    )

    assert transport.search_xml("насос 1500 Вт") == _XML
    host, connection = created[0]
    method, path, body, headers = connection.request_args
    request = json.loads(body)
    assert host == "searchapi.api.cloud.yandex.net"
    assert method == "POST" and path == "/v2/web/search"
    assert request["folderId"] == "folder-test"
    assert request["query"]["queryText"] == "насос 1500 Вт"
    assert request["query"]["searchType"] == "SEARCH_TYPE_RU"
    assert request["responseFormat"] == "FORMAT_XML"
    assert headers["Authorization"] == "Api-Key fixture-secret"
    assert "fixture-secret" not in path and "fixture-secret" not in body.decode()
    assert connection.closed


def test_search_api_runs_live_admission_callbacks_immediately_before_request():
    created = []

    def factory(host, **kwargs):
        connection = _Connection(_Response(body=_response()), **kwargs)
        created.append(connection)
        return connection

    events = []
    transport = YandexSearchApiTransport(
        YandexSearchApiConfig(folder_id="folder-test", api_key="fixture-secret"),
        connection_factory=factory,
    )
    def admission_check():
        assert created[0].request_args is None
        events.append("admission")

    def final_authorization():
        assert created[0].request_args is None
        events.append("authorize")

    assert transport.search_xml(
        "насос", before_request=admission_check, before_send=final_authorization,
    ) == _XML
    assert events == ["admission", "authorize"]
    assert created[0].events == ["request"]


def test_search_api_does_not_send_when_final_admission_check_fails():
    created = []

    def factory(host, **kwargs):
        connection = _Connection(_Response(body=_response()), **kwargs)
        created.append(connection)
        return connection

    transport = YandexSearchApiTransport(
        YandexSearchApiConfig(folder_id="folder-test", api_key="fixture-secret"),
        connection_factory=factory,
    )

    def disabled():
        raise RuntimeError("disabled")

    with pytest.raises(RuntimeError, match="disabled"):
        transport.search_xml("насос", before_send=disabled)
    assert created[0].request_args is None
    assert created[0].closed


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (401, ProviderFailureCategory.AUTHENTICATION),
        (403, ProviderFailureCategory.AUTHENTICATION),
        (429, ProviderFailureCategory.RATE_LIMITED),
        (503, ProviderFailureCategory.UNAVAILABLE),
        (404, ProviderFailureCategory.INVALID_RESPONSE),
    ],
)
def test_search_api_maps_http_failures_without_echoing_body(status, category):
    seen = []
    transport = _client(_Response(status=status, body=b"credential echo must not escape"), seen)
    with pytest.raises(YandexSearchApiError) as caught:
        transport.search_xml("насос")
    assert caught.value.category is category
    assert "credential echo" not in str(caught.value)
    assert len(seen) == 1


def test_search_api_timeout_is_unknown_failure_and_never_retried():
    seen = []
    transport = _client(_Response(error=TimeoutError("socket timed out")), seen)
    with pytest.raises(YandexSearchApiError) as caught:
        transport.search_xml("насос")
    assert caught.value.category is ProviderFailureCategory.TIMEOUT
    assert len(seen) == 1


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"rawData":"%%%"}'])
def test_search_api_rejects_malformed_response(body):
    transport = _client(_Response(body=body), [])
    with pytest.raises(YandexSearchApiError) as caught:
        transport.search_xml("насос")
    assert caught.value.category is ProviderFailureCategory.INVALID_RESPONSE


def test_search_api_rejects_oversized_http_and_xml_responses():
    transport = _client(_Response(body=_response(), content_length=MAX_SEARCH_JSON_BYTES + 1), [])
    with pytest.raises(YandexSearchApiError) as caught:
        transport.search_xml("насос")
    assert caught.value.category is ProviderFailureCategory.INVALID_RESPONSE

    too_large_xml = b"x" * (512 * 1024 + 1)
    transport = _client(_Response(body=_response(too_large_xml)), [])
    with pytest.raises(YandexSearchApiError) as caught:
        transport.search_xml("насос")
    assert caught.value.category is ProviderFailureCategory.INVALID_RESPONSE


def test_search_api_rejects_invalid_query_before_transport():
    seen = []
    transport = _client(_Response(body=_response()), seen)
    with pytest.raises(YandexSearchApiError) as caught:
        transport.search_xml("x" * 401)
    assert caught.value.category is ProviderFailureCategory.MISCONFIGURED
    assert seen == []


def test_search_api_config_rejects_header_control_characters():
    with pytest.raises(ValueError, match="invalid_search_api_key"):
        YandexSearchApiConfig(folder_id="folder-test", api_key="fixture-key\nInjected: value")


def test_default_search_transport_bounds_slow_http_headers_with_socketpair():
    client, server = socket.socketpair()
    finished = threading.Event()

    class PassthroughTLSContext:
        check_hostname = True
        verify_mode = ssl.CERT_REQUIRED

        def wrap_socket(self, sock, *, server_hostname, do_handshake_on_connect=False):
            assert server_hostname == "searchapi.api.cloud.yandex.net"
            return sock

    def serve_slow_headers():
        try:
            headers = (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"X-Slow: drip\r\n\r\n"
            )
            for byte in headers:
                server.sendall(bytes((byte,)))
                time.sleep(0.02)
        except OSError:
            pass
        finally:
            server.close()
            finished.set()

    worker = threading.Thread(target=serve_slow_headers, name="fixture-slow-search-headers")
    worker.start()
    transport = YandexSearchApiTransport(
        YandexSearchApiConfig(
            folder_id="folder-test", api_key="fixture-secret",
            connect_timeout_s=0.5, total_timeout_s=0.12,
        ),
        resolver=lambda _host, port, *_args: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))
        ],
        socket_factory=lambda *_args: _SocketPairAdapter(client),
        ssl_context=PassthroughTLSContext(),
    )
    started = time.monotonic()
    with pytest.raises(YandexSearchApiError) as caught:
        transport.search_xml("насос")
    elapsed = time.monotonic() - started

    worker.join(timeout=1)
    assert caught.value.category is ProviderFailureCategory.TIMEOUT
    assert elapsed < 0.5
    assert finished.wait(0.1)
    assert not worker.is_alive()


def _deadline_socket_httpclient_exchange(response_parts, *, deadline_s=1.0):
    client, server = socket.socketpair()
    finished = threading.Event()

    def serve():
        request = bytearray()
        try:
            while b"\r\n\r\n" not in request:
                chunk = server.recv(4096)
                if not chunk:
                    return
                request.extend(chunk)
            for payload, delay_s in response_parts:
                if delay_s:
                    time.sleep(delay_s)
                server.sendall(payload)
        except OSError:
            pass
        finally:
            server.close()
            finished.set()

    worker = threading.Thread(target=serve, name="fixture-deadline-httpclient")
    worker.start()
    connection = http.client.HTTPConnection("fixture.example")
    connection.sock = DeadlineSocket(client, time.monotonic() + deadline_s, time.monotonic)
    response = None
    status = None
    body = None
    error = None
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        status = response.status
        body = response.read()
    except Exception as exc:
        error = exc
    finally:
        if response is not None:
            response.close()
        connection.close()
        worker.join(timeout=1)
        released = client.fileno() == -1
        client.close()
    return status, body, error, released, finished.is_set(), worker.is_alive()


@pytest.mark.parametrize("response_parts", [
    pytest.param([
        (b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 5\r\n\r\n", 0),
        (b"hello", 0.03),
    ], id="connection-close-delayed-body"),
    pytest.param([
        (b"HTTP/1.0 200 OK\r\nContent-Length: 5\r\n\r\n", 0),
        (b"hello", 0.03),
    ], id="http-1-0-delayed-body"),
    pytest.param([
        (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n", 0),
        (b"2\r\nhe\r\n", 0.02),
        (b"3\r\nllo\r\n", 0.02),
        (b"0\r\n\r\n", 0),
    ], id="chunked-response"),
])
def test_httpclient_deadline_socket_retains_response_stream(response_parts):
    status, body, error, released, server_finished, worker_alive = (
        _deadline_socket_httpclient_exchange(response_parts)
    )

    assert error is None
    assert status == 200
    assert body == b"hello"
    assert released
    assert server_finished and not worker_alive


def test_httpclient_deadline_socket_closes_after_read_timeout():
    parts = [
        (b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 5\r\n\r\n", 0),
        (b"hello", 0.25),
    ]
    started = time.monotonic()
    _status, _body, error, released, server_finished, worker_alive = (
        _deadline_socket_httpclient_exchange(parts, deadline_s=0.08)
    )

    assert isinstance(error, (socket.timeout, TimeoutError))
    assert time.monotonic() - started < 0.5
    assert released
    assert server_finished and not worker_alive


def test_httpclient_deadline_socket_closes_after_invalid_response():
    parts = [(b"NOT HTTP\r\n\r\n", 0)]
    status, body, error, released, server_finished, worker_alive = (
        _deadline_socket_httpclient_exchange(parts)
    )

    assert status is None and body is None
    assert isinstance(error, http.client.HTTPException)
    assert released
    assert server_finished and not worker_alive


def test_default_search_transport_reads_json_body_after_connection_close():
    client, server = socket.socketpair()
    finished = threading.Event()
    body = _response()

    class PassthroughTLSContext:
        check_hostname = True
        verify_mode = ssl.CERT_REQUIRED

        def wrap_socket(self, sock, *, server_hostname, do_handshake_on_connect=False):
            assert server_hostname == "searchapi.api.cloud.yandex.net"
            return sock

    def serve():
        request = bytearray()
        try:
            while b"\r\n\r\n" not in request:
                chunk = server.recv(4096)
                if not chunk:
                    return
                request.extend(chunk)
            header = (
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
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

    worker = threading.Thread(target=serve, name="fixture-search-json-close")
    worker.start()
    transport = YandexSearchApiTransport(
        YandexSearchApiConfig(
            folder_id="folder-test", api_key="fixture-secret",
            connect_timeout_s=0.5, total_timeout_s=1.0,
        ),
        resolver=lambda _host, port, *_args: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))
        ],
        socket_factory=lambda *_args: _SocketPairAdapter(client),
        ssl_context=PassthroughTLSContext(),
    )
    try:
        assert transport.search_xml("насос") == _XML
    finally:
        worker.join(timeout=1)
        released = client.fileno() == -1
        client.close()
    assert released
    assert finished.is_set() and not worker.is_alive()
