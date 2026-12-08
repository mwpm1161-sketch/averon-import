from __future__ import annotations

import json
import os

import pytest

from averon_import.services.app_settings import AppSettings
from averon_import.services.secrets import (
    MemorySecretStore,
    SecretStoreError,
    SystemdSearchCredentialStore,
    YANDEX_SEARCH_API_KEY,
)
from averon_import.services.sourcing import internet_search_runtime as runtime_module
from averon_import.services.sourcing.internet_search_runtime import (
    internet_search_readiness,
    prepare_internet_search_runtime,
)


class SecureMemorySecretStore(MemorySecretStore):
    is_insecure = False
    backend_name = "fixture-secure"


def _settings(*, enabled=True, daily_limit=5, folder_id="folder-test"):
    settings = AppSettings()
    settings.yandex.folder_id = folder_id
    settings.sourcing.internet_search.enabled = enabled
    settings.sourcing.internet_search.daily_search_operation_limit = daily_limit
    return settings


def test_internet_search_defaults_off_and_has_bounded_limits():
    feature = AppSettings().sourcing.internet_search
    assert feature.enabled is False
    assert feature.max_search_queries_per_job == 4
    assert feature.daily_search_operation_limit == 0
    assert feature.max_page_requests_per_job == 20
    assert feature.max_published_cards == 20
    assert feature.parallel_page_downloads == 3


def test_internet_search_readiness_fails_closed_for_each_gate(tmp_path):
    secure = SecureMemorySecretStore()
    secure.set(YANDEX_SEARCH_API_KEY, "fixture-search-key")
    settings = _settings(enabled=False)
    assert internet_search_readiness(settings, secure, server_gate_enabled=True).status == "disabled"

    settings.sourcing.internet_search.enabled = True
    assert internet_search_readiness(settings, secure, server_gate_enabled=False).status == "server_gate_off"

    insecure = MemorySecretStore()
    insecure.set(YANDEX_SEARCH_API_KEY, "fixture-search-key")
    unsupported = internet_search_readiness(settings, insecure, server_gate_enabled=True)
    assert unsupported.status == "search_api_key_backend_unsupported"
    assert unsupported.search_api_key_configured is False
    assert unsupported.search_api_key_source == "unsupported"

    assert internet_search_readiness(settings, SecureMemorySecretStore(), server_gate_enabled=True).status == "search_api_key_missing"

    secure.delete(YANDEX_SEARCH_API_KEY)
    secure.set(YANDEX_SEARCH_API_KEY, "fixture-search-key")
    settings.yandex.folder_id = ""
    assert internet_search_readiness(settings, secure, server_gate_enabled=True).status == "folder_id_missing"
    settings.yandex.folder_id = "folder-test"
    settings.sourcing.internet_search.daily_search_operation_limit = 0
    assert internet_search_readiness(settings, secure, server_gate_enabled=True).status == "daily_limit_zero"


def test_disabled_runtime_does_not_instantiate_any_transport(tmp_path):
    settings = _settings(enabled=True)
    store = SecureMemorySecretStore()
    store.set(YANDEX_SEARCH_API_KEY, "fixture-search-key")
    called = []

    def factory(*args, **kwargs):
        called.append((args, kwargs))
        return object()

    runtime, readiness = prepare_internet_search_runtime(
        settings, store, tmp_path, lambda *_: None,
        server_gate_enabled=False, runtime_factory=factory,
    )
    assert runtime is None
    assert readiness.status == "server_gate_off"
    assert called == []


def test_ready_runtime_uses_dedicated_secret_and_bounded_settings_without_network(tmp_path):
    settings = _settings(enabled=True, daily_limit=7)
    enabled = lambda: settings.sourcing.internet_search.enabled is True
    store = SecureMemorySecretStore()
    store.set(YANDEX_SEARCH_API_KEY, "fixture-search-key")
    captured = {}

    def factory(transport, write_json, **options):
        captured.update(transport=transport, write_json=write_json, **options)
        return "runtime-sentinel"

    runtime, readiness = prepare_internet_search_runtime(
        settings, store, tmp_path, lambda *_: None,
        server_gate_enabled=True,
        offline_understanding=lambda *_: None,
        execution_enabled=enabled,
        runtime_factory=factory,
    )

    assert runtime == "runtime-sentinel"
    assert readiness.public() == {
        "status": "ready",
        "server_gate_enabled": True,
        "feature_enabled": True,
        "folder_id_configured": True,
        "search_api_key_configured": True,
        "search_api_key_source": "fixture-secure",
        "search_api_key_writable": True,
        "secure_secret_store": True,
        "daily_search_operation_limit": 7,
        "runtime_available": True,
    }
    assert "fixture-search-key" not in repr(readiness)
    assert "fixture-search-key" not in json.dumps(readiness.public())
    assert captured["per_job_search_limit"] == 4
    assert captured["daily_search_limit"] == 7
    assert captured["page_limit"] == 20
    assert captured["card_limit"] == 20
    assert captured["parallel_downloads"] == 3
    assert captured["offline_understanding"] is not None
    assert captured["execution_enabled"]() is True
    settings.sourcing.internet_search.enabled = False
    assert captured["execution_enabled"]() is False
    assert captured["transport"].is_live is True


def test_systemd_credential_is_read_only_and_isolated_to_search_api(tmp_path):
    store = SystemdSearchCredentialStore(tmp_path)
    path = tmp_path / SystemdSearchCredentialStore.CREDENTIAL_NAME

    assert store.get(YANDEX_SEARCH_API_KEY) is None
    assert store.get("yandex.api_key") is None
    path.write_text("fixture-systemd-search-key\n", encoding="utf-8")
    os.chmod(path, 0o600)
    assert store.get(YANDEX_SEARCH_API_KEY) == "fixture-systemd-search-key"
    with pytest.raises(SecretStoreError, match="read-only"):
        store.set(YANDEX_SEARCH_API_KEY, "replacement")
    with pytest.raises(SecretStoreError, match="read-only"):
        store.delete(YANDEX_SEARCH_API_KEY)


def test_readiness_uses_only_protected_systemd_search_credential(tmp_path, monkeypatch):
    settings = _settings(enabled=True)
    insecure = MemorySecretStore()
    insecure.set(YANDEX_SEARCH_API_KEY, "must-not-be-used")
    systemd_store = SystemdSearchCredentialStore(tmp_path)
    monkeypatch.setattr(runtime_module, "_systemd_search_credential_store", lambda: systemd_store)

    missing = internet_search_readiness(settings, insecure, server_gate_enabled=True)
    assert missing.status == "search_api_key_missing"
    assert missing.secure_secret_store is True
    assert missing.search_api_key_source == "systemd-credential"
    assert missing.search_api_key_writable is False
    assert missing.search_api_key_configured is False

    credential_path = tmp_path / SystemdSearchCredentialStore.CREDENTIAL_NAME
    credential_path.write_text(
        "fixture-systemd-search-key\n", encoding="utf-8",
    )
    os.chmod(credential_path, 0o600)
    ready = internet_search_readiness(settings, insecure, server_gate_enabled=True)
    assert ready.status == "runtime_not_ready"
    assert ready.search_api_key_source == "systemd-credential"
    assert ready.search_api_key_writable is False
    assert ready.search_api_key_configured is True
    assert "fixture-systemd-search-key" not in repr(ready)
    assert "fixture-systemd-search-key" not in json.dumps(ready.public())
