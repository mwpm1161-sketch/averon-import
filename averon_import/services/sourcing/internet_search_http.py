"""Shared absolute-deadline primitives for the two Search Lite transports."""
from __future__ import annotations

import concurrent.futures
import errno
import ipaddress
import io
import select
import socket
import ssl
import stat
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable


_DNS_WORKERS = 3
_DNS_POOL = concurrent.futures.ThreadPoolExecutor(
    max_workers=_DNS_WORKERS, thread_name_prefix="averon-search-dns",
)
_DNS_CAPACITY = threading.BoundedSemaphore(_DNS_WORKERS)
_CONNECT_PENDING = {
    errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY,
    getattr(errno, "EINTR", 4), 10035, 10036, 10037,
}


class BoundedResolutionError(OSError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class NetworkTarget:
    family: int
    socktype: int
    proto: int
    sockaddr: tuple[Any, ...]
    ip: str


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


def resolve_public_target(
    host: str, port: int, deadline: float, clock: Callable[[], float], resolver,
) -> NetworkTarget:
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError("operation deadline exceeded")
    if not _DNS_CAPACITY.acquire(blocking=False):
        raise BoundedResolutionError("dns_busy")
    try:
        try:
            future = _DNS_POOL.submit(
                resolver, host, port, socket.AF_UNSPEC, socket.SOCK_STREAM, socket.IPPROTO_TCP,
            )
        except Exception:
            _DNS_CAPACITY.release()
            raise
        future.add_done_callback(lambda _future: _DNS_CAPACITY.release())
        try:
            records = future.result(timeout=remaining)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise TimeoutError("operation deadline exceeded") from exc
        except OSError as exc:
            raise BoundedResolutionError("dns_error") from exc
    except BoundedResolutionError:
        raise
    if clock() >= deadline:
        raise TimeoutError("operation deadline exceeded")
    if not records:
        raise BoundedResolutionError("dns_error")
    targets: list[NetworkTarget] = []
    for family, socktype, proto, _canonname, sockaddr in records:
        ip = str(sockaddr[0])
        if family not in {socket.AF_INET, socket.AF_INET6} or not _is_public_address(ip):
            raise BoundedResolutionError("blocked_address")
        targets.append(NetworkTarget(family, socktype, proto, tuple(sockaddr), ip))
    if not targets:
        raise BoundedResolutionError("dns_error")
    return targets[0]


def _wait_for_socket(sock, *, readable: bool, writable: bool, deadline: float, clock) -> None:
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError("operation deadline exceeded")
    try:
        ready_read, ready_write, ready_error = select.select(
            [sock] if readable else [], [sock] if writable else [], [sock], remaining,
        )
    except (OSError, ValueError) as exc:
        raise OSError("socket wait failed") from exc
    if ready_error:
        raise OSError("socket connection failed")
    if not ready_read and not ready_write:
        raise TimeoutError("operation deadline exceeded")


def _connect_socket(sock, address, *, deadline: float, connect_timeout_s: float, clock) -> None:
    phase_deadline = min(deadline, clock() + connect_timeout_s)
    remaining = phase_deadline - clock()
    if remaining <= 0:
        raise TimeoutError("operation deadline exceeded")
    if not hasattr(sock, "connect_ex") or not hasattr(sock, "setblocking"):
        sock.settimeout(remaining)
        sock.connect(address)
        return
    sock.setblocking(False)
    result = sock.connect_ex(address)
    if result in _CONNECT_PENDING:
        _wait_for_socket(
            sock, readable=False, writable=True, deadline=phase_deadline, clock=clock,
        )
        result = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
    if result not in (0, errno.EISCONN, getattr(errno, "EISCONN", 106)):
        raise OSError(result, "socket connection failed")


def _tls_handshake(sock, context, host: str, *, deadline: float, connect_timeout_s: float, clock):
    phase_deadline = min(deadline, clock() + connect_timeout_s)
    try:
        wrapped = context.wrap_socket(
            sock, server_hostname=host, do_handshake_on_connect=False,
        )
    except TypeError:
        # Lightweight test contexts may implement only the hostname argument.
        wrapped = context.wrap_socket(sock, server_hostname=host)
    if not hasattr(wrapped, "do_handshake"):
        return wrapped
    wrapped.setblocking(False)
    while True:
        if clock() >= phase_deadline:
            raise TimeoutError("TLS handshake deadline exceeded")
        try:
            wrapped.do_handshake()
            break
        except ssl.SSLWantReadError:
            _wait_for_socket(
                wrapped, readable=True, writable=False, deadline=phase_deadline, clock=clock,
            )
        except ssl.SSLWantWriteError:
            _wait_for_socket(
                wrapped, readable=False, writable=True, deadline=phase_deadline, clock=clock,
            )
    wrapped.setblocking(True)
    return wrapped


def connect_deadline_socket(
    sock, address, *, host: str, deadline: float, connect_timeout_s: float,
    clock: Callable[[], float], tls_context: ssl.SSLContext | None = None,
):
    active = sock
    try:
        _connect_socket(
            active, address, deadline=deadline,
            connect_timeout_s=connect_timeout_s, clock=clock,
        )
        if tls_context is not None:
            active = _tls_handshake(
                active, tls_context, host, deadline=deadline,
                connect_timeout_s=connect_timeout_s, clock=clock,
            )
        if hasattr(active, "setblocking"):
            active.setblocking(True)
        return DeadlineSocket(active, deadline, clock)
    except Exception:
        try:
            active.close()
        except Exception:
            pass
        if active is not sock:
            try:
                sock.close()
            except Exception:
                pass
        raise


class _DeadlineSocketState:
    """Share the physical socket until both connection and file stream close."""

    def __init__(self, sock):
        self.sock = sock
        self._lock = threading.Lock()
        self._references = 1  # DeadlineSocket connection reference.
        self._closed = False

    def retain(self) -> None:
        with self._lock:
            if self._closed:
                raise OSError("socket is closed")
            self._references += 1

    def release(self) -> None:
        sock = None
        with self._lock:
            if self._references <= 0:
                return
            self._references -= 1
            if self._references == 0:
                self._closed = True
                sock = self.sock
        if sock is not None:
            sock.close()


class _DeadlineSocketReader(io.RawIOBase):
    def __init__(self, state: _DeadlineSocketState, deadline: float, clock):
        super().__init__()
        self._state = state
        self._deadline = deadline
        self._clock = clock
        self._released = False
        self._state.retain()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        if self.closed:
            return 0
        remaining = self._deadline - self._clock()
        if remaining <= 0:
            raise socket.timeout("operation deadline exceeded")
        self._state.sock.settimeout(remaining)
        try:
            return self._state.sock.recv_into(buffer)
        except (socket.timeout, TimeoutError) as exc:
            raise socket.timeout("operation deadline exceeded") from exc

    def close(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            super().close()
        finally:
            self._state.release()


class DeadlineSocket:
    """Socket facade with an absolute deadline and shared file/socket lifetime."""

    def __init__(self, sock, deadline: float, clock: Callable[[], float]):
        self._sock = sock
        self._state = _DeadlineSocketState(sock)
        self._deadline = deadline
        self._clock = clock
        self._connection_released = False

    def _remaining(self) -> float:
        remaining = self._deadline - self._clock()
        if remaining <= 0:
            raise socket.timeout("operation deadline exceeded")
        return remaining

    def settimeout(self, _timeout) -> None:
        self._sock.settimeout(self._remaining())

    def sendall(self, data, flags=0) -> None:
        view = memoryview(data)
        while view:
            self._sock.settimeout(self._remaining())
            try:
                sent = self._sock.send(view, flags)
            except TypeError:
                sent = self._sock.send(view)
            if sent <= 0:
                raise OSError("socket closed during send")
            view = view[sent:]

    def send(self, data, flags=0):
        self._sock.settimeout(self._remaining())
        try:
            return self._sock.send(data, flags)
        except TypeError:
            return self._sock.send(data)

    def recv(self, size, flags=0):
        self._sock.settimeout(self._remaining())
        try:
            return self._sock.recv(size, flags)
        except TypeError:
            return self._sock.recv(size)

    def recv_into(self, buffer, nbytes=0, flags=0):
        self._sock.settimeout(self._remaining())
        try:
            return self._sock.recv_into(buffer, nbytes, flags)
        except TypeError:
            return self._sock.recv_into(buffer, nbytes or len(buffer))

    def makefile(self, mode="rb", buffering=-1):
        if mode not in {"rb", "r"}:
            raise ValueError("deadline socket supports read-only makefile")
        raw = _DeadlineSocketReader(self._state, self._deadline, self._clock)
        size = io.DEFAULT_BUFFER_SIZE if buffering is None or buffering < 0 else max(1, buffering)
        try:
            return io.BufferedReader(raw, buffer_size=size)
        except Exception:
            raw.close()
            raise

    def close(self) -> None:
        if self._connection_released:
            return
        self._connection_released = True
        self._state.release()

    def fileno(self) -> int:
        return self._sock.fileno()

    def __getattr__(self, name: str):
        return getattr(self._sock, name)
