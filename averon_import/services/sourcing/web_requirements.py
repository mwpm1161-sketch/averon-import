"""Conservative technical proof for web observations and saved requirements."""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from decimal import Decimal, DecimalException
from typing import Any, Literal

from averon_import.services.sourcing.models import Offer, ProductIntent
from averon_import.services.sourcing.product_understanding import (
    build_fallback_intent,
    extract_generic_attributes,
    normalize_attribute_key,
)
from averon_import.services.sourcing.validation import (
    _UNIT_ALIASES, _dimensions, _quantity, DeterministicValidator, ValidationResult,
)


_NUMBER = r"[+-]?(?:\d+(?:[.,]\d+)?|[.,]\d+)(?:[eE][+-]?\d+)?"
_UNIT = r"(?:[^\W\d_]|[%°])[\w°%/.²³·]*"
_MEASURE = re.compile(
    rf"(?P<op><=|>=|[<>])?\s*(?P<first>{_NUMBER})"
    rf"(?:\s*(?P<join>±|…|–|-|\.\.)\s*(?P<second>{_NUMBER}))?"
    rf"\s*(?P<unit>{_UNIT})?\Z"
)
_UNSAFE_INFERENCE = re.compile(
    r"[<>≤≥±…∓]|(?<![\w])[+\-−]\s*\d|(?<![\w])\d+(?:[.,]\d+)?\s*(?:[-–—]|\.\.|/|\+/-)\s*\d|"
    r"\b(?:до|от|около|не менее|не более)\s+[+-]?\d", re.IGNORECASE,
)
_SIGN_NORMALIZATION = str.maketrans({"−": "-", "‐": "-", "‑": "-", "≤": "<=", "≥": ">="})
_IDENTIFIER_KEYS = frozenset({"@id", "article", "sku", "model", "mpn", "variant", "gtin", "name", "brand", "manufacturer"})
Comparison = Literal["match", "different", "ambiguous"]


def web_attribute_key(key: str) -> str:
    label = " ".join(key.casefold().split())
    if label in {"напряжение", "напряжение питания"}:
        return "voltage"
    return normalize_attribute_key(label) or label


def _power_alias_value(name: str, value: Any) -> tuple[Any, bool]:
    source = re.sub(r"[^a-z0-9_]+", "_", name.strip().casefold()).strip("_")
    expected = {"power_w": "W", "power_kw": "kW"}.get(source)
    if expected is None:
        return value, False

    explicit_unit = ""
    if isinstance(value, dict):
        if "value" not in value:
            return value, False
        explicit_unit = str(value.get("unit") or "").strip()
    elif isinstance(value, str):
        parsed = _MEASURE.fullmatch(_text(value))
        if parsed:
            explicit_unit = parsed.group("unit") or ""

    if explicit_unit:
        unit = re.sub(r"[\s.]", "", explicit_unit.casefold())
        if unit in {"w", "вт"}:
            actual = "W"
        elif unit in {"kw", "квт"}:
            actual = "kW"
        else:
            return value, False
        return value, actual != expected

    if isinstance(value, dict):
        return {**value, "unit": expected}, False
    if isinstance(value, (str, int, float, Decimal)) and not isinstance(value, bool):
        return f"{value} {expected}", False
    return value, False


def _text(value: object) -> str:
    return " ".join(unicodedata.normalize("NFC", str(value)).translate(_SIGN_NORMALIZATION).split())


def _measurement(value: object, key: str):
    if isinstance(value, dict):
        if "value" not in value or "unit" not in value:
            return None
        value = f"{value['value']} {value['unit']}"
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return None
    text = _text(value).replace("+/-", "±")
    parsed = _MEASURE.fullmatch(text)
    if not parsed:
        if key in {"diameter", "pressure"} and re.fullmatch(rf"(?:dn|ду|ø|⌀|pn|ру)\s*{_NUMBER}\s*(?:mm|мм)?", text, re.I):
            measured = _quantity(text, key)
            if measured is not None:
                return "", measured[0], (measured[1],)
        return None
    operator, first, join, second, unit = parsed.group("op", "first", "join", "second", "unit")
    if operator and join:
        return None
    parts = (first, second) if second is not None else (first,)
    if key in _UNIT_ALIASES:
        measured = [_quantity(f"{part} {unit or ''}".strip(), key) for part in parts]
        if any(item is None for item in measured):
            return None
        dimension = measured[0][0]
        numbers = tuple(item[1] for item in measured)
    else:
        dimension = unit or ""
        numbers = tuple(Decimal(part.replace(",", ".")) for part in parts)
    if join and join != "±" and numbers[0] > numbers[1]:
        return None
    return operator or ("±" if join == "±" else "range" if join else ""), dimension, numbers


def compare_web_values(left: object, right: object, key: str) -> Comparison:
    # Preserve case and punctuation in identifiers and arbitrary observations.
    if left == right or isinstance(left, str) and isinstance(right, str) and _text(left) == _text(right):
        return "match"
    if key in _IDENTIFIER_KEYS:
        return "different"
    if key == "dimensions":
        a, b = _dimensions(left), _dimensions(right)
        if a is None or b is None:
            return "ambiguous"
        return "match" if a == b else "different"
    try:
        a, b = _measurement(left, key), _measurement(right, key)
    except DecimalException:
        return "ambiguous"
    if a is not None and b is not None:
        if a == b:
            return "match"
        if a[1] != b[1] or a[0] != b[0]:
            return "ambiguous"
        if not a[0] or a[0] == "range" and (a[2][-1] < b[2][0] or b[2][-1] < a[2][0]):
            return "different"
        return "ambiguous"
    if a is not None or b is not None or key in _UNIT_ALIASES or isinstance(left, dict) or isinstance(right, dict):
        return "ambiguous"
    return "different"


def collect_web_attributes(
    entries: Iterable[tuple[str, Any]],
) -> tuple[dict[str, Any], set[str], set[str]]:
    values: dict[str, Any] = {}
    conflicts: set[str] = set()
    ambiguities: set[str] = set()
    for name, value in entries:
        key = web_attribute_key(name)
        value, unit_conflict = _power_alias_value(name, value)
        if unit_conflict:
            ambiguities.add(key)
            continue
        if isinstance(value, bool):
            value = str(value).lower()
        if not key or value is None or (
            isinstance(value, str) and value.strip().casefold() in {"", "-", "—", "не указано", "unknown"}
        ):
            continue
        if key in values:
            comparison = compare_web_values(values[key], value, key)
            if comparison == "different":
                conflicts.add(key)
            elif comparison == "ambiguous":
                ambiguities.add(key)
        values.setdefault(key, value)
    excluded = conflicts | ambiguities
    return {key: value for key, value in values.items() if key not in excluded}, conflicts, ambiguities - conflicts


def build_web_intent(row: dict[str, Any]) -> tuple[ProductIntent, tuple[str, ...]]:
    intent = build_fallback_intent(row)
    entries = []
    uncertain = set()
    for field in ("name", "source_text", "note", "type_mark", "model"):
        text = row.get(field)
        if not isinstance(text, str):
            continue
        for clause in re.split(r"[\n;]", text):
            label, sep, value = clause.partition(":")
            if field in {"source_text", "note"} and sep and re.fullmatch(r"[^\W\d_][\w /().-]{0,80}", label.strip()):
                key = label.strip()
                entries.append((key, value.strip()))
            else:
                key = ""
            inferred = extract_generic_attributes(clause)
            if _UNSAFE_INFERENCE.search(clause):
                # Full structured values take precedence. A heuristic scalar
                # must not silently replace a free-text range or inequality.
                uncertain.update(inferred.keys() - {key})
            else:
                entries.extend(inferred.items())

    for field in ("attributes", "characteristics", "required_attributes"):
        mapping = row.get(field)
        if isinstance(mapping, dict):
            entries.extend(mapping.items())
    entries.extend((key, row.get(field)) for key, field in (
        ("model", "type_mark"), ("model", "model"), ("article", "code"), ("article", "article"),
    ))
    attributes, conflicts, ambiguities = collect_web_attributes(entries)
    uncertain.update(ambiguities)
    return intent.model_copy(update={
        "attributes": attributes,
        "required_attributes": attributes,
        "model": "" if "model" in conflicts else intent.model,
        "article": "" if "article" in conflicts else intent.article,
        "evidence": {**intent.evidence, "ambiguous_web_requirements": sorted(uncertain)},
    }), tuple(sorted(conflicts))


class WebTechnicalValidator(DeterministicValidator):
    def __init__(self, conflicting=(), ambiguous=()):
        self.conflicting = set(conflicting)
        self.ambiguous = tuple(ambiguous)

    def validate(self, intent: ProductIntent, offer: Offer) -> ValidationResult:
        matched, conflicts, missing = [], [], []
        ambiguous = list(self.ambiguous) + list(intent.evidence.get("ambiguous_web_requirements", ()))
        required = {**intent.required_attributes}
        if intent.article:
            required["article"] = intent.article
        if intent.model:
            required["model"] = intent.model
        facts = offer.attributes
        for key, expected in required.items():
            if key in self.conflicting or key in ambiguous:
                continue
            actual = facts.get(key)
            if actual is None:
                missing.append(key)
                continue
            comparison = compare_web_values(expected, actual, key)
            {"match": matched, "different": conflicts, "ambiguous": ambiguous}[comparison].append(key)

        preferred = []
        if intent.manufacturer:
            if not offer.manufacturer:
                missing.append("manufacturer")
            elif compare_web_values(intent.manufacturer, offer.manufacturer, "manufacturer") == "match":
                matched.append("manufacturer")
            else:
                preferred.append("manufacturer")
        supporting = ()
        if not required and intent.normalized_name and _text(intent.normalized_name) == _text(offer.title):
            supporting = ("normalized_name",)
        return ValidationResult(
            matched=tuple(matched), conflicts=tuple(conflicts), missing=tuple(missing),
            supporting_matches=supporting, preferred_differences=tuple(preferred),
            ambiguous=tuple(dict.fromkeys(ambiguous)),
            model_evidence_source="explicit_model" if facts.get("model") else "",
        )
