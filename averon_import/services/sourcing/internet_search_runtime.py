"""Fail-closed composition for the optional Internet Search Lite runtime."""
from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any, Callable

from averon_import.services.secrets import (
    SystemdSearchCredentialStore,
    YANDEX_SEARCH_API_KEY,
)
from averon_import.services.sourcing.internet_search_budget import SearchOperationBudget
from averon_import.services.sourcing.web_page_transport import SafeWebPageTransport
from averon_import.services.sourcing.yandex_search_api import (
    YandexSearchApiConfig,
    YandexSearchApiTransport,
)


@dataclass(frozen=True)
class InternetSearchReadiness:
    """Value-free admin status; the credential itself never leaves composition."""

    status: str
    server_gate_enabled: bool
    feature_enabled: bool
    folder_id_configured: bool
    search_api_key_configured: bool
    search_api_key_source: str
    search_api_key_writable: bool
    secure_secret_store: bool
    daily_search_operation_limit: int
    runtime_available: bool
    _api_key: str | None = field(default=None, repr=False, compare=False)

    def public(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "server_gate_enabled": self.server_gate_enabled,
            "feature_enabled": self.feature_enabled,
            "folder_id_configured": self.folder_id_configured,
            "search_api_key_configured": self.search_api_key_configured,
            "search_api_key_source": self.search_api_key_source,
            "search_api_key_writable": self.search_api_key_writable,
            "secure_secret_store": self.secure_secret_store,
            "daily_search_operation_limit": self.daily_search_operation_limit,
            "runtime_available": self.runtime_available,
        }


class YandexInternetWebTransport:
    """Join the fixed Yandex search endpoint with the SSRF-safe page fetcher."""

    is_live = True

    def __init__(self, search: YandexSearchApiTransport, pages: SafeWebPageTransport):
        self._search = search
        self._pages = pages

    def search_xml(self, query: str, *, before_request=None, before_send=None) -> bytes:
        return self._search.search_xml(
            query, before_request=before_request, before_send=before_send,
        )

    def page_html(self, url: str, *, before_resolve=None, before_request=None, before_send=None) -> bytes:
        return self._pages.page_html(
            url, before_resolve=before_resolve, before_request=before_request,
            before_send=before_send,
        )

    def page_html_result(self, url: str, *, before_resolve=None, before_request=None, before_send=None):
        return self._pages.page_html_result(
            url, before_resolve=before_resolve, before_request=before_request,
            before_send=before_send,
        )


def _systemd_search_credential_store() -> SystemdSearchCredentialStore | None:
    """Use only the systemd credential directory, never a generic env key."""
    if os.name == "nt":
        return None
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        return None
    return SystemdSearchCredentialStore(directory)


def _search_api_secret_source(secret_store: Any):
    if getattr(secret_store, "is_insecure", None) is False:
        return (
            secret_store,
            str(getattr(secret_store, "backend_name", "protected-secret-store")),
            True,
            True,
        )
    systemd_store = _systemd_search_credential_store()
    if systemd_store is not None:
        return systemd_store, systemd_store.backend_name, True, False
    return None, "unsupported", False, False


def _readiness(settings: Any, secret_store: Any, *, server_gate_enabled: bool) -> InternetSearchReadiness:
    try:
        feature = settings.sourcing.internet_search
        folder_id = str(settings.yandex.folder_id or "").strip()
        feature_enabled = feature.enabled is True
        daily_limit = int(feature.daily_search_operation_limit)
        try:
            search_secret_store, secret_source, secret_store_secure, secret_writable = (
                _search_api_secret_source(secret_store)
            )
        except Exception:
            api_key = None
            secret_error = True
            search_secret_store = None
            secret_source = "systemd-credential" if os.environ.get("CREDENTIALS_DIRECTORY") else "unsupported"
            secret_store_secure = secret_source == "systemd-credential"
            secret_writable = False
        else:
            try:
                api_key = search_secret_store.get(YANDEX_SEARCH_API_KEY) if search_secret_store else None
            except Exception:
                api_key = None
                secret_error = True
            else:
                secret_error = False
        api_key = api_key.strip() if isinstance(api_key, str) else None
    except Exception:
        return InternetSearchReadiness(
            status="configuration_error",
            server_gate_enabled=server_gate_enabled,
            feature_enabled=False,
            folder_id_configured=False,
            search_api_key_configured=False,
            search_api_key_source="unsupported",
            search_api_key_writable=False,
            secure_secret_store=False,
            daily_search_operation_limit=0,
            runtime_available=False,
        )

    if not feature_enabled:
        status = "disabled"
    elif not server_gate_enabled:
        status = "server_gate_off"
    elif secret_error:
        status = "secret_store_error"
    elif not secret_store_secure:
        status = "search_api_key_backend_unsupported"
    elif not api_key:
        status = "search_api_key_missing"
    elif not folder_id:
        status = "folder_id_missing"
    elif daily_limit <= 0:
        status = "daily_limit_zero"
    else:
        status = "runtime_not_ready"
    return InternetSearchReadiness(
        status=status,
        server_gate_enabled=server_gate_enabled,
        feature_enabled=feature_enabled,
        folder_id_configured=bool(folder_id),
        search_api_key_configured=bool(api_key),
        search_api_key_source=secret_source,
        search_api_key_writable=secret_writable,
        secure_secret_store=secret_store_secure,
        daily_search_operation_limit=daily_limit,
        runtime_available=False,
        _api_key=api_key,
    )


def internet_search_readiness(
    settings: Any, secret_store: Any, *, server_gate_enabled: bool,
    runtime_available: bool = False,
) -> InternetSearchReadiness:
    state = _readiness(settings, secret_store, server_gate_enabled=server_gate_enabled)
    if state.status == "runtime_not_ready":
        return InternetSearchReadiness(
            status="ready" if runtime_available else "runtime_not_ready",
            server_gate_enabled=state.server_gate_enabled,
            feature_enabled=state.feature_enabled,
            folder_id_configured=state.folder_id_configured,
            search_api_key_configured=state.search_api_key_configured,
            search_api_key_source=state.search_api_key_source,
            search_api_key_writable=state.search_api_key_writable,
            secure_secret_store=state.secure_secret_store,
            daily_search_operation_limit=state.daily_search_operation_limit,
            runtime_available=runtime_available,
        )
    return state


def prepare_internet_search_runtime(
    settings: Any,
    secret_store: Any,
    data_dir: Path,
    write_json: Callable[[Path, object], None],
    *,
    server_gate_enabled: bool,
    offline_understanding=None,
    execution_enabled=None,
    runtime_factory: Callable[..., Any] | None = None,
) -> tuple[Any | None, InternetSearchReadiness]:
    """Build transports only when all local gates are satisfied; never probes network."""

    state = _readiness(settings, secret_store, server_gate_enabled=server_gate_enabled)
    if state.status != "runtime_not_ready" or not state._api_key:
        return None, state
    try:
        config = YandexSearchApiConfig(
            folder_id=str(settings.yandex.folder_id).strip(),
            api_key=state._api_key,
        )
        transport = YandexInternetWebTransport(
            YandexSearchApiTransport(config),
            SafeWebPageTransport(),
        )
        if runtime_factory is None:
            # Keep the web content parser dependency out of gate-only checks.
            from averon_import.services.sourcing.internet_search import InternetSearchLite

            runtime_factory = InternetSearchLite
        feature = settings.sourcing.internet_search
        options = {
            "search_budget": SearchOperationBudget(Path(data_dir) / "internet-search-operations.sqlite3"),
            "per_job_search_limit": feature.max_search_queries_per_job,
            "daily_search_limit": feature.daily_search_operation_limit,
            "page_limit": feature.max_page_requests_per_job,
            "card_limit": feature.max_published_cards,
            "parallel_downloads": feature.parallel_page_downloads,
        }
        if offline_understanding is not None:
            options["offline_understanding"] = offline_understanding
        if execution_enabled is not None:
            options["execution_enabled"] = execution_enabled
        runtime = runtime_factory(transport, write_json, **options)
        return runtime, InternetSearchReadiness(
            status="ready",
            server_gate_enabled=state.server_gate_enabled,
            feature_enabled=state.feature_enabled,
            folder_id_configured=state.folder_id_configured,
            search_api_key_configured=state.search_api_key_configured,
            search_api_key_source=state.search_api_key_source,
            search_api_key_writable=state.search_api_key_writable,
            secure_secret_store=state.secure_secret_store,
            daily_search_operation_limit=state.daily_search_operation_limit,
            runtime_available=True,
        )
    except Exception:
        # Do not log composition exceptions: a credential backend error can
        # include backend-owned details. Admins receive only a fixed category.
        return None, InternetSearchReadiness(
            status="runtime_preparation_error",
            server_gate_enabled=state.server_gate_enabled,
            feature_enabled=state.feature_enabled,
            folder_id_configured=state.folder_id_configured,
            search_api_key_configured=state.search_api_key_configured,
            search_api_key_source=state.search_api_key_source,
            search_api_key_writable=state.search_api_key_writable,
            secure_secret_store=state.secure_secret_store,
            daily_search_operation_limit=state.daily_search_operation_limit,
            runtime_available=False,
        )
