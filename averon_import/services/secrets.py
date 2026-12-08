"""Application secret storage.

Secrets (API keys) never live in settings.json. Production on Windows uses
the OS credential manager through advapi32 (no third-party dependencies).
Non-Windows development falls back to an explicitly marked plaintext file;
tests use an in-memory store.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import MutableMapping
from pathlib import Path
from typing import Protocol

DEFAULT_WINDOWS_CREDENTIAL_PREFIX = "Averon Import"
WINDOWS_CREDENTIAL_PREFIX_ENV = "AVERON_SECRET_STORE_PREFIX"
SECRET_STORE_KIND_ENV = "AVERON_SECRET_STORE"

_ISOLATED_CREDENTIAL_ENV_NAME = re.compile(
    r"(?:^|_)(?:API[_-]?KEY|ACCESS[_-]?KEY|KEY|SECRET|TOKEN|PASSWORD|PASSWD|LOGIN|CREDENTIALS?|AUTHORIZATION)(?:_|$)",
    re.IGNORECASE,
)


def _configured_windows_credential_prefix(
    environ: MutableMapping[str, str] | None = None,
) -> str:
    source = os.environ if environ is None else environ
    raw_prefix = source.get(WINDOWS_CREDENTIAL_PREFIX_ENV)
    if raw_prefix is None or not raw_prefix.strip():
        return DEFAULT_WINDOWS_CREDENTIAL_PREFIX

    prefix = raw_prefix.strip()
    if (
        len(prefix) > 128
        or ":" in prefix
        or any(ord(character) < 32 or ord(character) == 127 for character in prefix)
    ):
        raise SecretStoreError(
            f"{WINDOWS_CREDENTIAL_PREFIX_ENV} must be a distinct, valid credential namespace"
        )
    return prefix


def isolate_secret_environment(
    environ: MutableMapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Remove inherited credential environment values for a custom namespace.

    The default namespace leaves the process environment unchanged for
    backwards compatibility. The namespace and store-selection settings are
    retained; credential values and systemd credential-directory discovery are
    cleared before provider configuration is built.
    """

    source = os.environ if environ is None else environ
    prefix = _configured_windows_credential_prefix(source)
    if prefix == DEFAULT_WINDOWS_CREDENTIAL_PREFIX:
        return ()

    retained = {
        WINDOWS_CREDENTIAL_PREFIX_ENV.casefold(),
        SECRET_STORE_KIND_ENV.casefold(),
    }
    removed: list[str] = []
    for name in tuple(source):
        normalized = name.casefold()
        if normalized in retained:
            continue
        if normalized == "credentials_directory" or _ISOLATED_CREDENTIAL_ENV_NAME.search(name):
            source.pop(name, None)
            removed.append(name)
    return tuple(removed)

YANDEX_API_KEY = "yandex.api_key"
# Dedicated Search API credential. It is intentionally separate from Vision/OCR
# and AI Studio credentials because Cloud roles may differ.
YANDEX_SEARCH_API_KEY = "yandex.search_api_key"
# Dedicated Yandex AI Studio credential.  It must never fall back to the
# Vision/OCR credential above.
YANDEX_AI_API_KEY = "yandex.ai_api_key"
# Lemana B2B client secret is owned by SecretStore, never settings.json.
LEMANA_B2B_CLIENT_SECRET = "lemana_b2b.client_secret"
# ETM iPRO owns two independent credentials; neither is part of settings.json.
ETM_IPRO_LOGIN = "etm_ipro.login"
ETM_IPRO_PASSWORD = "etm_ipro.password"
# VI OpenAPI Bearer credential is write-only in settings APIs.
VSEINSTRUMENTI_BEARER_TOKEN = "vseinstrumenti.bearer_token"
# Non-secret marker stores the credential generation. Status and runtime
# composition can verify a complete credential pair without loading the token.
VSEINSTRUMENTI_BEARER_TOKEN_CONFIGURED = "vseinstrumenti.bearer_token_configured"
# TSTN /user/ credentials and the optional X-SP-Secret are write-only values.
# Configuration markers contain only the current server-owned generation.
TSTN_SERVICE_IDENTIFIER = "tstn.service_identifier"
TSTN_CLIENT_KEY = "tstn.client_key"
TSTN_X_SP_SECRET = "tstn.x_sp_secret"
TSTN_CREDENTIALS_CONFIGURED = "tstn.credentials_configured"
TSTN_X_SP_SECRET_CONFIGURED = "tstn.x_sp_secret_configured"


class SecretStoreError(RuntimeError):
    pass


class SecretStore(Protocol):
    backend_name: str
    is_insecure: bool

    def has(self, key: str) -> bool: ...
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str) -> None: ...
    def delete(self, key: str) -> None: ...


class MemorySecretStore:
    """In-memory store for tests and explicit opt-in scenarios."""

    backend_name = "memory"
    is_insecure = True

    def __init__(self):
        self._values: dict[str, str] = {}

    def has(self, key: str) -> bool:
        return bool(self._values.get(key))

    def get(self, key: str) -> str | None:
        return self._values.get(key)

    def set(self, key: str, value: str) -> None:
        if not isinstance(value, str):
            raise SecretStoreError("Значение секрета должно быть строкой")
        self._values[key] = value

    def delete(self, key: str) -> None:
        self._values.pop(key, None)


class InsecureFileSecretStore:
    """Plaintext fallback for developer machines outside Windows.

    Explicitly marked insecure; production deployments on Windows receive
    the credential-manager backend instead.
    """

    backend_name = "insecure-file"
    is_insecure = True

    def __init__(self, directory: Path | None = None):
        directory = Path(directory) if directory else Path(".")
        directory.mkdir(parents=True, exist_ok=True)
        self._path = directory / "secrets.insecure.json"

    def _read(self) -> dict:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SecretStoreError(f"Файл секретов повреждён: {exc}") from exc
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict) -> None:
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self._path)
        try:
            os.chmod(self._path, 0o600)
        except OSError:
            pass

    def has(self, key: str) -> bool:
        return bool(self._read().get(key))

    def get(self, key: str) -> str | None:
        value = self._read().get(key)
        return str(value) if isinstance(value, str) and value else None

    def set(self, key: str, value: str) -> None:
        if not isinstance(value, str):
            raise SecretStoreError("Значение секрета должно быть строкой")
        data = self._read()
        data[key] = value
        self._write(data)

    def delete(self, key: str) -> None:
        data = self._read()
        if key in data:
            del data[key]
            self._write(data)


class SystemdSearchCredentialStore:
    """Read-only source for the dedicated Search API systemd credential.

    This intentionally does not replace the application's general SecretStore:
    other providers keep their existing credential backends and behavior.
    """

    backend_name = "systemd-credential"
    is_insecure = False
    CREDENTIAL_NAME = "yandex-search-api-key"
    MAX_CREDENTIAL_BYTES = 4096

    def __init__(self, directory: Path | str):
        self._directory = Path(directory)
        try:
            info = self._directory.stat(follow_symlinks=False)
        except OSError as exc:
            raise SecretStoreError("Systemd credential directory is unavailable") from exc
        if (
            not self._directory.is_absolute()
            or self._directory.is_symlink()
            or not stat.S_ISDIR(info.st_mode)
            or (os.name != "nt" and info.st_mode & 0o077)
        ):
            raise SecretStoreError("Systemd credential directory is not protected")

    def has(self, key: str) -> bool:
        return self.get(key) is not None

    def get(self, key: str) -> str | None:
        if key != YANDEX_SEARCH_API_KEY:
            return None
        path = self._directory / self.CREDENTIAL_NAME
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(path, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SecretStoreError("Systemd credential is unavailable") from exc
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_size > self.MAX_CREDENTIAL_BYTES
                or (os.name != "nt" and info.st_mode & 0o077)
            ):
                raise SecretStoreError("Systemd credential is not protected")
            with os.fdopen(descriptor, "rb", closefd=False) as credential_file:
                raw = credential_file.read(self.MAX_CREDENTIAL_BYTES + 1)
            if len(raw) > self.MAX_CREDENTIAL_BYTES:
                raise SecretStoreError("Systemd credential is oversized")
            try:
                value = raw.decode("utf-8").strip()
            except UnicodeDecodeError as exc:
                raise SecretStoreError("Systemd credential has an invalid encoding") from exc
            return value or None
        finally:
            os.close(descriptor)

    def set(self, key: str, value: str) -> None:
        raise SecretStoreError("Systemd credentials are read-only")

    def delete(self, key: str) -> None:
        raise SecretStoreError("Systemd credentials are read-only")


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _CRED_TYPE_GENERIC = 1
    _CRED_PERSIST_ENTERPRISE = 2
    _ERROR_NOT_FOUND = 1168

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    class _CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    class WindowsCredentialStore:
        """Windows Credential Manager backed store (generic credentials)."""

        backend_name = "windows-credential-manager"
        is_insecure = False

        def __init__(self, prefix: str = DEFAULT_WINDOWS_CREDENTIAL_PREFIX):
            if not isinstance(prefix, str):
                raise SecretStoreError("Префикс Credential Manager должен быть строкой")
            normalized_prefix = prefix.strip()
            if (
                not normalized_prefix
                or len(normalized_prefix) > 128
                or ":" in normalized_prefix
                or any(ord(character) < 32 or ord(character) == 127 for character in normalized_prefix)
            ):
                raise SecretStoreError("Префикс Credential Manager имеет недопустимый формат")
            self._prefix = normalized_prefix

        def _target(self, key: str) -> str:
            return f"{self._prefix}:{key}"

        def has(self, key: str) -> bool:
            return self.get(key) is not None

        def get(self, key: str) -> str | None:
            pointer = ctypes.POINTER(_CREDENTIAL)()
            if not _advapi32.CredReadW(
                self._target(key), _CRED_TYPE_GENERIC, 0, ctypes.byref(pointer)
            ):
                error = ctypes.get_last_error()
                if error == _ERROR_NOT_FOUND:
                    return None
                raise SecretStoreError(f"CredRead завершился с ошибкой {error}")
            try:
                credential = pointer.contents
                size = int(credential.CredentialBlobSize)
                if not size or not credential.CredentialBlob:
                    return ""
                return ctypes.string_at(credential.CredentialBlob, size).decode("utf-8")
            finally:
                _advapi32.CredFree(pointer)

        def set(self, key: str, value: str) -> None:
            if not isinstance(value, str):
                raise SecretStoreError("Значение секрета должно быть строкой")
            blob = value.encode("utf-8")
            buffer = ctypes.create_string_buffer(blob) if blob else None
            credential = _CREDENTIAL()
            credential.Type = _CRED_TYPE_GENERIC
            credential.TargetName = self._target(key)
            credential.Comment = "Averon Import secret"
            credential.Persist = _CRED_PERSIST_ENTERPRISE
            credential.CredentialBlobSize = len(blob)
            if buffer is not None:
                credential.CredentialBlob = ctypes.cast(
                    buffer, ctypes.POINTER(ctypes.c_byte)
                )
            if not _advapi32.CredWriteW(ctypes.byref(credential), 0):
                raise SecretStoreError(
                    f"CredWrite завершился с ошибкой {ctypes.get_last_error()}"
                )

        def delete(self, key: str) -> None:
            if not _advapi32.CredDeleteW(self._target(key), _CRED_TYPE_GENERIC, 0):
                error = ctypes.get_last_error()
                if error == _ERROR_NOT_FOUND:
                    return
                raise SecretStoreError(f"CredDelete завершился с ошибкой {error}")
else:
    WindowsCredentialStore = None  # type: ignore[assignment]


def create_secret_store(data_dir: Path | None = None, kind: str | None = None) -> SecretStore:
    requested = (kind or os.environ.get(SECRET_STORE_KIND_ENV) or "auto").strip().lower()
    prefix = _configured_windows_credential_prefix()
    if prefix != DEFAULT_WINDOWS_CREDENTIAL_PREFIX:
        if requested not in {"auto", "wincred"}:
            raise SecretStoreError(
                "A custom credential namespace requires Windows Credential Manager"
            )
        if os.name != "nt" or WindowsCredentialStore is None:
            raise SecretStoreError(
                "A custom credential namespace is available only through Windows Credential Manager"
            )
        return WindowsCredentialStore(prefix=prefix)

    if requested == "memory":
        return MemorySecretStore()
    if requested == "insecure-file":
        return InsecureFileSecretStore(data_dir)
    if requested == "wincred" or (requested == "auto" and os.name == "nt"):
        if WindowsCredentialStore is not None:
            return WindowsCredentialStore()
    return InsecureFileSecretStore(data_dir)


def resolve_secret(env_value: str | None, store: SecretStore, key: str) -> str | None:
    """Resolve env overrides normally, but never across a custom credential namespace."""
    isolated_prefix = _configured_windows_credential_prefix() != DEFAULT_WINDOWS_CREDENTIAL_PREFIX
    if not isolated_prefix and env_value and env_value.strip():
        return env_value.strip()
    value = store.get(key)
    if value and value.strip():
        return value.strip()
    return None
