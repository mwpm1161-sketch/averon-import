from __future__ import annotations

import csv
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any
import unicodedata

from averon_import.core.unit_normalization import normalize_unit_family
from averon_import.services.one_c_history.models import ImportProfile, utc_now
from averon_import.services.one_c_history.read_model import (
    OneCHistoryCatalogSnapshot,
    OneCHistoryEvent,
    OneCHistoryItem,
    OneCHistoryReadError,
    OneCHistoryVariant,
)
from averon_import.services.one_c_history.xlsx_import import (
    CURRENCY_CLASSIFICATION_PARSER_VERSION,
    DOCUMENT_IDENTITY_CLASSIFICATION_PARSER_VERSION,
    MAX_WARNING_EXAMPLES,
    TAX_BASIS_CLASSIFICATION_PARSER_VERSION,
    MAX_UPLOAD_BYTES,
    MAX_EXCEL_ROWS,
    MAX_HEADER_SCAN_ROWS,
    MAX_ROWS,
    OPERATION_CLASSIFICATION_PARSER_VERSION,
    PARSER_VERSION,
    ROW_EVIDENCE_FORMAT,
    ROW_LEDGER_VERSION,
    SUPPORTED_PROFILE_PARSER_VERSIONS,
    OneCImportError,
    ParsedWorkbook,
    ParsedSourceRow,
    compute_row_ledger_sha256,
    classify_source_currency,
    classify_source_tax_basis,
    source_group_id,
    verify_row_ledger_source,
)


MAX_ORIGINAL_SOURCE_STORAGE_BYTES = 1024 * 1024 * 1024
ORIGINAL_SOURCE_RETENTION_SECONDS = 365 * 24 * 60 * 60
ORIGINAL_SOURCE_TEMP_RETENTION_SECONDS = 60 * 60
_SHA256_RE = re.compile(r"^[a-f0-9]{64}$")


class OneCHistoryRepository:
    """Owns 1C history snapshot and import profiles, separate from the offer catalog."""

    def __init__(self, data_dir: Path):
        self.root = Path(data_dir) / "sourcing" / "one_c"
        self.root.mkdir(parents=True, exist_ok=True)
        self.database_path = self.root / "history.sqlite3"
        self.profiles_path = self.root / "import_profiles.json"
        self.status_path = self.root / "import_status.json"
        self.original_sources_root = self.root / "original_sources"
        self._original_source_root_secured = False
        self._lock = threading.RLock()
        self.max_profiles = 100

    def _connect(self, path: Path | None = None) -> sqlite3.Connection:
        connection = sqlite3.connect(path or self.database_path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        try:
            if path.stat().st_size > 1_048_576:
                return default
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except (OSError, ValueError, TypeError):
            return default

    @staticmethod
    def _atomic_json(path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def profiles(self) -> list[ImportProfile]:
        raw = self._read_json(self.profiles_path, {"profiles": []})
        profiles = []
        for item in raw.get("profiles", []) if isinstance(raw, dict) else []:
            try:
                profiles.append(ImportProfile.model_validate(item))
            except Exception:
                continue
        return sorted(profiles, key=lambda profile: (profile.name.casefold(), profile.profile_id))

    def profile(self, profile_id: str) -> ImportProfile | None:
        return next((item for item in self.profiles() if item.profile_id == profile_id), None)

    def compatible_profiles(self, *, sheet_name: str, signature: str) -> list[ImportProfile]:
        return [
            item for item in self.profiles()
            if item.sheet_name == sheet_name
            and item.header_signature == signature
            and item.parser_version in SUPPORTED_PROFILE_PARSER_VERSIONS
        ]

    def compatible_profile(self, *, sheet_name: str, signature: str) -> ImportProfile | None:
        """Return a profile only when compatibility identifies exactly one choice."""
        candidates = self.compatible_profiles(sheet_name=sheet_name, signature=signature)
        return candidates[0] if len(candidates) == 1 else None

    def profiles_for_sheet(self, sheet_name: str) -> list[ImportProfile]:
        return [item for item in self.profiles() if item.sheet_name == sheet_name]

    def save_profile(self, profile: ImportProfile) -> ImportProfile:
        with self._lock:
            existing = {item.profile_id: item for item in self.profiles()}
            previous = existing.get(profile.profile_id)
            if previous is None and len(existing) >= self.max_profiles:
                raise ValueError("Достигнут лимит сохранённых профилей импорта.")
            if previous:
                profile = profile.model_copy(update={
                    "created_at": previous.created_at,
                    "updated_at": utc_now(),
                    "revision": previous.revision + 1,
                })
            existing[profile.profile_id] = profile
            self._atomic_json(
                self.profiles_path,
                {"schema_version": 1, "profiles": [item.model_dump(mode="json") for item in existing.values()]},
            )
            return profile

    def delete_profile(self, profile_id: str) -> bool:
        with self._lock:
            existing = {item.profile_id: item for item in self.profiles()}
            if profile_id not in existing:
                return False
            del existing[profile_id]
            self._atomic_json(
                self.profiles_path,
                {"schema_version": 1, "profiles": [item.model_dump(mode="json") for item in existing.values()]},
            )
            return True

    def record_attempt(
        self,
        status: str,
        *,
        file_sha256: str | None = None,
        warning_count: int = 0,
        error_code: str | None = None,
        actor: dict[str, str | None] | None = None,
        resulting_catalog_version: str | None = None,
    ) -> None:
        with self._lock:
            payload = self._read_json(self.status_path, {})
            attempted_at = utc_now()
            payload["last_attempt"] = {
                "status": status,
                "attempted_at": attempted_at,
                "sha256": file_sha256,
                "warning_count": max(0, int(warning_count)),
                "error_code": error_code,
            }
            if actor and status in {
                "succeeded", "succeeded_with_warning", "already_active", "failed",
                "ONE_C_HISTORY_IN_USE", "ONE_C_HISTORY_UPDATE_IN_PROGRESS", "structure_confirmed",
            }:
                recent = payload.get("recent_audit")
                if not isinstance(recent, list):
                    recent = []
                recent.append({
                    "user_id": (actor.get("user_id") or "")[:128] or None,
                    "username": (actor.get("username") or "")[:128] or None,
                    "role": (actor.get("role") or "")[:20] or None,
                    "attempted_at": attempted_at,
                    "outcome": status,
                    "catalog_version": (resulting_catalog_version or "")[:100] or None,
                })
                payload["recent_audit"] = recent[-20:]
            self._atomic_json(self.status_path, payload)

    def active_metadata(self) -> dict | None:
        if not self.database_path.is_file():
            return None
        with self._lock:
            connection: sqlite3.Connection | None = None
            try:
                connection = self._connect()
                rows = connection.execute("SELECT key, value FROM import_metadata").fetchall()
                metadata = {str(row["key"]): json.loads(row["value"]) for row in rows}
                return metadata or None
            except (OSError, sqlite3.Error, ValueError, TypeError):
                return None
            finally:
                if connection is not None:
                    connection.close()

    def _original_source_path(self, file_sha256: str, *, create_parent: bool = False) -> Path:
        if not isinstance(file_sha256, str) or not _SHA256_RE.fullmatch(file_sha256):
            raise OneCHistoryReadError("Идентификатор исходной книги повреждён.")
        root = self.original_sources_root
        if os.path.lexists(root) and (root.is_symlink() or not root.is_dir()):
            raise OneCHistoryReadError("Хранилище исходных книг недоступно.")
        if create_parent:
            root_existed = root.exists()
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name == "nt" and not self._original_source_root_secured:
                self._restrict_windows_source_acl(root)
                self._original_source_root_secured = True
            try:
                root.chmod(0o700)
            except OSError:
                pass
            if not root_existed:
                self._fsync_directory_path(self.root)
        shard = root / file_sha256[:2]
        if os.path.lexists(shard) and (shard.is_symlink() or not shard.is_dir()):
            raise OneCHistoryReadError("Хранилище исходных книг повреждено.")
        if create_parent:
            shard_existed = shard.exists()
            shard.mkdir(mode=0o700, exist_ok=True)
            try:
                shard.chmod(0o700)
            except OSError:
                pass
            if not shard_existed:
                self._fsync_directory_path(root)
        return shard / f"{file_sha256}.xlsx"

    @staticmethod
    def _restrict_windows_source_acl(path: Path) -> None:
        try:
            identity = subprocess.run(
                ["whoami", "/user", "/fo", "csv", "/nh"],
                check=True, capture_output=True, text=True, timeout=10,
            )
            rows = csv.reader(line for line in identity.stdout.splitlines() if line.strip())
            sid = next(
                value[1] for value in rows
                if len(value) > 1 and re.fullmatch(r"S-\d-(?:\d+-)*\d+", value[1])
            )
            subprocess.run(
                [
                    "icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F",
                    "/grant", "*S-1-5-18:(OI)(CI)F", "/grant", "*S-1-5-32-544:(OI)(CI)F",
                ],
                check=True, capture_output=True, text=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError, StopIteration, IndexError, csv.Error) as exc:
            raise OneCHistoryReadError("Не удалось ограничить доступ к архиву исходных книг.") from exc

    @staticmethod
    def _source_file_digest(path: Path) -> tuple[str, int]:
        if path.is_symlink():
            raise OneCHistoryReadError("Исходная книга отсутствует или имеет небезопасный тип файла.")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        digest = hashlib.sha256()
        try:
            descriptor = os.open(path, flags)
        except OSError as exc:
            raise OneCHistoryReadError("Исходная книга отсутствует или недоступна.") from exc
        with os.fdopen(descriptor, "rb") as source:
            file_stat = os.fstat(source.fileno())
            if not stat.S_ISREG(file_stat.st_mode):
                raise OneCHistoryReadError("Исходная книга имеет небезопасный тип файла.")
            if file_stat.st_size <= 0 or file_stat.st_size > MAX_UPLOAD_BYTES:
                raise OneCHistoryReadError("Размер сохранённой исходной книги недопустим.")
            size = 0
            while chunk := source.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise OneCHistoryReadError("Размер сохранённой исходной книги недопустим.")
                digest.update(chunk)
            if size != file_stat.st_size:
                raise OneCHistoryReadError("Исходная книга изменилась во время проверки.")
        return digest.hexdigest(), size

    def _source_storage_bytes(self) -> int:
        root = self.original_sources_root
        if not root.exists():
            return 0
        total = 0
        for shard in root.iterdir():
            if shard.is_symlink():
                continue
            if not shard.is_dir():
                total += shard.stat().st_size
                continue
            for path in shard.iterdir():
                if path.is_symlink():
                    continue
                if path.is_file():
                    total += path.stat().st_size
        return total

    def cleanup_original_sources(self, *, now: float | None = None) -> dict[str, int]:
        """Retain sources for 365 days after last import; always pin the active source."""
        with self._lock:
            root = self.original_sources_root
            if not root.exists():
                return {"removed_sources": 0, "removed_bytes": 0, "removed_temps": 0}
            if root.is_symlink() or not root.is_dir():
                raise OneCHistoryReadError("Хранилище исходных книг недоступно.")
            active = self.active_metadata()
            snapshot_state_known = not os.path.lexists(self.database_path) or (
                isinstance(active, dict)
                and isinstance(active.get("sha256"), str)
                and bool(_SHA256_RE.fullmatch(active["sha256"]))
            )
            active = active if isinstance(active, dict) else {}
            pinned_shas = {active.get("sha256")}
            active_source = active.get("original_source")
            if isinstance(active_source, dict):
                pinned_shas.add(active_source.get("sha256"))
            cutoff = (time.time() if now is None else now) - ORIGINAL_SOURCE_RETENTION_SECONDS
            removed_sources = removed_bytes = removed_temps = 0
            for shard in root.iterdir():
                if shard.is_symlink() or not shard.is_dir():
                    continue
                for path in shard.iterdir():
                    try:
                        if path.is_symlink() or not path.is_file():
                            continue
                        modified = path.stat().st_mtime
                        if path.name.startswith(".source-") and path.name.endswith(".tmp"):
                            if modified < (time.time() if now is None else now) - ORIGINAL_SOURCE_TEMP_RETENTION_SECONDS:
                                path.unlink(missing_ok=True)
                                removed_temps += 1
                            continue
                        match = re.fullmatch(r"([a-f0-9]{64})\.xlsx", path.name)
                        if not match or shard.name != match.group(1)[:2]:
                            continue
                        if not snapshot_state_known:
                            continue
                        if match.group(1) in pinned_shas or modified >= cutoff:
                            continue
                        size = path.stat().st_size
                        try:
                            os.chmod(path, 0o600)
                        except OSError:
                            pass
                        path.unlink(missing_ok=True)
                        removed_sources += 1
                        removed_bytes += size
                    except OSError:
                        continue
                try:
                    shard.rmdir()
                except OSError:
                    pass
            return {
                "removed_sources": removed_sources,
                "removed_bytes": removed_bytes,
                "removed_temps": removed_temps,
            }

    def persist_original_source(
        self,
        source_path: Path,
        *,
        expected_sha256: str,
        expected_size_bytes: int,
    ) -> dict[str, Any]:
        """Durably publish exact original bytes under their content hash."""
        source_path = Path(source_path)
        try:
            actual_sha256, actual_size = self._source_file_digest(source_path)
        except (OSError, OneCHistoryReadError) as exc:
            raise OneCImportError("Не удалось проверить оригинал XLSX перед сохранением.") from exc
        if (
            actual_sha256 != expected_sha256
            or type(expected_size_bytes) is not int
            or actual_size != expected_size_bytes
        ):
            raise OneCImportError("Контрольная сумма оригинального XLSX изменилась; импорт отменён.")

        with self._lock:
            self.cleanup_original_sources()
            target = self._original_source_path(expected_sha256, create_parent=True)
            if os.path.lexists(target) and not target.is_symlink() and target.is_file():
                try:
                    stored_sha, stored_size = self._source_file_digest(target)
                    if stored_sha == expected_sha256 and stored_size == actual_size:
                        os.utime(target, None)
                        try:
                            os.chmod(target, 0o400)
                        except OSError:
                            pass
                        return self._original_source_descriptor(target, expected_sha256, actual_size)
                except (OSError, OneCHistoryReadError):
                    pass

            used_bytes = self._source_storage_bytes()
            if os.path.lexists(target) and not target.is_symlink() and target.is_file():
                used_bytes -= target.stat().st_size
            if used_bytes + actual_size > MAX_ORIGINAL_SOURCE_STORAGE_BYTES:
                raise OneCImportError(
                    "Архив исходных XLSX достиг лимита хранения. Освободите место по политике хранения и повторите импорт."
                )

            descriptor = None
            temporary: Path | None = None
            replaced = False
            try:
                descriptor, temporary_name = tempfile.mkstemp(
                    prefix=".source-", suffix=".tmp", dir=target.parent,
                )
                temporary = Path(temporary_name)
                try:
                    os.chmod(temporary, 0o600)
                except OSError:
                    pass
                digest = hashlib.sha256()
                size = 0
                with source_path.open("rb") as source, os.fdopen(descriptor, "wb") as destination:
                    descriptor = None
                    while chunk := source.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_UPLOAD_BYTES:
                            raise OneCImportError("Размер оригинального XLSX превышает допустимый предел.")
                        digest.update(chunk)
                        if destination.write(chunk) != len(chunk):
                            raise OSError("short write")
                    destination.flush()
                    os.fsync(destination.fileno())
                if size != expected_size_bytes or digest.hexdigest() != expected_sha256:
                    raise OneCImportError("Контрольная сумма оригинального XLSX изменилась; импорт отменён.")
                if target.exists() and not target.is_symlink() and target.is_file():
                    try:
                        os.chmod(target, 0o600)
                    except OSError:
                        pass
                os.replace(temporary, target)
                replaced = True
                try:
                    os.chmod(target, 0o400)
                except OSError:
                    pass
                self._fsync_directory_path(target.parent)
                return self._original_source_descriptor(target, expected_sha256, actual_size)
            except Exception:
                if descriptor is not None:
                    os.close(descriptor)
                if not replaced and target.exists() and not target.is_symlink() and target.is_file():
                    try:
                        os.chmod(target, 0o400)
                    except OSError:
                        pass
                raise
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)

    @staticmethod
    def _original_source_descriptor(path: Path, file_sha256: str, size_bytes: int) -> dict[str, Any]:
        stored_at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
        return {
            "sha256": file_sha256,
            "size_bytes": size_bytes,
            "parser_version": PARSER_VERSION,
            "stored_at": stored_at,
        }

    def read_original_source(self, file_sha256: str, *, expected_size_bytes: int | None = None) -> bytes:
        """Read and verify one private archived source; no HTTP route exposes this method."""
        path = self._original_source_path(file_sha256)
        try:
            if path.is_symlink() or not path.is_file():
                raise OneCHistoryReadError("Сохранённый оригинал XLSX отсутствует.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            with os.fdopen(descriptor, "rb") as source:
                file_stat = os.fstat(source.fileno())
                size = file_stat.st_size
                if not stat.S_ISREG(file_stat.st_mode):
                    raise OneCHistoryReadError("Сохранённый оригинал XLSX имеет небезопасный тип файла.")
                if size <= 0 or size > MAX_UPLOAD_BYTES or (expected_size_bytes is not None and size != expected_size_bytes):
                    raise OneCHistoryReadError("Размер сохранённого оригинала XLSX не совпадает со snapshot.")
                payload = source.read(MAX_UPLOAD_BYTES + 1)
            if len(payload) != size or hashlib.sha256(payload).hexdigest() != file_sha256:
                raise OneCHistoryReadError("Сохранённый оригинал XLSX повреждён или не совпадает по SHA-256.")
            return payload
        except OSError as exc:
            raise OneCHistoryReadError("Сохранённый оригинал XLSX недоступен.") from exc

    def has_valid_original_source(self, snapshot_metadata: dict) -> bool:
        source = snapshot_metadata.get("original_source") if isinstance(snapshot_metadata, dict) else None
        if not isinstance(source, dict):
            return False
        file_sha256 = snapshot_metadata.get("sha256")
        parser_version = snapshot_metadata.get("parser_version")
        if (
            source.get("sha256") != file_sha256
            or source.get("parser_version") != parser_version
            or type(source.get("size_bytes")) is not int
            or source["size_bytes"] <= 0
        ):
            return False
        try:
            self.read_original_source(file_sha256, expected_size_bytes=source["size_bytes"])
            return True
        except OneCHistoryReadError:
            return False

    @staticmethod
    def _parsed_row_ledger_is_valid(parsed: ParsedWorkbook) -> bool:
        rows = parsed.row_ledger
        if (
            not rows
            or len({row.source_row for row in rows}) != len(rows)
            or rows != sorted(rows, key=lambda row: row.source_row)
            or len(rows) > MAX_ROWS + MAX_HEADER_SCAN_ROWS
        ):
            return False
        for row in rows:
            if (
                type(row.source_row) is not int
                or row.source_row < 1 or row.source_row > MAX_EXCEL_ROWS
                or row.role not in {"header", "preamble", "group", "event", "total", "skipped", "uncertain"}
                or row.status not in {"interpreted", "ignored", "uncertain"}
                or not isinstance(row.classification_basis, dict)
                or not _SHA256_RE.fullmatch(row.evidence_sha256)
                or type(row.evidence_cell_count) is not int or row.evidence_cell_count < 1
            ):
                return False
            if row.role == "event":
                if row.group_number is None or not row.group_id or not row.event_id:
                    return False
            elif row.role == "group":
                if row.group_number is None or not row.group_id or row.event_id is not None:
                    return False
            elif row.group_number is not None or row.group_id is not None or row.event_id is not None:
                return False
        event_rows = {row.event_id: row for row in rows if row.role == "event"}
        expected_events = {
            f"{parsed.file_sha256}:{parsed.sheet_name}:{event.source_row}": event
            for event in parsed.events
        }
        if set(event_rows) != set(expected_events):
            return False
        for event_id, event in expected_events.items():
            row = event_rows[event_id]
            if (
                row.source_row != event.source_row
                or row.group_number != event.group_number
                or row.group_id != source_group_id(parsed.file_sha256, parsed.sheet_name, event.group_number)
            ):
                return False
        group_rows = {row.group_number: row.group_id for row in rows if row.role == "group"}
        if parsed.layout_type == "hierarchical_grouped":
            if len(group_rows) != parsed.group_count:
                return False
        else:
            for row in rows:
                if row.role == "event":
                    group_rows.setdefault(row.group_number, row.group_id)
        return (
            len(group_rows) == parsed.group_count
            and compute_row_ledger_sha256(
                rows,
                source_sha256=parsed.file_sha256,
                sheet_name=parsed.sheet_name,
                parser_version=PARSER_VERSION,
                interpretation_sha256=parsed.row_ledger_interpretation_sha256,
            ) == parsed.row_ledger_sha256
        )

    def _validate_row_ledger_snapshot(
        self,
        path: Path,
        expected_metadata: dict | None = None,
        *,
        verify_source: bool = False,
    ) -> None:
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(path)
            raw_metadata = connection.execute(
                "SELECT key,value FROM import_metadata"
            ).fetchall()
            metadata = {str(row["key"]): json.loads(row["value"]) for row in raw_metadata}
            if expected_metadata is not None and any(
                metadata.get(key) != expected_metadata.get(key)
                for key in ("sha256", "parser_version", "semantic_import_fingerprint")
            ):
                raise OneCHistoryReadError("Реестр строк не совпадает с ожидаемым snapshot.")
            descriptor = metadata.get("row_ledger")
            if not isinstance(descriptor, dict):
                raise OneCHistoryReadError("В snapshot отсутствует проверяемый реестр строк.")
            source_sha = metadata.get("sha256")
            sheet_name = metadata.get("sheet_name")
            parser_version = metadata.get("parser_version")
            interpretation_sha = descriptor.get("interpretation_sha256")
            ledger_sha = descriptor.get("row_ledger_sha256")
            event_header_row = descriptor.get("event_header_row")
            row_count = descriptor.get("row_count")
            group_count = descriptor.get("group_count")
            event_count = descriptor.get("event_count")
            if (
                descriptor.get("version") != ROW_LEDGER_VERSION
                or descriptor.get("evidence_format") != ROW_EVIDENCE_FORMAT
                or descriptor.get("source_sha256") != source_sha
                or descriptor.get("sheet_name") != sheet_name
                or descriptor.get("parser_version") != parser_version
                or type(parser_version) is not int
                or not isinstance(sheet_name, str) or not sheet_name
                or not isinstance(source_sha, str) or not _SHA256_RE.fullmatch(source_sha)
                or not isinstance(interpretation_sha, str) or not _SHA256_RE.fullmatch(interpretation_sha)
                or not isinstance(ledger_sha, str) or not _SHA256_RE.fullmatch(ledger_sha)
                or type(event_header_row) is not int or not 1 <= event_header_row <= MAX_HEADER_SCAN_ROWS
                or type(row_count) is not int or not 1 <= row_count <= MAX_ROWS + MAX_HEADER_SCAN_ROWS
                or type(group_count) is not int or group_count < 1
                or type(event_count) is not int or event_count < 1
            ):
                raise OneCHistoryReadError("Метаданные реестра строк повреждены.")

            raw_rows = connection.execute(
                "SELECT source_row,role,status,classification_basis_json,group_number,group_id,event_id,"
                "evidence_sha256,evidence_cell_count FROM source_row_ledger ORDER BY source_row"
            ).fetchall()
            rows: list[ParsedSourceRow] = []
            for raw in raw_rows:
                basis = json.loads(raw["classification_basis_json"])
                if not isinstance(basis, dict):
                    raise OneCHistoryReadError("Основание классификации строки повреждено.")
                rows.append(ParsedSourceRow(
                    source_row=int(raw["source_row"]),
                    role=str(raw["role"]),
                    status=str(raw["status"]),
                    classification_basis=basis,
                    group_number=raw["group_number"],
                    group_id=raw["group_id"],
                    event_id=raw["event_id"],
                    evidence_sha256=str(raw["evidence_sha256"]),
                    evidence_cell_count=int(raw["evidence_cell_count"]),
                ))
            if len(rows) != row_count or not self._ledger_rows_are_well_formed(rows):
                raise OneCHistoryReadError("Реестр строк неполон или повреждён.")
            if compute_row_ledger_sha256(
                rows,
                source_sha256=source_sha,
                sheet_name=sheet_name,
                parser_version=parser_version,
                interpretation_sha256=interpretation_sha,
            ) != ledger_sha:
                raise OneCHistoryReadError("Контрольная сумма реестра строк не совпадает.")

            events = connection.execute(
                "SELECT event_id,item_id,source_sheet,source_row,price_usable,source_facts_json FROM purchase_events"
            ).fetchall()
            if len(events) != event_count:
                raise OneCHistoryReadError("Реестр строк не совпадает с числом событий snapshot.")
            events_by_id = {str(row["event_id"]): row for row in events}
            event_rows = {row.event_id: row for row in rows if row.role == "event"}
            if set(events_by_id) != set(event_rows):
                raise OneCHistoryReadError("Ссылки событий в реестре строк не совпадают с snapshot.")

            groups = connection.execute(
                "SELECT group_id,group_number,source_row,source_role,item_id,evidence_sha256 FROM source_groups"
            ).fetchall()
            if len(groups) != group_count:
                raise OneCHistoryReadError("Реестр групп не совпадает с числом групп snapshot.")
            groups_by_id = {str(row["group_id"]): row for row in groups}
            if len(groups_by_id) != group_count:
                raise OneCHistoryReadError("Реестр содержит повторные ссылки на группы.")
            rows_by_source = {row.source_row: row for row in rows}
            for group in groups:
                ledger_row = rows_by_source.get(int(group["source_row"]))
                expected_role = "group" if group["source_role"] == "group" else "event"
                if (
                    ledger_row is None
                    or ledger_row.role != expected_role
                    or ledger_row.group_number != group["group_number"]
                    or ledger_row.group_id != group["group_id"]
                    or ledger_row.evidence_sha256 != group["evidence_sha256"]
                ):
                    raise OneCHistoryReadError("Ссылка группы в реестре строк повреждена.")
            for event_id, ledger_row in event_rows.items():
                event = events_by_id[event_id]
                group = groups_by_id.get(str(ledger_row.group_id))
                if (
                    ledger_row.source_row != event["source_row"]
                    or event["source_sheet"] != sheet_name
                    or group is None
                    or group["group_number"] != ledger_row.group_number
                    or (group["item_id"] is not None and group["item_id"] != event["item_id"])
                ):
                    raise OneCHistoryReadError("Ссылка события или группы в реестре строк повреждена.")
                if parser_version >= DOCUMENT_IDENTITY_CLASSIFICATION_PARSER_VERSION:
                    event_facts = json.loads(event["source_facts_json"])
                    basis = ledger_row.classification_basis
                    identity_keys = (
                        "document_identity_status", "document_identity_basis", "document_identity_key_sha256",
                        "document_identity_conflict_fields", "document_identity_related_source_rows",
                        "document_identity_related_source_count",
                    )
                    if (
                        not isinstance(event_facts, dict)
                        or any(event_facts.get(key) != basis.get(key) for key in identity_keys)
                        or (event_facts.get("document_identity_status") == "conflict"
                            and (event["price_usable"] != 0 or ledger_row.status != "uncertain"))
                    ):
                        raise OneCHistoryReadError("Документная идентичность не совпадает с реестром строк.")
            if any(
                selected_row not in rows_by_source or rows_by_source[selected_row].role != "header"
                for selected_row in descriptor.get("selected_header_rows", [])
            ):
                raise OneCHistoryReadError("Выбранные заголовки отсутствуют в реестре строк.")

            if verify_source:
                source_descriptor = metadata.get("original_source")
                if not isinstance(source_descriptor, dict) or source_descriptor.get("sha256") != source_sha:
                    raise OneCHistoryReadError("Исходный XLSX не связан с реестром строк.")
                source_path = self._original_source_path(source_sha)
                try:
                    verify_row_ledger_source(
                        source_path,
                        sheet_name=sheet_name,
                        event_header_row=event_header_row,
                        row_ledger=rows,
                    )
                except OneCImportError as exc:
                    raise OneCHistoryReadError(str(exc)) from exc
        except OneCHistoryReadError:
            raise
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError) as exc:
            raise OneCHistoryReadError("Реестр строк snapshot недоступен или повреждён.") from exc
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _ledger_rows_are_well_formed(rows: list[ParsedSourceRow]) -> bool:
        if len({row.source_row for row in rows}) != len(rows):
            return False
        if rows != sorted(rows, key=lambda row: row.source_row):
            return False
        for row in rows:
            if (
                type(row.source_row) is not int or not 1 <= row.source_row <= MAX_EXCEL_ROWS
                or row.role not in {"header", "preamble", "group", "event", "total", "skipped", "uncertain"}
                or row.status not in {"interpreted", "ignored", "uncertain"}
                or not isinstance(row.classification_basis, dict)
                or not _SHA256_RE.fullmatch(row.evidence_sha256)
                or type(row.evidence_cell_count) is not int or row.evidence_cell_count < 1
            ):
                return False
            if row.role in {"group", "event"}:
                if type(row.group_number) is not int or row.group_number < 1 or not isinstance(row.group_id, str):
                    return False
            elif row.group_number is not None or row.group_id is not None:
                return False
            if row.role == "event":
                if not isinstance(row.event_id, str):
                    return False
            elif row.event_id is not None:
                return False
        return True

    def has_valid_row_ledger(self, snapshot_metadata: dict) -> bool:
        if not isinstance(snapshot_metadata, dict) or not isinstance(snapshot_metadata.get("row_ledger"), dict):
            return False
        try:
            self._validate_row_ledger_snapshot(self.database_path, snapshot_metadata)
            return True
        except OneCHistoryReadError:
            return False

    @staticmethod
    def _metadata_and_version(connection: sqlite3.Connection) -> tuple[dict[str, Any], str]:
        try:
            rows = connection.execute(
                "SELECT key, value FROM import_metadata "
                "WHERE key IN ('sha256','semantic_import_fingerprint','item_count','event_count')"
            ).fetchall()
            values = {str(row["key"]): json.loads(row["value"]) for row in rows}
            source_sha = values.get("sha256")
            semantic_fingerprint = values.get("semantic_import_fingerprint")
            if not (
                isinstance(source_sha, str)
                and len(source_sha) == 64
                and all(char in "0123456789abcdef" for char in source_sha.casefold())
                and isinstance(semantic_fingerprint, str)
                and len(semantic_fingerprint) == 64
                and all(char in "0123456789abcdef" for char in semantic_fingerprint.casefold())
            ):
                raise ValueError("missing snapshot identity")
            if any(type(values.get(key)) is not int or values[key] < 0 for key in ("item_count", "event_count")):
                raise ValueError("invalid snapshot counts")
            identity = f"{source_sha.casefold()}:{semantic_fingerprint.casefold()}".encode("ascii")
            version = "1c-" + hashlib.sha256(identity).hexdigest()[:24]
            return values, version
        except (sqlite3.Error, ValueError, TypeError, UnicodeError) as exc:
            raise OneCHistoryReadError("История закупок недоступна") from exc

    def _metadata_for_path(self, path: Path) -> dict[str, Any]:
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(path)
            rows = connection.execute("SELECT key, value FROM import_metadata").fetchall()
            return {str(row["key"]): json.loads(row["value"]) for row in rows}
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            raise OneCHistoryReadError("Проверочный снимок истории недоступен.") from exc
        finally:
            if connection is not None:
                connection.close()

    def catalog_version(self) -> str | None:
        """Return a deterministic version for the active snapshot, or None if absent."""

        if not self.database_path.is_file():
            return None
        with self._lock:
            connection: sqlite3.Connection | None = None
            try:
                connection = self._connect()
                _, version = self._metadata_and_version(connection)
                return version
            except OneCHistoryReadError:
                raise
            except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
                raise OneCHistoryReadError("История закупок недоступна") from exc
            finally:
                if connection is not None:
                    connection.close()

    def sourcing_status(self) -> dict[str, Any]:
        """Return only safe aggregate facts for authenticated sourcing UI."""

        unavailable = {
            "available": False,
            "catalog_version": None,
            "period_start": None,
            "period_end": None,
            "imported_at": None,
            "item_count": 0,
            "event_count": 0,
            "usable_price_event_count": 0,
        }
        if not self.database_path.is_file():
            return unavailable
        connection: sqlite3.Connection | None = None
        with self._lock:
            try:
                connection = self._connect()
                rows = connection.execute("SELECT key, value FROM import_metadata").fetchall()
                metadata = {str(row["key"]): json.loads(row["value"]) for row in rows}
                if not metadata:
                    return unavailable
                identity, version = self._metadata_and_version(connection)
                usable_count = metadata.get("usable_price_event_count")
                if type(usable_count) is not int or usable_count < 0:
                    return unavailable

                def safe_date(value: Any) -> str | None:
                    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                        return None
                    try:
                        datetime.strptime(value, "%Y-%m-%d")
                    except ValueError:
                        return None
                    return value

                imported_at = metadata.get("imported_at")
                if not isinstance(imported_at, str) or len(imported_at) > 40:
                    imported_at = None
                else:
                    try:
                        datetime.fromisoformat(imported_at.replace("Z", "+00:00"))
                    except ValueError:
                        imported_at = None
                return {
                    "available": True,
                    "catalog_version": version,
                    "period_start": safe_date(metadata.get("period_start")),
                    "period_end": safe_date(metadata.get("period_end")),
                    "imported_at": imported_at,
                    "item_count": identity["item_count"],
                    "event_count": identity["event_count"],
                    "usable_price_event_count": usable_count,
                }
            except (OSError, sqlite3.Error, ValueError, TypeError, UnicodeError, OneCHistoryReadError):
                return unavailable
            finally:
                if connection is not None:
                    connection.close()

    @staticmethod
    def _json_object(value: Any) -> tuple[dict[str, Any], bool]:
        try:
            parsed = json.loads(value) if isinstance(value, str) else None
        except (ValueError, TypeError):
            return {}, False
        return (parsed, True) if isinstance(parsed, dict) else ({}, False)

    @staticmethod
    def _decimal(value: Any) -> tuple[Decimal | None, bool]:
        if value is None:
            return None, True
        if not isinstance(value, str):
            return None, False
        if value == "":
            return None, True
        try:
            parsed = Decimal(str(value))
            return (parsed, parsed.is_finite()) if parsed.is_finite() else (None, False)
        except (InvalidOperation, TypeError, ValueError):
            return None, False

    @staticmethod
    def _source_text(value: Any) -> tuple[str, bool]:
        if value is None:
            return "", True
        if isinstance(value, str):
            return value, True
        return "", False

    @staticmethod
    def _source_row(value: Any) -> tuple[int, bool]:
        try:
            return int(value), True
        except (TypeError, ValueError, OverflowError):
            return 0, False

    @staticmethod
    def _identity_fact_key(value: str) -> str:
        normalized = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
        return re.sub(r"[^a-zа-я0-9]+", "", normalized)

    @staticmethod
    def _item_code_key(value: str) -> str:
        return unicodedata.normalize("NFKC", value).strip()

    def read_catalog_snapshot(self) -> OneCHistoryCatalogSnapshot | None:
        """Read one consistent immutable projection of the active snapshot."""
        return self._read_catalog_snapshot(self.database_path)

    def _read_catalog_snapshot(self, database_path: Path) -> OneCHistoryCatalogSnapshot | None:
        """Run the canonical reader against an explicit snapshot file."""
        if not database_path.is_file():
            return None
        with self._lock:
            connection: sqlite3.Connection | None = None
            try:
                connection = (
                    self._connect()
                    if database_path == self.database_path
                    else self._connect(database_path)
                )
                metadata, version = self._metadata_and_version(connection)
                item_rows = connection.execute(
                    "SELECT item_id,source_item_code,display_name,raw_unit,unit_family,"
                    "identity_quality,group_number,descriptive_facts_json "
                    "FROM nomenclature_items ORDER BY item_id"
                ).fetchall()
                variant_rows = connection.execute(
                    "SELECT variant_id,item_id,item_name,raw_unit,unit_family,article,"
                    "manufacturer,characteristic,first_source_row "
                    "FROM nomenclature_descriptive_variants "
                    "ORDER BY item_id,item_name,variant_id"
                ).fetchall()
                event_rows = connection.execute(
                    "SELECT event_id,item_id,item_code,item_name,document_date,document_type,counterparty,"
                    "quantity_decimal,reported_unit_price_gross_decimal,"
                    "effective_unit_price_gross_decimal,amount_gross_decimal,price_usable,"
                    "price_basis,raw_unit,unit_family,source_row,parser_version,document_reference,"
                    "optional_facts_json,source_facts_json "
                    "FROM purchase_events ORDER BY item_id,document_date DESC,source_row DESC,event_id DESC"
                ).fetchall()

                item_payload: dict[str, dict[str, Any]] = {}
                for row in item_rows:
                    item_id, id_valid = self._source_text(row["item_id"])
                    display_name, name_valid = self._source_text(row["display_name"])
                    raw_unit, unit_valid = self._source_text(row["raw_unit"])
                    identity_quality, quality_valid = self._source_text(row["identity_quality"])
                    source_code, code_valid = self._source_text(row["source_item_code"])
                    family, family_valid = self._source_text(row["unit_family"])
                    facts, facts_valid = self._json_object(row["descriptive_facts_json"])
                    group_number, group_valid = (None, True)
                    if row["group_number"] is not None:
                        try:
                            group_number = int(row["group_number"])
                        except (TypeError, ValueError, OverflowError):
                            group_valid = False
                    projected_facts: dict[str, str] = {}
                    fact_keys: dict[str, str] = {}
                    for field in ("article", "manufacturer", "characteristic"):
                        text, valid = self._source_text(facts.get(field))
                        facts_valid = facts_valid and valid
                        projected_facts[field] = text
                        fact_keys[field] = self._identity_fact_key(text)
                    integrity_conflicts: set[str] = set()
                    if not facts_valid:
                        integrity_conflicts.add("malformed_descriptive_provenance")
                    canonical_code_key = self._item_code_key(source_code)
                    if (not code_valid) or (source_code and not canonical_code_key):
                        integrity_conflicts.add("item_code_conflict")
                    canonical_family = normalize_unit_family(raw_unit)
                    if canonical_family:
                        known_unit_families = {canonical_family}
                    else:
                        known_unit_families = set()
                    if (canonical_family or family) and family != (canonical_family or ""):
                        integrity_conflicts.add("unit_family_provenance_invalid")
                    if not item_id or item_id in item_payload or not display_name:
                        if item_id and not display_name:
                            missing_name_rows = [
                                self._source_row(event_row["source_row"])
                                for event_row in event_rows
                                if event_row["item_id"] == item_id
                                and not self._source_text(event_row["item_name"])[0]
                            ]
                            source_rows = [row for row, valid in missing_name_rows if valid]
                            if source_rows:
                                raise OneCHistoryReadError(
                                    f"Строка {min(source_rows)}: в закупочном событии отсутствует наименование номенклатуры."
                                )
                        raise OneCHistoryReadError("История закупок недоступна")
                    item_payload[item_id] = {
                        "item_id": item_id,
                        "source_item_code": source_code,
                        "display_name": display_name,
                        "raw_unit": raw_unit,
                        "unit_family": family or None,
                        "identity_quality": identity_quality,
                        "group_number": group_number,
                        "facts": projected_facts,
                        "variants": [],
                        "events": [],
                        "valid": all((id_valid, name_valid, unit_valid, quality_valid, code_valid, family_valid, facts_valid, group_valid)),
                        "integrity_conflicts": integrity_conflicts,
                        "known_unit_families": known_unit_families,
                        "descriptive_values": {
                            field: {fact_key} if fact_key else set()
                            for field, fact_key in fact_keys.items()
                        },
                    }

                for row in variant_rows:
                    item_id, item_valid = self._source_text(row["item_id"])
                    if item_id not in item_payload:
                        raise OneCHistoryReadError("История закупок недоступна")
                    texts = [self._source_text(row[key]) for key in ("variant_id", "item_name", "raw_unit", "unit_family", "article", "manufacturer", "characteristic")]
                    source_row, source_row_valid = self._source_row(row["first_source_row"])
                    values = [entry[0] for entry in texts]
                    valid = item_valid and source_row_valid and all(entry[1] for entry in texts)
                    required_variant_fields_present = bool(values[0] and values[1] and values[2])
                    if not required_variant_fields_present or not source_row_valid:
                        valid = False
                        item_payload[item_id]["integrity_conflicts"].add("missing_variant_provenance")
                    if not all(entry[1] for entry in texts):
                        item_payload[item_id]["integrity_conflicts"].add("malformed_descriptive_provenance")
                    variant_family = normalize_unit_family(values[2])
                    declared_variant_family = values[3]
                    if variant_family:
                        item_payload[item_id]["known_unit_families"].add(variant_family)
                    if (variant_family or declared_variant_family) and declared_variant_family != (variant_family or ""):
                        item_payload[item_id]["integrity_conflicts"].add("unit_family_provenance_invalid")
                    for field, value in zip(("article", "manufacturer", "characteristic"), values[4:7]):
                        fact_key = self._identity_fact_key(value)
                        if fact_key:
                            item_payload[item_id]["descriptive_values"][field].add(fact_key)
                    item_payload[item_id]["variants"].append(OneCHistoryVariant(
                        variant_id=values[0], item_name=values[1], raw_unit=values[2],
                        unit_family=values[3] or None, article=values[4], manufacturer=values[5],
                        characteristic=values[6], first_source_row=source_row, provenance_valid=valid,
                    ))
                for payload in item_payload.values():
                    if not payload["variants"]:
                        payload["integrity_conflicts"].add("missing_variant_provenance")

                for row in event_rows:
                    item_id, item_valid = self._source_text(row["item_id"])
                    if item_id not in item_payload:
                        raise OneCHistoryReadError("История закупок недоступна")
                    event_code, event_code_valid = self._source_text(row["item_code"])
                    event_name, event_name_valid = self._source_text(row["item_name"])
                    payload = item_payload[item_id]
                    canonical_code = payload["source_item_code"]
                    canonical_code_key = self._item_code_key(canonical_code)
                    code_consistent = True
                    if not event_code_valid:
                        payload["integrity_conflicts"].add("item_code_conflict")
                        code_consistent = False
                    elif canonical_code_key:
                        event_code_key = self._item_code_key(event_code)
                        if not event_code_key:
                            payload["integrity_conflicts"].add("missing_event_item_code")
                            code_consistent = False
                        elif canonical_code_key != event_code_key:
                            payload["integrity_conflicts"].add("item_code_conflict")
                            code_consistent = False
                    elif event_code:
                        # A weak identity never acquires a code from one of its events.
                        payload["integrity_conflicts"].add("item_code_conflict")
                        code_consistent = False
                    if not event_name:
                        payload["integrity_conflicts"].add("missing_variant_provenance")
                    string_fields = (
                        "event_id", "document_date", "document_type", "document_reference", "counterparty",
                        "price_basis", "raw_unit", "unit_family",
                    )
                    text_pairs = {field: self._source_text(row[field]) for field in string_fields}
                    numeric_pairs = [self._decimal(row[field]) for field in (
                        "quantity_decimal", "reported_unit_price_gross_decimal",
                        "effective_unit_price_gross_decimal", "amount_gross_decimal",
                    )]
                    optional_facts, optional_valid = self._json_object(row["optional_facts_json"])
                    source_facts, source_facts_valid = self._json_object(row["source_facts_json"])
                    operation_kind = ""
                    operation_status = ""
                    operation_basis = ""
                    operation_keys = ("operation_kind", "operation_status", "operation_basis")
                    operation_metadata_present = any(key in source_facts for key in operation_keys)
                    operation_metadata_valid = True
                    try:
                        event_parser_version = int(row["parser_version"])
                    except (TypeError, ValueError, OverflowError):
                        event_parser_version = 0
                        operation_metadata_valid = False
                    currency_classification = classify_source_currency(
                        source_facts, optional_facts,
                        organization_currency=source_facts.get("organization_currency"),
                    )
                    currency_metadata_valid = True
                    if event_parser_version >= CURRENCY_CLASSIFICATION_PARSER_VERSION:
                        expected_currency_evidence = [list(item) for item in currency_classification["evidence"]]
                        stored_currency_evidence = source_facts.get("currency_evidence")
                        currency_metadata_valid = (
                            source_facts.get("currency_status") == currency_classification["status"]
                            and source_facts.get("currency_code") == currency_classification["code"]
                            and source_facts.get("currency_basis") == currency_classification["basis"]
                            and source_facts.get("currency_source_value") == currency_classification["source_value"]
                            and source_facts.get("group_currency_source_value") == currency_classification["group_source_value"]
                            and stored_currency_evidence == expected_currency_evidence
                        )
                        if not currency_metadata_valid:
                            currency_classification = {
                                **currency_classification,
                                "status": "uncertain",
                                "code": "",
                                "basis": "malformed_currency_provenance",
                            }
                    tax_classification = {
                        "tax_basis_status": "unknown",
                        "tax_basis": "unknown",
                        "tax_basis_basis": "legacy_tax_basis_unverified",
                        "tax_basis_evidence": [],
                    }
                    tax_metadata_valid = False
                    if event_parser_version >= TAX_BASIS_CLASSIFICATION_PARSER_VERSION:
                        expected_tax = classify_source_tax_basis(source_facts)
                        tax_metadata_valid = (
                            all(
                                isinstance(source_facts.get(key), (str, type(None)))
                                for key in (
                                    "reported_unit_price_header", "amount_header", "vat_rate_header",
                                    "vat_rate_source_value", "group_vat_rate",
                                )
                            )
                            and source_facts.get("tax_basis_status") == expected_tax["tax_basis_status"]
                            and source_facts.get("tax_basis") == expected_tax["tax_basis"]
                            and source_facts.get("tax_basis_basis") == expected_tax["tax_basis_basis"]
                            and source_facts.get("tax_basis_evidence") == expected_tax["tax_basis_evidence"]
                            and source_facts.get("group_vat_rate_source_value") == expected_tax["group_vat_rate_source_value"]
                        )
                        if tax_metadata_valid:
                            tax_classification = expected_tax
                        else:
                            tax_classification["tax_basis_basis"] = "malformed_tax_provenance"
                    if event_parser_version >= OPERATION_CLASSIFICATION_PARSER_VERSION and not operation_metadata_present:
                        operation_metadata_valid = False
                        operation_kind = "unknown"
                        operation_status = "uncertain"
                        operation_basis = "malformed_operation_provenance"
                    if operation_metadata_present:
                        operation_kind_value = source_facts.get("operation_kind")
                        operation_status_value = source_facts.get("operation_status")
                        operation_basis_value = source_facts.get("operation_basis")
                        allowed_operation_kinds = {
                            "receipt", "advance_report", "return", "adjustment", "cancellation", "unknown",
                        }
                        allowed_operation_statuses = {"confirmed", "review_required", "uncertain"}
                        allowed_operation_bases = {
                            "document_type_and_reference_agree", "explicit_document_type", "document_reference",
                            "document_type_reference_conflict", "unrecognized_explicit_document_type",
                            "unrecognized_document_operation",
                            "purchase_document_negative_financial_sign", "return_quantity_amount_sign_conflict",
                            "return_without_negative_quantity_or_amount", "return_reported_price_sign_conflict",
                            "return_document_and_negative_source_value",
                            "recognized_correction_price_impact_unresolved",
                        }
                        operation_metadata_valid = (
                            isinstance(operation_kind_value, str) and operation_kind_value in allowed_operation_kinds
                            and isinstance(operation_status_value, str) and operation_status_value in allowed_operation_statuses
                            and isinstance(operation_basis_value, str) and operation_basis_value in allowed_operation_bases
                        )
                        if operation_metadata_valid:
                            operation_kind = operation_kind_value
                            operation_status = operation_status_value
                            operation_basis = operation_basis_value
                        else:
                            # Malformed new provenance must never fall through to legacy price eligibility.
                            operation_kind = "unknown"
                            operation_status = "uncertain"
                            operation_basis = "malformed_operation_provenance"
                    numeric_statuses = [
                        source_facts.get(f"{field}_parse_status")
                        for field in ("quantity", "reported_unit_price_gross", "amount_gross")
                    ]
                    allowed_numeric_statuses = {None, "missing", "valid", "invalid", "ambiguous"}
                    numeric_status_provenance_valid = (
                        source_facts_valid
                        and all(
                            status is None or (isinstance(status, str) and status in allowed_numeric_statuses)
                            for status in numeric_statuses
                        )
                    )
                    source_numeric_values_valid = (
                        numeric_status_provenance_valid
                        and not any(status in {"invalid", "ambiguous"} for status in numeric_statuses)
                    )
                    warehouse_value = optional_facts.get("warehouse")
                    warehouse = ""
                    if isinstance(warehouse_value, str) and len(warehouse_value) <= 32_767:
                        try:
                            warehouse_value.encode("utf-8")
                        except UnicodeEncodeError:
                            pass
                        else:
                            warehouse = warehouse_value
                    if not optional_valid:
                        payload["integrity_conflicts"].add("malformed_descriptive_provenance")
                    currency = (
                        currency_classification["code"]
                        if currency_classification["status"] == "confirmed" else ""
                    )
                    currency_valid = isinstance(currency_classification["source_value"], (str, type(None))) and isinstance(
                        currency_classification["group_source_value"], (str, type(None)),
                    ) and currency_metadata_valid
                    event_fact_keys: dict[str, str] = {}
                    event_facts_valid = True
                    for field in ("article", "manufacturer", "characteristic"):
                        fact, fact_valid = self._source_text(optional_facts.get(field))
                        event_facts_valid = event_facts_valid and fact_valid
                        event_fact_keys[field] = self._identity_fact_key(fact)
                        if event_fact_keys[field]:
                            payload["descriptive_values"][field].add(event_fact_keys[field])
                    if not event_facts_valid:
                        payload["integrity_conflicts"].add("malformed_descriptive_provenance")
                    event_unit = text_pairs["raw_unit"][0]
                    event_family = normalize_unit_family(event_unit)
                    declared_event_family = text_pairs["unit_family"][0]
                    if event_family:
                        payload["known_unit_families"].add(event_family)
                    if (event_family or declared_event_family) and declared_event_family != (event_family or ""):
                        payload["integrity_conflicts"].add("unit_family_provenance_invalid")
                    source_row, source_row_valid = self._source_row(row["source_row"])
                    stable_reference_value = source_facts.get("document_stable_reference")
                    line_number_value = source_facts.get("document_line_number")
                    document_stable_reference, stable_reference_valid = self._source_text(stable_reference_value)
                    document_line_number, line_number_valid = self._source_text(line_number_value)
                    document_identity_status = "legacy_unverified"
                    document_identity_basis = "legacy_document_identity_unverified"
                    document_identity_key_sha256 = ""
                    document_identity_conflict_fields: tuple[str, ...] = ()
                    document_identity_related_source_rows: tuple[int, ...] = ()
                    document_identity_related_source_count = 0
                    document_identity_metadata_valid = (
                        stable_reference_valid and line_number_valid
                        and len(document_stable_reference) <= 32_767
                        and len(document_line_number) <= 32_767
                    )
                    if event_parser_version >= DOCUMENT_IDENTITY_CLASSIFICATION_PARSER_VERSION:
                        allowed_document_identity = {
                            "unverified": "stable_document_reference_or_line_missing_or_invalid",
                            "unique": "stable_document_line_unique",
                            "duplicate_proven": "repeated_stable_document_line_exact_match",
                            "conflict": "stable_document_line_conflicting_evidence",
                        }
                        status_value = source_facts.get("document_identity_status")
                        basis_value = source_facts.get("document_identity_basis")
                        key_value = source_facts.get("document_identity_key_sha256")
                        conflict_fields_value = source_facts.get("document_identity_conflict_fields")
                        related_rows_value = source_facts.get("document_identity_related_source_rows")
                        related_count_value = source_facts.get("document_identity_related_source_count")
                        conflict_fields_valid = (
                            isinstance(conflict_fields_value, list)
                            and all(isinstance(field, str) and field for field in conflict_fields_value)
                            and len(set(conflict_fields_value)) == len(conflict_fields_value)
                        )
                        related_rows_valid = (
                            isinstance(related_rows_value, list)
                            and len(related_rows_value) <= MAX_WARNING_EXAMPLES
                            and all(type(value) is int and value > 0 for value in related_rows_value)
                            and related_rows_value == sorted(set(related_rows_value))
                        )
                        document_identity_metadata_valid = bool(
                            source_facts_valid
                            and document_identity_metadata_valid
                            and status_value in allowed_document_identity
                            and basis_value == allowed_document_identity.get(status_value)
                            and (key_value is None or isinstance(key_value, str) and _SHA256_RE.fullmatch(key_value))
                            and type(related_count_value) is int and 0 <= related_count_value <= MAX_ROWS
                            and conflict_fields_valid and related_rows_valid
                        )
                        if document_identity_metadata_valid:
                            document_identity_status = status_value
                            document_identity_basis = basis_value
                            document_identity_key_sha256 = key_value or ""
                            document_identity_conflict_fields = tuple(conflict_fields_value)
                            document_identity_related_source_rows = tuple(related_rows_value)
                            document_identity_related_source_count = related_count_value
                            if document_identity_status == "unverified":
                                document_identity_metadata_valid = (
                                    not document_identity_key_sha256
                                    and not document_identity_conflict_fields
                                    and not document_identity_related_source_rows
                                    and document_identity_related_source_count == 0
                                )
                            else:
                                document_identity_metadata_valid = bool(
                                    document_identity_key_sha256
                                    and len(document_stable_reference.strip()) <= 512
                                    and re.fullmatch(r"[0-9]{1,12}", document_line_number.strip())
                                    and int(document_line_number.strip()) >= 1
                                    and document_stable_reference.strip()
                                    and document_identity_key_sha256 == hashlib.sha256(
                                        f"{document_stable_reference.strip()}\x1f{int(document_line_number.strip())}".encode("utf-8")
                                    ).hexdigest()
                                    and document_identity_related_source_count >= 1
                                    and len(document_identity_related_source_rows)
                                    == min(document_identity_related_source_count, MAX_WARNING_EXAMPLES)
                                    and (
                                        document_identity_related_source_count > MAX_WARNING_EXAMPLES
                                        or source_row in document_identity_related_source_rows
                                    )
                                )
                                if document_identity_status == "unique":
                                    document_identity_metadata_valid = (
                                        document_identity_metadata_valid
                                        and document_identity_related_source_count == 1
                                        and document_identity_related_source_rows == (source_row,)
                                        and not document_identity_conflict_fields
                                    )
                                elif document_identity_status == "duplicate_proven":
                                    document_identity_metadata_valid = (
                                        document_identity_metadata_valid
                                        and document_identity_related_source_count >= 2
                                        and not document_identity_conflict_fields
                                    )
                                else:
                                    document_identity_metadata_valid = (
                                        document_identity_metadata_valid
                                        and document_identity_related_source_count >= 2
                                        and bool(document_identity_conflict_fields)
                                    )
                        if not document_identity_metadata_valid:
                            document_identity_status = "conflict"
                            document_identity_basis = "malformed_document_identity_provenance"
                            document_identity_key_sha256 = ""
                            document_identity_conflict_fields = ("document_identity_metadata",)
                            document_identity_related_source_rows = ()
                            document_identity_related_source_count = 0
                    elif document_stable_reference.strip() or document_line_number.strip():
                        document_identity_status = "legacy_document_identity_unverified"
                        document_identity_basis = "legacy_document_identity_requires_reimport"
                    event_valid = (
                        item_valid and event_code_valid and event_name_valid and bool(event_name)
                        and code_consistent and source_row_valid and optional_valid and currency_valid
                        and event_facts_valid and operation_metadata_valid and document_identity_metadata_valid
                        and all(pair[1] for pair in text_pairs.values())
                    )
                    event_id = text_pairs["event_id"][0]
                    if not event_id:
                        event_valid = False
                    date_text = text_pairs["document_date"][0]
                    try:
                        if date_text:
                            datetime.fromisoformat(date_text)
                    except ValueError:
                        event_valid = False
                    numeric_values_valid = all(pair[1] for pair in numeric_pairs) and source_numeric_values_valid
                    price_usable = (
                        row["price_usable"] == 1 and numeric_values_valid
                        and document_identity_status not in {"conflict", "legacy_document_identity_unverified"}
                    )
                    if price_usable and numeric_pairs[2][0] is None:
                        price_usable = False
                    item_payload[item_id]["events"].append(OneCHistoryEvent(
                        event_id=event_id,
                        item_id=item_id,
                        document_date=date_text,
                        document_type=text_pairs["document_type"][0],
                        counterparty=text_pairs["counterparty"][0],
                        quantity=numeric_pairs[0][0],
                        reported_unit_price_gross=numeric_pairs[1][0],
                        effective_unit_price_gross=numeric_pairs[2][0],
                        amount_gross=numeric_pairs[3][0],
                        price_usable=price_usable,
                        price_basis=tax_classification["tax_basis"],
                        raw_unit=text_pairs["raw_unit"][0],
                        unit_family=text_pairs["unit_family"][0] or None,
                        currency=currency,
                        source_row=source_row,
                        provenance_valid=event_valid,
                        numeric_values_valid=numeric_values_valid,
                        warehouse=warehouse,
                        operation_kind=operation_kind,
                        operation_status=operation_status,
                        operation_basis=operation_basis,
                        document_reference=text_pairs["document_reference"][0],
                        currency_status=currency_classification["status"],
                        currency_code=currency,
                        currency_basis=currency_classification["basis"],
                        currency_default_applied=bool(currency_classification.get("default_applied")),
                        currency_source_value=currency_classification["source_value"],
                        group_currency_source_value=currency_classification["group_source_value"],
                        currency_evidence=tuple(currency_classification["evidence"]),
                        tax_basis_status=tax_classification["tax_basis_status"],
                        tax_basis=tax_classification["tax_basis"],
                        tax_basis_basis=tax_classification["tax_basis_basis"],
                        reported_unit_price_header=(
                            source_facts.get("reported_unit_price_header")
                            if isinstance(source_facts.get("reported_unit_price_header"), str) else None
                        ),
                        amount_header=(
                            source_facts.get("amount_header")
                            if isinstance(source_facts.get("amount_header"), str) else None
                        ),
                        vat_rate_source_value=(
                            source_facts.get("vat_rate_source_value")
                            if isinstance(source_facts.get("vat_rate_source_value"), str) else None
                        ),
                        vat_rate_header=(
                            source_facts.get("vat_rate_header")
                            if isinstance(source_facts.get("vat_rate_header"), str) else None
                        ),
                        tax_basis_evidence=tuple(
                            tuple(item) for item in tax_classification["tax_basis_evidence"]
                            if isinstance(item, list) and len(item) == 2
                        ),
                        document_stable_reference=document_stable_reference,
                        document_line_number=document_line_number,
                        document_identity_status=document_identity_status,
                        document_identity_basis=document_identity_basis,
                        document_identity_key_sha256=document_identity_key_sha256,
                        document_identity_conflict_fields=document_identity_conflict_fields,
                        document_identity_related_source_rows=document_identity_related_source_rows,
                        document_identity_related_source_count=document_identity_related_source_count,
                    ))

                expected_items = metadata.get("item_count")
                expected_events = metadata.get("event_count")
                if (isinstance(expected_items, int) and expected_items != len(item_payload)) or (
                    isinstance(expected_events, int) and expected_events != len(event_rows)
                ):
                    raise OneCHistoryReadError("История закупок недоступна")

                for payload in item_payload.values():
                    if len(payload["known_unit_families"]) > 1:
                        payload["integrity_conflicts"].add("unit_family_conflict")
                    conflict_codes = {
                        "article": "article_conflict",
                        "manufacturer": "manufacturer_conflict",
                        "characteristic": "characteristic_conflict",
                    }
                    for field, code in conflict_codes.items():
                        if len(payload["descriptive_values"][field]) > 1:
                            payload["integrity_conflicts"].add(code)

                items = tuple(
                    OneCHistoryItem(
                        item_id=payload["item_id"],
                        source_item_code=payload["source_item_code"],
                        display_name=payload["display_name"],
                        raw_unit=payload["raw_unit"],
                        unit_family=payload["unit_family"],
                        identity_quality=payload["identity_quality"],
                        group_number=payload["group_number"],
                        article=payload["facts"]["article"],
                        manufacturer=payload["facts"]["manufacturer"],
                        characteristic=payload["facts"]["characteristic"],
                        variants=tuple(payload["variants"]),
                        events=tuple(payload["events"]),
                        provenance_valid=payload["valid"],
                        integrity_conflicts=tuple(sorted(payload["integrity_conflicts"])),
                    )
                    for payload in item_payload.values()
                )
                return OneCHistoryCatalogSnapshot(version=version, items=items)
            except OneCHistoryReadError:
                raise
            except Exception as exc:
                raise OneCHistoryReadError("История закупок недоступна") from exc
            finally:
                if connection is not None:
                    connection.close()

    def public_status(self, *, include_audit: bool = True) -> dict:
        status = self._read_json(self.status_path, {})
        last_attempt = status.get("last_attempt") if isinstance(status, dict) else None
        if not include_audit and isinstance(last_attempt, dict):
            last_attempt = {key: last_attempt.get(key) for key in ("status", "attempted_at")}
        active = self.active_metadata()
        if not include_audit and isinstance(active, dict):
            safe_keys = {
                "imported_at", "period_start", "period_end", "item_count", "group_count",
                "physical_row_count", "event_count", "distinct_counterparty_count",
                "unit_vocabulary_count", "usable_price_event_count", "warning_count",
                "warnings", "mapping_profile_id",
            }
            active = {key: value for key, value in active.items() if key in safe_keys}
        result = {
            "active_import": active,
            "last_attempt": last_attempt,
            "profiles": [item.model_dump(mode="json") for item in self.profiles()],
        }
        if include_audit and isinstance(status, dict):
            audit = status.get("recent_audit")
            result["recent_audit"] = audit[-20:] if isinstance(audit, list) else []
        return result

    def build_staging_snapshot(
        self,
        parsed: ParsedWorkbook,
        *,
        profile_id: str | None,
        mapping_provenance: dict | None = None,
        semantic_import_fingerprint: str,
        original_source: dict[str, Any] | None = None,
    ) -> Path:
        if not self._parsed_row_ledger_is_valid(parsed):
            raise OneCImportError("Реестр строк XLSX неполон или не соответствует обработанным данным.")
        if original_source is not None and (
            original_source.get("sha256") != parsed.file_sha256
            or original_source.get("parser_version") != PARSER_VERSION
            or type(original_source.get("size_bytes")) is not int
            or original_source["size_bytes"] <= 0
        ):
            raise OneCImportError("Исходный XLSX не соответствует проверяемому snapshot.")
        staging = self.root / f".history-{parsed.file_sha256[:12]}-{os.getpid()}-{threading.get_ident()}.staging.sqlite3"
        staging.unlink(missing_ok=True)
        tax_bases = {
            event.source_facts.get("tax_basis")
            if event.source_facts.get("tax_basis_status") == "confirmed" else "unknown"
            for event in parsed.events
            if event.source_facts.get("reported_unit_price_gross") not in (None, "")
            or event.source_facts.get("amount_gross") not in (None, "")
        }
        snapshot_price_basis = (
            next(iter(tax_bases)) if len(tax_bases) == 1 else "mixed_or_unknown" if tax_bases else "unknown"
        )
        metadata = {
            "sha256": parsed.file_sha256,
            "original_filename": parsed.filename,
            "sheet_name": parsed.sheet_name,
            "period_start": parsed.period_start,
            "period_end": parsed.period_end,
            "imported_at": datetime.now(timezone.utc).isoformat(),
            "parser_version": PARSER_VERSION,
            "mapping_profile_id": profile_id,
            "semantic_import_fingerprint": semantic_import_fingerprint,
            "identity_quality": "stable_code_present" if parsed.missing_code_count == 0 else "degraded_missing_stable_code",
            "price_basis": snapshot_price_basis,
            "item_count": parsed.item_count,
            "group_count": parsed.group_count,
            "physical_row_count": parsed.physical_row_count,
            "distinct_counterparty_count": parsed.distinct_counterparty_count,
            "unit_vocabulary_count": parsed.unit_vocabulary_count,
            "event_count": len(parsed.events),
            "usable_price_event_count": sum(event.price_usable for event in parsed.events),
            "supplier_missing_count": parsed.supplier_missing_count,
            "unusable_price_count": parsed.unusable_price_count,
            "repeated_display_label_count": parsed.repeated_display_label_count,
            "normalized_display_collision_count": parsed.normalized_display_collision_count,
            "warning_count": len(parsed.warnings),
            "skipped_row_count": parsed.skipped_row_count,
            "warnings": parsed.warnings,
            "document_type_counts": parsed.document_type_counts,
            "document_type_other_event_count": parsed.document_type_other_event_count,
            "layout_type": parsed.layout_type,
            "header_signature": parsed.header_signature,
            "mapping_provenance": mapping_provenance or {},
            "row_ledger": {
                "version": ROW_LEDGER_VERSION,
                "evidence_format": ROW_EVIDENCE_FORMAT,
                "source_sha256": parsed.file_sha256,
                "sheet_name": parsed.sheet_name,
                "parser_version": PARSER_VERSION,
                "interpretation_sha256": parsed.row_ledger_interpretation_sha256,
                "row_ledger_sha256": parsed.row_ledger_sha256,
                "row_count": len(parsed.row_ledger),
                "group_count": parsed.group_count,
                "event_count": len(parsed.events),
                "event_header_row": parsed.event_header_row,
                "selected_header_rows": sorted({
                    row for row in (parsed.group_header_row, parsed.event_header_row)
                    if row is not None
                }),
            },
        }
        if original_source is not None:
            metadata["original_source"] = dict(original_source)
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(staging)
            with connection:
                connection.execute("PRAGMA journal_mode=DELETE")
                connection.execute("PRAGMA synchronous=FULL")
                connection.executescript(
                    """
                    CREATE TABLE import_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE nomenclature_items (
                        item_id TEXT PRIMARY KEY,
                        source_item_code TEXT,
                        display_name TEXT NOT NULL,
                        normalized_name TEXT NOT NULL,
                        raw_unit TEXT NOT NULL,
                        unit_family TEXT,
                        identity_quality TEXT NOT NULL,
                        group_number INTEGER,
                        descriptive_facts_json TEXT NOT NULL
                    );
                    CREATE INDEX idx_one_c_item_code ON nomenclature_items(source_item_code);
                    CREATE INDEX idx_one_c_item_name ON nomenclature_items(normalized_name);
                    CREATE TABLE nomenclature_descriptive_variants (
                        variant_id TEXT PRIMARY KEY,
                        item_id TEXT NOT NULL REFERENCES nomenclature_items(item_id),
                        item_name TEXT NOT NULL,
                        raw_unit TEXT NOT NULL,
                        unit_family TEXT,
                        article TEXT,
                        manufacturer TEXT,
                        characteristic TEXT,
                        first_source_row INTEGER NOT NULL
                    );
                    CREATE INDEX idx_one_c_variant_name ON nomenclature_descriptive_variants(item_name);
                    CREATE INDEX idx_one_c_variant_article ON nomenclature_descriptive_variants(article);
                    CREATE TABLE purchase_events (
                        event_id TEXT PRIMARY KEY,
                        item_id TEXT NOT NULL REFERENCES nomenclature_items(item_id),
                        item_code TEXT,
                        item_name TEXT NOT NULL,
                        raw_unit TEXT NOT NULL,
                        unit_family TEXT,
                        document_date TEXT,
                        document_type TEXT NOT NULL,
                        document_reference TEXT NOT NULL,
                        counterparty TEXT NOT NULL,
                        contract TEXT NOT NULL,
                        quantity_decimal TEXT,
                        reported_unit_price_gross_decimal TEXT,
                        effective_unit_price_gross_decimal TEXT,
                        amount_gross_decimal TEXT,
                        price_usable INTEGER NOT NULL CHECK(price_usable IN (0, 1)),
                        price_basis TEXT NOT NULL,
                        source_sheet TEXT NOT NULL,
                        source_row INTEGER NOT NULL,
                        parser_version INTEGER NOT NULL,
                        optional_facts_json TEXT NOT NULL,
                        source_facts_json TEXT NOT NULL
                    );
                    CREATE INDEX idx_one_c_event_item ON purchase_events(item_id);
                    CREATE INDEX idx_one_c_event_date ON purchase_events(document_date);
                    CREATE INDEX idx_one_c_event_type ON purchase_events(document_type);
                    CREATE TABLE source_groups (
                        group_id TEXT PRIMARY KEY,
                        group_number INTEGER NOT NULL UNIQUE CHECK(group_number > 0),
                        source_row INTEGER NOT NULL CHECK(source_row > 0),
                        source_role TEXT NOT NULL CHECK(source_role IN ('group','flat_event')),
                        item_id TEXT REFERENCES nomenclature_items(item_id),
                        evidence_sha256 TEXT NOT NULL CHECK(length(evidence_sha256) = 64)
                    );
                    CREATE TABLE source_row_ledger (
                        source_row INTEGER PRIMARY KEY CHECK(source_row > 0),
                        role TEXT NOT NULL CHECK(role IN ('header','preamble','group','event','total','skipped','uncertain')),
                        status TEXT NOT NULL CHECK(status IN ('interpreted','ignored','uncertain')),
                        classification_basis_json TEXT NOT NULL,
                        group_number INTEGER,
                        group_id TEXT REFERENCES source_groups(group_id),
                        event_id TEXT REFERENCES purchase_events(event_id),
                        evidence_sha256 TEXT NOT NULL CHECK(length(evidence_sha256) = 64),
                        evidence_cell_count INTEGER NOT NULL CHECK(evidence_cell_count > 0)
                    );
                    CREATE INDEX idx_one_c_row_ledger_role ON source_row_ledger(role);
                    """
                )
                with connection:
                    connection.executemany(
                        "INSERT INTO import_metadata(key,value) VALUES (?,?)",
                        [(key, json.dumps(value, ensure_ascii=False, separators=(",", ":"))) for key, value in metadata.items()],
                    )
                    items: dict[str, dict] = {}
                    for event in parsed.events:
                        item_facts = {
                            key: value for key, value in event.optional_facts.items()
                            if key != "warehouse"
                        }
                        items.setdefault(event.item_key, {
                            "item_id": event.item_key,
                            "source_item_code": event.item_code,
                            "display_name": event.item_name,
                            "normalized_name": " ".join(event.item_name.casefold().replace("ё", "е").split()),
                            "raw_unit": event.raw_unit,
                            "unit_family": event.unit_family,
                            "identity_quality": event.identity_quality,
                            "group_number": event.group_number,
                            "descriptive_facts_json": json.dumps(item_facts, ensure_ascii=False, separators=(",", ":")),
                        })
                    connection.executemany(
                        """INSERT INTO nomenclature_items(
                            item_id,source_item_code,display_name,normalized_name,raw_unit,unit_family,
                            identity_quality,group_number,descriptive_facts_json
                        ) VALUES (?,?,?,?,?,?,?,?,?)""",
                        [tuple(item[key] for key in (
                            "item_id", "source_item_code", "display_name", "normalized_name", "raw_unit",
                            "unit_family", "identity_quality", "group_number", "descriptive_facts_json",
                        )) for item in items.values()],
                    )
                    variants: dict[str, tuple] = {}
                    for event in parsed.events:
                        facts = (
                            event.item_key, event.item_name, event.raw_unit, event.unit_family,
                            event.optional_facts.get("article"), event.optional_facts.get("manufacturer"),
                            event.optional_facts.get("characteristic"),
                        )
                        variant_id = hashlib.sha256(
                            json.dumps(facts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                        ).hexdigest()
                        variants.setdefault(variant_id, (variant_id, *facts, event.source_row))
                    connection.executemany(
                        """INSERT INTO nomenclature_descriptive_variants(
                            variant_id,item_id,item_name,raw_unit,unit_family,article,manufacturer,characteristic,first_source_row
                        ) VALUES (?,?,?,?,?,?,?,?,?)""",
                        list(variants.values()),
                    )
                    connection.executemany(
                        """INSERT INTO purchase_events(
                            event_id,item_id,item_code,item_name,raw_unit,unit_family,document_date,document_type,
                            document_reference,counterparty,contract,quantity_decimal,
                            reported_unit_price_gross_decimal,effective_unit_price_gross_decimal,
                            amount_gross_decimal,price_usable,price_basis,source_sheet,source_row,
                            parser_version,optional_facts_json,source_facts_json
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        [(
                            f"{parsed.file_sha256}:{parsed.sheet_name}:{event.source_row}", event.item_key,
                            event.item_code, event.item_name, event.raw_unit, event.unit_family,
                            event.document_date, event.document_type, event.document_reference,
                            event.counterparty, event.contract, event.quantity,
                            event.reported_unit_price_gross, event.effective_unit_price_gross,
                            event.amount_gross, int(event.price_usable),
                            event.source_facts.get("tax_basis", "unknown"),
                            parsed.sheet_name, event.source_row, PARSER_VERSION,
                            json.dumps(event.optional_facts, ensure_ascii=False, separators=(",", ":")),
                            json.dumps({
                                **event.source_facts,
                                **({
                                    "operation_kind": event.operation_kind,
                                    "operation_status": event.operation_status,
                                    "operation_basis": event.operation_basis,
                                } if event.operation_kind or event.operation_status or event.operation_basis else {}),
                            }, ensure_ascii=False, separators=(",", ":")),
                        ) for event in parsed.events],
                    )
                    group_sources: dict[int, ParsedSourceRow] = {}
                    for row in parsed.row_ledger:
                        if row.role == "group":
                            group_sources[row.group_number] = row
                        elif parsed.layout_type == "flat" and row.role == "event":
                            group_sources.setdefault(row.group_number, row)
                    item_ids_by_group: dict[int, str] = {}
                    for event in parsed.events:
                        item_ids_by_group.setdefault(event.group_number, event.item_key)
                    if len(group_sources) != parsed.group_count:
                        raise sqlite3.IntegrityError("staging source group count mismatch")
                    connection.executemany(
                        """INSERT INTO source_groups(
                            group_id,group_number,source_row,source_role,item_id,evidence_sha256
                        ) VALUES (?,?,?,?,?,?)""",
                        [(
                            row.group_id, group_number, row.source_row,
                            "group" if row.role == "group" else "flat_event",
                            item_ids_by_group.get(group_number), row.evidence_sha256,
                        ) for group_number, row in sorted(group_sources.items())],
                    )
                    connection.executemany(
                        """INSERT INTO source_row_ledger(
                            source_row,role,status,classification_basis_json,group_number,group_id,event_id,
                            evidence_sha256,evidence_cell_count
                        ) VALUES (?,?,?,?,?,?,?,?,?)""",
                        [(
                            row.source_row, row.role, row.status,
                            json.dumps(row.classification_basis, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                            row.group_number, row.group_id, row.event_id,
                            row.evidence_sha256, row.evidence_cell_count,
                        ) for row in parsed.row_ledger],
                    )
                if connection.execute("PRAGMA foreign_key_check").fetchall():
                    raise sqlite3.IntegrityError("staging database has foreign-key violations")
                check = connection.execute("PRAGMA integrity_check").fetchone()[0]
                if check != "ok":
                    raise sqlite3.IntegrityError("staging database failed integrity check")
                if connection.execute("SELECT COUNT(*) FROM purchase_events").fetchone()[0] != len(parsed.events):
                    raise sqlite3.IntegrityError("staging event count mismatch")
                if connection.execute("SELECT COUNT(*) FROM source_row_ledger").fetchone()[0] != len(parsed.row_ledger):
                    raise sqlite3.IntegrityError("staging row ledger count mismatch")
                if connection.execute("SELECT COUNT(*) FROM source_groups").fetchone()[0] != parsed.group_count:
                    raise sqlite3.IntegrityError("staging source group count mismatch")
            connection.close()
            connection = None
            descriptor = os.open(staging, os.O_RDWR)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            return staging
        except Exception:
            if connection is not None:
                connection.close()
            staging.unlink(missing_ok=True)
            for sidecar in staging.parent.glob(staging.name + "-*"):
                sidecar.unlink(missing_ok=True)
            raise

    def activate(
        self,
        staging: Path,
        *,
        validate_snapshot: Callable[[OneCHistoryCatalogSnapshot], object] | None = None,
        require_original_source: bool = False,
        require_row_ledger: bool = True,
    ) -> list[str]:
        with self._lock:
            staged_metadata = None
            if require_original_source or require_row_ledger:
                staged_metadata = self._metadata_for_path(staging)
            if require_original_source:
                if not self.has_valid_original_source(staged_metadata):
                    raise OneCHistoryReadError("Исходный XLSX не подтверждён для активируемого snapshot.")
            if require_row_ledger:
                self._validate_row_ledger_snapshot(
                    staging, staged_metadata, verify_source=require_original_source,
                )
            snapshot = self._read_catalog_snapshot(staging)
            if snapshot is None:
                raise OneCHistoryReadError("Проверочный снимок истории не найден.")
            if validate_snapshot is not None:
                validate_snapshot(snapshot)
            os.replace(staging, self.database_path)
            warnings = []
            try:
                self._fsync_directory()
            except Exception:
                # os.replace is the commit point. A durability bookkeeping
                # failure after it must never be reported as if old data won.
                warnings.append("Не удалось подтвердить синхронизацию каталога после активации снимка.")
            return warnings

    def _fsync_directory(self) -> None:
        if os.name == "nt":
            return
        directory_fd = os.open(self.root, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    @staticmethod
    def _fsync_directory_path(path: Path) -> None:
        if os.name == "nt":
            return
        directory_fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


__all__ = ["OneCHistoryRepository"]
