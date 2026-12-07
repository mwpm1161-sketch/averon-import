"""Application settings layer.

Deterministic cascade: ENV overrides > settings.json > defaults.
Secrets are never persisted here — they belong to the SecretStore
(see averon_import.services.secrets).

This stage only stores configuration; no runtime behaviour switches on it
yet (ProcessingCoordinator arrives in a later stage).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from averon_import.core.constants import PROCESSING_MODES

_FORBIDDEN_FILE_KEYS = {
    "api_key",
    "api-key",
    "search_api_key",
    "secret",
    "secrets",
    "password",
    "token",
    "client_secret",
    "etm_login",
    "etm_password",
    "bearer_token",
    "vseinstrumenti_bearer_token",
    "access_token",
    "tstn_service_identifier",
    "tstn_client_key",
    "tstn_x_sp_secret",
    "service_identifier",
    "client_key",
    "x_sp_secret",
}
_TSTN_FORBIDDEN_FILE_KEYS = {
    "service",
    "key",
    "service_identifier",
    "client_key",
    "x_sp_secret",
    "access_token",
}

_VI_REGION_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


class LocalAiSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    base_url: str = "http://127.0.0.1:11434/v1"
    model: str = "qwen3:8b"


class YandexCloudSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    folder_id: str = ""
    vision_model: str = "table"
    llm_model: str = ""
    vision_base_url: str = "https://ocr.api.cloud.yandex.net"
    llm_base_url: str = "https://ai.api.cloud.yandex.net/v1"
    language_codes: list[str] = ["ru", "en"]
    chunk_pages: int = Field(default=8, ge=1, le=50)
    request_timeout_s: float = Field(default=120.0, gt=0, le=1800)
    operation_timeout_s: float = Field(default=600.0, gt=0, le=7200)


class PipelineTuningSettings(BaseModel):
    """Stored tuning values only; pipeline logic stays in the ai package."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    rules_enabled: bool = True
    validation_enabled: bool = True
    batch_size: int = Field(default=10, ge=1, le=30)
    min_confidence: float = Field(default=0.85, ge=0.0, le=1.0)


class LemanaB2BSettings(BaseModel):
    """Non-secret configuration for the Lemana PRO B2B provider."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    environment: Literal["test", "prod"] = "test"
    client_id: str = ""
    region_id: int | None = Field(default=None, ge=1, le=9999)
    request_timeout_s: float = Field(default=10.0, gt=0, le=120.0)


class EtmIproSettings(BaseModel):
    """Non-secret configuration for the ETM iPRO provider."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    environment: Literal["test", "prod"] = "test"
    warehouse_codes: list[str] = Field(default_factory=list)
    request_timeout_s: float = Field(default=20.0, gt=0, le=180.0)
    base_url_override: str = ""
    max_live_candidates: int = Field(default=5, ge=1, le=10)

    @field_validator("warehouse_codes", mode="before")
    @classmethod
    def _normalize_warehouse_codes(cls, value):
        if value is None or value == "":
            return []
        if isinstance(value, str):
            value = value.split(",")
        if not isinstance(value, list):
            raise ValueError("warehouse_codes must be a list or comma-separated string")
        return list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))

    @field_validator("base_url_override")
    @classmethod
    def _validate_base_url_override(cls, value: str) -> str:
        value = str(value or "").strip()
        if not value:
            return ""
        return normalize_http_base_url(value)


class VseinstrumentiSettings(BaseModel):
    """Non-secret local configuration for the VI OpenAPI provider."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    environment: Literal["test", "prod"] = "prod"
    region_id: str = ""
    request_timeout_s: float = Field(default=10.0, ge=0.1, le=30.0)
    # Random server-owned generation. It is persisted so token rotation changes
    # request affinity across runtime rebuilds without deriving identity from
    # the credential itself.
    credential_generation: str = Field(
        default="00000000000000000000000000000000",
        min_length=32,
        max_length=32,
        pattern=r"^[a-f0-9]{32}$",
    )

    @field_validator("region_id")
    @classmethod
    def _validate_region_id(cls, value: str) -> str:
        value = str(value or "").strip()
        if not value:
            return ""
        if not _VI_REGION_ID_RE.fullmatch(value):
            raise ValueError("region_id must be a FIAS UUID")
        return value.lower()


class TstnSettings(BaseModel):
    """Local TSTN settings; credentials are owned by SecretStore."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    request_timeout_s: float = Field(default=10.0, ge=0.1, le=30.0)
    # Server-owned generation. It is intentionally excluded from public DTOs.
    credential_generation: str = Field(
        default="00000000000000000000000000000000",
        min_length=32,
        max_length=32,
        pattern=r"^[a-f0-9]{32}$",
    )


class InternetSearchSettings(BaseModel):
    """Bounded, non-secret controls for the optional Internet Search Lite source."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    max_search_queries_per_job: int = Field(default=4, ge=2, le=4)
    daily_search_operation_limit: int = Field(default=0, ge=0, le=100)
    max_page_requests_per_job: int = Field(default=20, ge=1, le=20)
    max_published_cards: int = Field(default=20, ge=1, le=20)
    parallel_page_downloads: int = Field(default=3, ge=1, le=3)


class SourcingSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider: str = "local_catalog"
    demo_store_base_url: str = "http://127.0.0.1:8877"
    lemana_b2b: LemanaB2BSettings = Field(default_factory=LemanaB2BSettings)
    etm_ipro: EtmIproSettings = Field(default_factory=EtmIproSettings)
    vseinstrumenti: VseinstrumentiSettings = Field(default_factory=VseinstrumentiSettings)
    tstn: TstnSettings = Field(default_factory=TstnSettings)
    internet_search: InternetSearchSettings = Field(default_factory=InternetSearchSettings)

    @field_validator("demo_store_base_url")
    @classmethod
    def _validate_demo_store_base_url(cls, value: str) -> str:
        return normalize_http_base_url(value)


class OneCHistorySettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    structure_ai_enabled: bool = False
    # Organization currency applied only when the workbook has no usable
    # currency evidence. Explicit, invalid or conflicting source values are
    # never replaced. Empty string disables the organization default.
    currency: str = "RUB"

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        code = str(value or "").strip().upper()
        if not code:
            return ""
        if not re.fullmatch(r"[A-Z]{3}", code):
            raise ValueError("currency must be a three-letter ISO code or empty")
        return code


class AppSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    processing_mode: Literal["local", "cloud", "hybrid"] = "cloud"  # type: ignore[valid-type]
    local: LocalAiSettings = Field(default_factory=LocalAiSettings)
    yandex: YandexCloudSettings = Field(default_factory=YandexCloudSettings)
    pipeline: PipelineTuningSettings = Field(default_factory=PipelineTuningSettings)
    sourcing: SourcingSettings = Field(default_factory=SourcingSettings)
    one_c_history: OneCHistorySettings = Field(default_factory=OneCHistorySettings)

    def public(self) -> dict:
        return {
            "processing_mode": self.processing_mode,
            "local": self.local.model_dump(),
            "yandex": self.yandex.model_dump(),
            "pipeline": self.pipeline.model_dump(),
            "one_c_history": self.one_c_history.model_dump(),
            "sourcing": self.sourcing.model_dump(
                exclude={
                    "vseinstrumenti": {"credential_generation"},
                    "tstn": {"credential_generation"},
                },
            ),
        }


def _scrub_forbidden_keys(
    node, warnings: list[str], path: tuple[str, ...] = ()
) -> object:
    if isinstance(node, dict):
        cleaned = {}
        for key, value in node.items():
            normalized_key = str(key).casefold()
            in_tstn_settings = len(path) >= 2 and path[-2:] == ("sourcing", "tstn")
            if (normalized_key in _FORBIDDEN_FILE_KEYS
                    or in_tstn_settings and normalized_key in _TSTN_FORBIDDEN_FILE_KEYS):
                warnings.append(
                    f"Поле «{key}» в settings.json проигнорировано: секреты не хранятся в файле настроек."
                )
                continue
            cleaned[key] = _scrub_forbidden_keys(
                value, warnings, (*path, normalized_key)
            )
        return cleaned
    if isinstance(node, list):
        return [_scrub_forbidden_keys(item, warnings, path) for item in node]
    return node


class AppSettingsService:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / "settings.json"
        self.warnings: list[str] = []
        self.settings = self._load()
        self.apply_env_overrides()

    def _load(self) -> AppSettings:
        if not self.path.exists():
            return AppSettings()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self.warnings.append(
                f"settings.json повреждён ({exc}); используются значения по умолчанию."
            )
            return AppSettings()
        if not isinstance(raw, dict):
            self.warnings.append(
                "settings.json имеет неверную структуру; используются значения по умолчанию."
            )
            return AppSettings()
        raw = _scrub_forbidden_keys(raw, self.warnings)
        try:
            return AppSettings.model_validate(raw)
        except ValidationError as exc:
            detail = str(exc.errors()[0].get("msg", "")) if exc.errors() else ""
            self.warnings.append(
                f"settings.json содержит недопустимые значения ({detail}); "
                "используются значения по умолчанию."
            )
            return AppSettings()

    def apply_env_overrides(self) -> None:
        settings = self.settings
        mode = os.environ.get("AVERON_PROCESSING_MODE", "").strip().lower()
        if mode:
            if mode in PROCESSING_MODES:
                settings.processing_mode = mode  # type: ignore[assignment]
            else:
                self.warnings.append(
                    f"AVERON_PROCESSING_MODE=«{mode}» не распознан; допустимо: {', '.join(PROCESSING_MODES)}."
                )
        if value := os.environ.get("AVERON_LOCAL_AI_BASE_URL", "").strip():
            settings.local.base_url = value.rstrip("/")
        if value := os.environ.get("AVERON_LOCAL_AI_MODEL", "").strip():
            settings.local.model = value
        if value := os.environ.get("AVERON_YANDEX_AI_BASE_URL", "").strip():
            settings.yandex.llm_base_url = value.rstrip("/")
        if value := os.environ.get("AVERON_YANDEX_AI_MODEL", "").strip():
            settings.yandex.llm_model = value
        if value := os.environ.get("AVERON_YANDEX_LANGUAGE_CODES", "").strip():
            codes = [part.strip() for part in value.split(",") if part.strip()]
            if codes:
                settings.yandex.language_codes = codes
            else:
                self.warnings.append(
                    "AVERON_YANDEX_LANGUAGE_CODES пуст; используются ru, en."
                )
        if (value := _env_float("AVERON_AI_MIN_CONFIDENCE")) is not None:
            settings.pipeline.min_confidence = value
        if (value := _env_int("AVERON_AI_BATCH_SIZE")) is not None:
            settings.pipeline.batch_size = value
        if value := os.environ.get("AVERON_SOURCING_PROVIDER", "").strip():
            settings.sourcing.provider = value
        if value := os.environ.get("AVERON_DEMO_STORE_BASE_URL", "").strip():
            try:
                settings.sourcing.demo_store_base_url = normalize_http_base_url(value)
            except ValueError:
                self.warnings.append(
                    "AVERON_DEMO_STORE_BASE_URL имеет недопустимый URL; используется значение из settings.json."
                )
        if (value := os.environ.get("AVERON_LEMANA_B2B_ENABLED", "").strip()):
            parsed = _env_bool(value)
            if parsed is None:
                self.warnings.append(
                    "AVERON_LEMANA_B2B_ENABLED имеет недопустимое значение; используется значение из settings.json."
                )
            else:
                settings.sourcing.lemana_b2b.enabled = parsed
        if value := os.environ.get("AVERON_LEMANA_B2B_ENVIRONMENT", "").strip().lower():
            if value in {"test", "prod"}:
                settings.sourcing.lemana_b2b.environment = value
            else:
                self.warnings.append(
                    "AVERON_LEMANA_B2B_ENVIRONMENT должен быть test или prod; используется значение из settings.json."
                )
        if value := os.environ.get("AVERON_LEMANA_B2B_CLIENT_ID", "").strip():
            settings.sourcing.lemana_b2b.client_id = value
        if (value := _env_int("AVERON_LEMANA_B2B_REGION_ID")) is not None:
            try:
                settings.sourcing.lemana_b2b.region_id = value
            except (TypeError, ValueError):
                self.warnings.append(
                    "AVERON_LEMANA_B2B_REGION_ID имеет недопустимое значение; используется значение из settings.json."
                )
        if (value := _env_bool(os.environ.get("AVERON_ETM_IPRO_ENABLED", ""))) is not None:
            settings.sourcing.etm_ipro.enabled = value
        if value := os.environ.get("AVERON_ETM_IPRO_ENVIRONMENT", "").strip().lower():
            if value in {"test", "prod"}:
                settings.sourcing.etm_ipro.environment = value
            else:
                self.warnings.append(
                    "AVERON_ETM_IPRO_ENVIRONMENT должен быть test или prod; используется значение из settings.json."
                )
        if value := os.environ.get("AVERON_ETM_IPRO_WAREHOUSE_CODES", "").strip():
            settings.sourcing.etm_ipro.warehouse_codes = list(dict.fromkeys(
                part.strip() for part in value.split(",") if part.strip()
            ))
        if value := os.environ.get("AVERON_ETM_IPRO_BASE_URL", "").strip():
            try:
                settings.sourcing.etm_ipro.base_url_override = normalize_http_base_url(value)
            except ValueError:
                self.warnings.append(
                    "AVERON_ETM_IPRO_BASE_URL имеет недопустимый URL; используется значение из settings.json."
                )
        if (value := _env_float("AVERON_ETM_IPRO_REQUEST_TIMEOUT_S")) is not None:
            try:
                settings.sourcing.etm_ipro.request_timeout_s = value
            except (TypeError, ValueError):
                self.warnings.append(
                    "AVERON_ETM_IPRO_REQUEST_TIMEOUT_S имеет недопустимое значение; используется значение из settings.json."
                )
        if (value := _env_int("AVERON_ETM_IPRO_MAX_LIVE_CANDIDATES")) is not None:
            try:
                settings.sourcing.etm_ipro.max_live_candidates = value
            except (TypeError, ValueError):
                self.warnings.append(
                    "AVERON_ETM_IPRO_MAX_LIVE_CANDIDATES имеет недопустимое значение; используется значение из settings.json."
                )
        if (value := _env_bool(os.environ.get("AVERON_VSEINSTRUMENTI_ENABLED", ""))) is not None:
            settings.sourcing.vseinstrumenti.enabled = value
        if value := os.environ.get("AVERON_VSEINSTRUMENTI_ENVIRONMENT", "").strip().lower():
            if value in {"test", "prod"}:
                settings.sourcing.vseinstrumenti.environment = value
            else:
                self.warnings.append(
                    "AVERON_VSEINSTRUMENTI_ENVIRONMENT должен быть test или prod; используется значение из settings.json."
                )
        if value := os.environ.get("AVERON_VSEINSTRUMENTI_REGION_ID", "").strip():
            try:
                validated = VseinstrumentiSettings.model_validate({
                    **settings.sourcing.vseinstrumenti.model_dump(),
                    "region_id": value,
                })
            except (TypeError, ValueError, ValidationError):
                self.warnings.append(
                    "AVERON_VSEINSTRUMENTI_REGION_ID должен быть FIAS UUID; используется значение из settings.json."
                )
            else:
                settings.sourcing.vseinstrumenti.region_id = validated.region_id
        raw_timeout = os.environ.get("AVERON_VSEINSTRUMENTI_REQUEST_TIMEOUT_S", "").strip()
        if raw_timeout:
            try:
                validated = VseinstrumentiSettings.model_validate({
                    **settings.sourcing.vseinstrumenti.model_dump(),
                    "request_timeout_s": raw_timeout,
                })
            except (TypeError, ValueError, ValidationError):
                self.warnings.append(
                    "AVERON_VSEINSTRUMENTI_REQUEST_TIMEOUT_S имеет недопустимое значение; используется значение из settings.json."
                )
            else:
                settings.sourcing.vseinstrumenti.request_timeout_s = validated.request_timeout_s

    def update(self, patch: dict) -> AppSettings:
        candidate = self.validate_update(patch)
        self.settings = candidate
        self.apply_env_overrides()
        self.save()
        return self.settings

    def validate_update(self, patch: dict) -> AppSettings:
        """Validate a settings patch without changing or saving current state."""

        current = json.loads(self.settings.model_dump_json())
        current = _deep_merge_settings(current, patch)
        return AppSettings.model_validate(current)

    def save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name("settings.json.tmp")
        payload = json.dumps(json.loads(self.settings.model_dump_json()), ensure_ascii=False, indent=2)
        tmp.write_text(payload + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def warnings_snapshot(self) -> list[str]:
        return list(self.warnings)

    def public(self) -> dict:
        return {**self.settings.public(), "warnings": self.warnings_snapshot()}


def _env_float(name: str) -> float | None:
    try:
        return float(os.environ[name])
    except (KeyError, TypeError, ValueError):
        return None


def _env_int(name: str) -> int | None:
    try:
        return int(os.environ[name])
    except (KeyError, TypeError, ValueError):
        return None


def _env_bool(value: str) -> bool | None:
    normalized = str(value).strip().casefold()
    if normalized in {"1", "true", "yes", "on", "да"}:
        return True
    if normalized in {"0", "false", "no", "off", "нет"}:
        return False
    return None


def _deep_merge_settings(current: object, patch: object) -> object:
    """Recursively merge mappings while replacing lists and scalar values."""

    if isinstance(current, dict) and isinstance(patch, dict):
        merged = dict(current)
        for key, value in patch.items():
            merged[key] = _deep_merge_settings(merged[key], value) if key in merged else value
        return merged
    return patch


def normalize_http_base_url(value: str) -> str:
    normalized = str(value or "").strip().rstrip("/")
    parsed = urlsplit(normalized)
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Demo Store URL must use http or https without credentials")
    return normalized
