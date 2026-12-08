"""SSRF-resistant, bounded downloader for untrusted search-result URLs."""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote, urljoin, urlsplit

from averon_import.services.sourcing.internet_search_http import (
    BoundedResolutionError,
    NetworkTarget as _Target,
    connect_deadline_socket,
    resolve_public_target,
)


MAX_PAGE_BODY_BYTES = 512 * 1024
MAX_PAGE_REDIRECTS = 3
MAX_COMPRESSED_BODY_BYTES = 512 * 1024
PAGE_CONNECT_TIMEOUT_S = 4.0
PAGE_TOTAL_TIMEOUT_S = 15.0
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})


class PageDownloadError(OSError):
    """Value-free page transport error; never contains an untrusted URL or body."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class PageHtmlResult:
    body: bytes
    final_url: str


@dataclass
class _HostLockEntry:
    lock: threading.Lock
    users: int = 0


def _is_public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return False
    return bool(
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_reserved
        and not address.is_multicast
        and not address.is_unspecified
    )


def _parse_public_url(value: object) -> tuple[Any, str, int, str]:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(ord(char) <= 32 or ord(char) == 127 or char == "\\" for char in value)
    ):
        raise PageDownloadError("invalid_url")
    try:
        parts = urlsplit(value)
        scheme = parts.scheme.casefold()
        raw_host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise PageDownloadError("invalid_url") from exc
    if (
        scheme not in {"http", "https"}
        or not parts.netloc
        or raw_host is None
        or parts.username is not None
        or parts.password is not None
        or "%" in raw_host
    ):
        raise PageDownloadError("invalid_url")
    try:
        host = raw_host.encode("idna").decode("ascii").casefold().rstrip(".")
    except UnicodeError as exc:
        raise PageDownloadError("invalid_url") from exc
    if not host or host == "localhost" or host.endswith((".localhost", ".local")):
        raise PageDownloadError("blocked_host")
    default_port = 443 if scheme == "https" else 80
    selected_port = port or default_port
    # Nonstandard ports are unnecessary for ordinary web pages and can expose
    # unrelated services on otherwise-public hosts.
    if selected_port != default_port:
        raise PageDownloadError("blocked_port")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not _is_public_address(str(literal)):
        raise PageDownloadError("blocked_address")
    return parts, scheme, selected_port, host


def _resolve_target(host: str, port: int, deadline: float, clock: Callable[[], float], resolver) -> _Target:
    try:
        return resolve_public_target(host, port, deadline, clock, resolver)
    except TimeoutError as exc:
        raise PageDownloadError("timeout") from exc
    except BoundedResolutionError as exc:
        raise PageDownloadError(exc.code) from exc


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(
        self, host: str, port: int, target: _Target, *, timeout: float,
        socket_factory=socket.socket, deadline: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        super().__init__(host, port, timeout=timeout)
        self._target = target
        self._socket_factory = socket_factory
        self._deadline = deadline if deadline is not None else clock() + timeout
        self._clock = clock

    def connect(self) -> None:
        if self._tunnel_host:
            raise OSError("proxy_tunnel_forbidden")
        sock = self._socket_factory(self._target.family, self._target.socktype, self._target.proto)
        try:
            self.sock = connect_deadline_socket(
                sock, self._target.sockaddr, host=self.host,
                deadline=self._deadline, connect_timeout_s=float(self.timeout),
                clock=self._clock,
            )
        except Exception:
            sock.close()
            raise


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self, host: str, port: int, target: _Target, *, timeout: float,
        context: ssl.SSLContext | None = None, socket_factory=socket.socket,
        deadline: float | None = None, clock: Callable[[], float] = time.monotonic,
    ):
        super().__init__(host, port, timeout=timeout, context=context or ssl.create_default_context())
        self._target = target
        self._socket_factory = socket_factory
        self._deadline = deadline if deadline is not None else clock() + timeout
        self._clock = clock

    def connect(self) -> None:
        if self._tunnel_host:
            raise OSError("proxy_tunnel_forbidden")
        sock = self._socket_factory(self._target.family, self._target.socktype, self._target.proto)
        try:
            self.sock = connect_deadline_socket(
                sock, self._target.sockaddr, host=self.host,
                deadline=self._deadline, connect_timeout_s=float(self.timeout),
                clock=self._clock, tls_context=self._context,
            )
        except Exception:
            sock.close()
            raise


class SafeWebPageTransport:
    """Fetch one HTML page without proxy use, redirects, or decompression escapes."""

    is_live = True

    def __init__(
        self,
        *,
        resolver=socket.getaddrinfo,
        connection_factory=None,
        socket_factory=socket.socket,
        clock: Callable[[], float] = time.monotonic,
        connect_timeout_s: float = PAGE_CONNECT_TIMEOUT_S,
        total_timeout_s: float = PAGE_TOTAL_TIMEOUT_S,
        max_body_bytes: int = MAX_PAGE_BODY_BYTES,
        max_redirects: int = MAX_PAGE_REDIRECTS,
    ) -> None:
        if not 0 < connect_timeout_s <= 30 or not 0 < total_timeout_s <= 60:
            raise ValueError("invalid_page_timeout")
        if not 1024 <= max_body_bytes <= MAX_PAGE_BODY_BYTES:
            raise ValueError("invalid_page_body_limit")
        if not 0 <= max_redirects <= MAX_PAGE_REDIRECTS:
            raise ValueError("invalid_page_redirect_limit")
        self._resolver = resolver
        self._connection_factory = connection_factory
        self._socket_factory = socket_factory
        self._clock = clock
        self.connect_timeout_s = connect_timeout_s
        self.total_timeout_s = total_timeout_s
        self.max_body_bytes = max_body_bytes
        self.max_redirects = max_redirects
        self._host_locks: dict[str, _HostLockEntry] = {}
        self._host_locks_guard = threading.Lock()

    def page_html(
        self, url: str, *, before_resolve: Callable[[], None] | None = None,
        before_request: Callable[[], None] | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> bytes:
        return self.page_html_result(
            url, before_resolve=before_resolve, before_request=before_request,
            before_send=before_send,
        ).body

    def page_html_result(
        self, url: str, *, before_resolve: Callable[[], None] | None = None,
        before_request: Callable[[], None] | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> PageHtmlResult:
        deadline = self._clock() + self.total_timeout_s
        current_url = url
        for redirect_count in range(self.max_redirects + 1):
            parts, scheme, port, host = _parse_public_url(current_url)
            host_entry = self._acquire_host_lock(host, deadline)
            connection = None
            response = None
            try:
                if before_resolve is not None:
                    before_resolve()
                target = _resolve_target(host, port, deadline, self._clock, self._resolver)
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise PageDownloadError("timeout")
                # Count the page/redirect attempt before opening a socket. A
                # connection failure is still an attempt and must consume the
                # same per-run allowance as a successful response.
                if before_request is not None:
                    before_request()
                connection = self._open_connection(
                    scheme, host, port, target, min(self.connect_timeout_s, remaining), deadline,
                )
                request_target = _request_target(parts)
                host_header = f"[{host}]" if ":" in host else host
                if before_send is not None:
                    before_send()
                _request(connection, request_target, host_header)
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise PageDownloadError("timeout")
                if getattr(connection, "sock", None) is not None:
                    connection.sock.settimeout(remaining)
                response = connection.getresponse()
                status = int(response.status)
                if status in _REDIRECT_CODES:
                    location = response.getheader("Location")
                    if not location or redirect_count >= self.max_redirects:
                        raise PageDownloadError("redirect_limit")
                    next_url = urljoin(current_url, location)
                    # Do not silently downgrade authenticated/secured browsing.
                    if scheme == "https" and urlsplit(next_url).scheme.casefold() == "http":
                        raise PageDownloadError("blocked_redirect")
                    current_url = next_url
                    continue
                if status != 200:
                    raise PageDownloadError("http_status")
                content_type = str(response.getheader("Content-Type") or "").split(";", 1)[0].strip().casefold()
                if content_type not in {"text/html", "application/xhtml+xml"}:
                    raise PageDownloadError("content_type")
                content_length = response.getheader("Content-Length")
                if content_length is not None:
                    try:
                        if int(content_length) < 0 or int(content_length) > MAX_COMPRESSED_BODY_BYTES:
                            raise PageDownloadError("compressed_body_limit")
                    except ValueError as exc:
                        raise PageDownloadError("invalid_content_length") from exc
                body = _read_page_body(
                    response,
                    connection,
                    deadline=deadline,
                    clock=self._clock,
                    max_body_bytes=self.max_body_bytes,
                )
                return PageHtmlResult(body=body, final_url=current_url)
            except PageDownloadError:
                raise
            except (socket.timeout, TimeoutError) as exc:
                raise PageDownloadError("timeout") from exc
            except (OSError, http.client.HTTPException, ssl.SSLError) as exc:
                raise PageDownloadError("transport") from exc
            finally:
                if response is not None:
                    try:
                        response.close()
                    except Exception:
                        pass
                if connection is not None:
                    try:
                        connection.close()
                    except Exception:
                        pass
                self._release_host_lock(host, host_entry)
        raise PageDownloadError("redirect_limit")

    def _acquire_host_lock(self, host: str, deadline: float) -> _HostLockEntry:
        with self._host_locks_guard:
            entry = self._host_locks.get(host)
            if entry is None:
                entry = _HostLockEntry(threading.Lock())
                self._host_locks[host] = entry
            entry.users += 1
        remaining = deadline - self._clock()
        if remaining <= 0 or not entry.lock.acquire(timeout=max(0.0, remaining)):
            self._retire_host_lock(host, entry)
            raise PageDownloadError("timeout")
        return entry

    def _retire_host_lock(self, host: str, entry: _HostLockEntry) -> None:
        with self._host_locks_guard:
            entry.users -= 1
            if entry.users == 0 and self._host_locks.get(host) is entry:
                del self._host_locks[host]

    def _release_host_lock(self, host: str, entry: _HostLockEntry) -> None:
        entry.lock.release()
        self._retire_host_lock(host, entry)

    def _open_connection(
        self, scheme: str, host: str, port: int, target: _Target, timeout: float, deadline: float,
    ):
        if self._connection_factory is not None:
            return self._connection_factory(scheme, host, port, target, timeout)
        if scheme == "https":
            return _PinnedHTTPSConnection(
                host, port, target, timeout=timeout, socket_factory=self._socket_factory,
                deadline=deadline, clock=self._clock,
            )
        return _PinnedHTTPConnection(
            host, port, target, timeout=timeout, socket_factory=self._socket_factory,
            deadline=deadline, clock=self._clock,
        )


def _request_target(parts) -> str:
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="=&?/%:@!$'()*+,;=-._~")
    return f"{path}?{query}" if query else path


def _request(connection, target: str, host_header: str):
    connection.request(
        "GET",
        target,
        headers={
            "Host": host_header,
            "User-Agent": "Averon-Import-Internet-Search/1.0",
            "Accept": "text/html, application/xhtml+xml",
            "Accept-Encoding": "gzip, identity",
            "Connection": "close",
        },
    )
    return None


def _read_page_body(response, connection, *, deadline: float, clock, max_body_bytes: int) -> bytes:
    encoding = str(response.getheader("Content-Encoding") or "identity").strip().casefold()
    if encoding not in {"", "identity", "gzip"}:
        raise PageDownloadError("content_encoding")
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    body = bytearray()
    compressed_size = 0
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise PageDownloadError("timeout")
        sock = getattr(connection, "sock", None)
        if sock is not None:
            sock.settimeout(remaining)
        chunk = response.read1(min(65536, MAX_COMPRESSED_BODY_BYTES + 1 - compressed_size))
        if not chunk:
            break
        compressed_size += len(chunk)
        if compressed_size > MAX_COMPRESSED_BODY_BYTES:
            raise PageDownloadError("compressed_body_limit")
        if decompressor is None:
            body.extend(chunk)
        else:
            pending = chunk
            while pending:
                allowance = max_body_bytes + 1 - len(body)
                if allowance <= 0:
                    raise PageDownloadError("decompressed_body_limit")
                try:
                    decoded = decompressor.decompress(pending, allowance)
                except zlib.error as exc:
                    raise PageDownloadError("invalid_compressed_body") from exc
                body.extend(decoded)
                if len(body) > max_body_bytes:
                    raise PageDownloadError("decompressed_body_limit")
                pending = decompressor.unconsumed_tail
        if len(body) > max_body_bytes:
            raise PageDownloadError("decompressed_body_limit")
    if decompressor is not None and (not decompressor.eof or decompressor.unused_data):
        raise PageDownloadError("invalid_compressed_body")
    return bytes(body)
