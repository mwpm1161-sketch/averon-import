"""Bounded synchronous REST transport for the current Yandex Search API v2."""
from __future__ import annotations

import base64
import binascii
import http.client
import json
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from averon_import.services.sourcing.providers.contracts import ProviderFailureCategory


SEARCH_API_HOST = "searchapi.api.cloud.yandex.net"
SEARCH_API_PATH = "/v2/web/search"
MAX_SEARCH_JSON_BYTES = 800_000
MAX_SEARCH_QUERY_LENGTH = 400
MAX_SEARCH_XML_BYTES = 512 * 1024


class YandexSearchApiError(OSError):
    """Safe, value-free API failure suitable for internal outcome mapping."""

    def __init__(self, category: ProviderFailureCategory, status: int | None = None):
        self.category = category
        self.status = status
        super().__init__(category.value)


@dataclass(frozen=True)
class YandexSearchApiConfig:
    folder_id: str
    api_key: str = field(repr=False)
    connect_timeout_s: float = 4.0
    total_timeout_s: float = 12.0
    max_response_bytes: int = MAX_SEARCH_JSON_BYTES

    def __post_init__(self) -> None:
        if not isinstance(self.folder_id, str) or not self.folder_id.strip() or len(self.folder_id) > 50:
            raise ValueError("invalid_search_folder_id")
        if (
            not isinstance(self.api_key, str)
            or not self.api_key.strip()
            or len(self.api_key) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in self.api_key)
        ):
            raise ValueError("invalid_search_api_key")
        if not 0 < self.connect_timeout_s <= 30 or not 0 < self.total_timeout_s <= 60:
            raise ValueError("invalid_search_timeout")
        if not MAX_SEARCH_XML_BYTES < self.max_response_bytes <= 2_000_000:
            raise ValueError("invalid_search_response_limit")


class YandexSearchApiTransport:
    """Direct TLS client. It never uses environment proxies or retries requests."""

    is_live = True

    def __init__(
        self,
        config: YandexSearchApiConfig,
        *,
        connection_factory: Callable[..., Any] = http.client.HTTPSConnection,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._connection_factory = connection_factory
        self._clock = clock

    def search_xml(self, query: str, *, before_request=None, before_send=None) -> bytes:
        if (
            not isinstance(query, str)
            or not query.strip()
            or len(query) > MAX_SEARCH_QUERY_LENGTH
            or len(query.split()) > 40
        ):
            raise YandexSearchApiError(ProviderFailureCategory.MISCONFIGURED)
        payload = {
            "query": {
                "searchType": "SEARCH_TYPE_RU",
                "queryText": query,
                "familyMode": "FAMILY_MODE_MODERATE",
                "page": "0",
                "fixTypoMode": "FIX_TYPO_MODE_ON",
            },
            "groupSpec": {
                "groupMode": "GROUP_MODE_FLAT",
                "groupsOnPage": "20",
                "docsInGroup": "1",
            },
            "folderId": self.config.folder_id.strip(),
            "responseFormat": "FORMAT_XML",
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        deadline = self._clock() + self.config.total_timeout_s
        connection = None
        try:
            connection = self._connection_factory(
                SEARCH_API_HOST,
                timeout=min(self.config.connect_timeout_s, self.config.total_timeout_s),
            )
            if before_request is not None:
                before_request()
            if before_send is not None:
                before_send()
            connection.request(
                "POST",
                SEARCH_API_PATH,
                body=body,
                headers={
                    "Authorization": f"Api-Key {self.config.api_key.strip()}",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "User-Agent": "Averon-Import-Internet-Search/1.0",
                    "Connection": "close",
                },
            )
            response = connection.getresponse()
            status = int(response.status)
            if status != 200:
                raise YandexSearchApiError(_status_category(status), status)
            content_length = response.getheader("Content-Length")
            if content_length is not None:
                try:
                    if int(content_length) > self.config.max_response_bytes:
                        raise YandexSearchApiError(ProviderFailureCategory.INVALID_RESPONSE, status)
                except ValueError as exc:
                    raise YandexSearchApiError(ProviderFailureCategory.INVALID_RESPONSE, status) from exc
            data = _read_bounded_response(
                response,
                connection,
                self.config.max_response_bytes,
                deadline,
                self._clock,
            )
            return _decode_search_response(data)
        except YandexSearchApiError:
            raise
        except (socket.timeout, TimeoutError) as exc:
            raise YandexSearchApiError(ProviderFailureCategory.TIMEOUT) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise YandexSearchApiError(ProviderFailureCategory.TRANSPORT) from exc
        finally:
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass


def _status_category(status: int) -> ProviderFailureCategory:
    if status in {401, 403}:
        return ProviderFailureCategory.AUTHENTICATION
    if status == 429:
        return ProviderFailureCategory.RATE_LIMITED
    if 500 <= status <= 599:
        return ProviderFailureCategory.UNAVAILABLE
    return ProviderFailureCategory.INVALID_RESPONSE


def _read_bounded_response(response, connection, limit: int, deadline: float, clock) -> bytes:
    output = bytearray()
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise YandexSearchApiError(ProviderFailureCategory.TIMEOUT)
        sock = getattr(connection, "sock", None)
        if sock is not None:
            sock.settimeout(remaining)
        chunk = response.read1(min(65536, limit + 1 - len(output)))
        if not chunk:
            return bytes(output)
        output.extend(chunk)
        if len(output) > limit:
            raise YandexSearchApiError(ProviderFailureCategory.INVALID_RESPONSE)


def _decode_search_response(data: bytes) -> bytes:
    try:
        payload = json.loads(data.decode("utf-8"))
        raw_data = payload.get("rawData") if isinstance(payload, dict) else None
        if not isinstance(raw_data, str) or not raw_data or len(raw_data) > ((MAX_SEARCH_XML_BYTES + 2) // 3) * 4:
            raise ValueError("missing_or_oversized_raw_data")
        xml = base64.b64decode(raw_data, validate=True)
        if not xml or len(xml) > MAX_SEARCH_XML_BYTES:
            raise ValueError("invalid_raw_data_size")
        return xml
    except (UnicodeError, json.JSONDecodeError, binascii.Error, ValueError, TypeError) as exc:
        raise YandexSearchApiError(ProviderFailureCategory.INVALID_RESPONSE) from exc
