"""Deterministic technical input for the web matcher."""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from averon_import.services.sourcing.models import ProductIntent
from averon_import.services.sourcing.product_understanding import (
    build_fallback_intent,
    extract_generic_attributes,
    normalize_attribute_key,
)
from averon_import.services.sourcing.validation import _same_value


def web_attribute_key(key: str) -> str:
    label = " ".join(key.casefold().split())
    if label in {"напряжение", "напряжение питания"}:
        return "voltage"
    return normalize_attribute_key(label) or label


def _collect(entries: Iterable[tuple[str, Any]]) -> tuple[dict[str, Any], set[str]]:
    values: dict[str, Any] = {}
    conflicts: set[str] = set()
    for name, value in entries:
        key = web_attribute_key(name)
        if isinstance(value, bool):
            value = str(value).lower()
        if not key or value is None or (
            isinstance(value, str) and value.strip().casefold() in {"", "-", "—", "не указано", "unknown"}
        ):
            continue
        if key in values and values[key] != value and not _same_value(values[key], value, key):
            conflicts.add(key)
        values.setdefault(key, value)
    return {key: value for key, value in values.items() if key not in conflicts}, conflicts


def web_offer_attributes(attributes: dict[str, str]) -> dict[str, Any]:
    values, _ = _collect(attributes.items())
    return values


def build_web_intent(row: dict[str, Any]) -> tuple[ProductIntent, tuple[str, ...]]:
    intent = build_fallback_intent(row)
    entries = []
    for field in ("name", "source_text", "note", "type_mark", "model"):
        text = row.get(field)
        if not isinstance(text, str):
            continue
        if field in {"source_text", "note"}:
            for clause in re.split(r"[\n;]", text):
                label, sep, value = clause.partition(":")
                if sep and re.fullmatch(r"[^\W\d_][\w /().-]{0,80}", label.strip()):
                    entries.append((label.strip(), value.strip()))
                entries.extend(extract_generic_attributes(clause).items())
        else:
            entries.extend(extract_generic_attributes(text).items())

    for field in ("attributes", "characteristics", "required_attributes"):
        mapping = row.get(field)
        if isinstance(mapping, dict):
            entries.extend(mapping.items())
    attributes, conflicts = _collect(entries)
    return intent.model_copy(update={
        "attributes": attributes,
        "required_attributes": attributes,
    }), tuple(sorted(conflicts))
