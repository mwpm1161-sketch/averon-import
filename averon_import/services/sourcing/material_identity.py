"""Source-owned material identifiers shared by catalog retrieval and validation."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal

_CONCRETE = re.compile(r"\b(?:бетон(?:а|ы)?|бст|смесь бетонная|бетонная смесь)\b")
_GRADE = re.compile(r"(?<![\w.,])(?:[bв]\s*(\d{1,3}(?:[.,]\d+)?)|(\d{1,3}(?:[.,]\d+)?)\s*[bв])(?!\w|[.,]\d)")
_SPEC = re.compile(r"(?<!\w)(dn|ду|pn|ру|ip|sdr)\s*(\d+(?:[.,]\d+)?)(?!\w|[.,]\d)")
_DIMENSIONS = re.compile(r"(?<![\w.,])\d+(?:[.,]\d+)?(?:\s*[хx×]\s*\d+(?:[.,]\d+)?){1,3}(?!\d|[.,]\d)")
_QUALIFIER = re.compile(r"(?<!\w)(м|m|п|w|f)\s*(\d+)(?!\w)")
_CABLE = re.compile(
    r"(?<!\w)(?:а?ввг|пвс|кгнг|кввг)(?:нг)?(?:\s*\([а-яa-z]\))?"
    r"(?:\s*-\s*(?:frls|frhf|lsltx|ls|hf))?(?!\w)", re.IGNORECASE,
)
_VOLTAGE = re.compile(r"(?<![\w.,])(\d+(?:[.,]\d+)?)\s*(кв|kv|в|v)(?!\w)")
_PART_CODE = re.compile(r"(?<![\w/-])[a-zа-я]{2,15}[-‑‐]\d[\da-zа-я]*(?:[./‑‐-][a-zа-я\d]+)*(?![\w/-])")
_SEPARATORS = re.compile(r"[\s,();]+")
_PREFIXES = {"m": "м", "ду": "dn", "ру": "pn"}


def material_text(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold().replace("ё", "е")
    return " ".join(text.split())


def _grade(match: re.Match[str]) -> str:
    return "в" + (match[1] or match[2]).replace(",", ".")


def is_concrete(value: object) -> bool:
    return bool(_CONCRETE.match(material_text(value)))


def normalize_concrete(value: object) -> str:
    """Only interpret reversed class notation in a concrete product name."""
    text = material_text(value)
    return _GRADE.sub(_grade, text) if _CONCRETE.match(text) else text


def canonical_name(value: object) -> str:
    """Normalize only complete typed tokens. Preserve punctuation in part numbers."""
    text = normalize_concrete(value)
    text = _DIMENSIONS.sub(lambda m: re.sub(r"\s*[хx×]\s*", "x", m[0]).replace(",", "."), text)
    return _SPEC.sub(lambda m: _PREFIXES.get(m[1], m[1]) + m[2].replace(",", "."), text)


@dataclass(frozen=True)
class Concrete:
    grade: str
    qualifiers: frozenset[str]
    description: str

    def accepts(self, other: Concrete) -> bool:
        return bool(
            self.grade == other.grade
            and self.qualifiers <= other.qualifiers
            and self.description == other.description
        )


def concrete_identity(name: str, characteristic: str = "") -> Concrete | None:
    text = material_text(name)
    prefix = _CONCRETE.match(text)
    if not prefix:
        return None
    body = text[prefix.end():] + " " + material_text(characteristic)
    grades = {_grade(match) for match in _GRADE.finditer(body)}
    if len(grades) != 1:
        return None
    body = _GRADE.sub(" ", body)
    qualifiers: dict[str, str] = {}
    for match in _QUALIFIER.finditer(body):
        key = _PREFIXES.get(match[1], match[1])
        if qualifiers.setdefault(key, match[2]) != match[2]:
            return None
    description = _SEPARATORS.sub(" ", _QUALIFIER.sub(" ", body)).strip()
    description = re.sub(r"\b(?:класс|класса|товарный)\b", " ", description)
    description = " ".join(description.split())
    return Concrete(grades.pop(), frozenset(k + v for k, v in qualifiers.items()), description)


def technical_markers(text: str, *, search_result: bool = False) -> dict[str, set[str]]:
    """Extract whole designations. Absent markers are distinct from conflicts."""
    text = material_text(text)
    result: dict[str, set[str]] = {}
    for match in _SPEC.finditer(text):
        result.setdefault(_PREFIXES.get(match[1], match[1]), set()).add(match[2].replace(",", "."))
    # Search titles often place the city or a call to action before the product.
    if _CONCRETE.match(text) or (search_result and _CONCRETE.search(text)):
        for match in _GRADE.finditer(text):
            result.setdefault("concrete_grade", set()).add(_grade(match))
        for match in _QUALIFIER.finditer(text):
            key = _PREFIXES.get(match[1], match[1])
            result.setdefault("concrete_" + key, set()).add(match[2])
    else:
        for match in _VOLTAGE.finditer(text):
            number = match[1].replace(",", ".")
            if len(number) <= 20:
                volts = Decimal(number) * (1000 if len(match[2]) == 2 else 1)
                number = format(volts.normalize(), "f") + "v"
            else:
                number += match[2]
            result.setdefault("voltage_text", set()).add(number)
    for match in _CABLE.finditer(text):
        result.setdefault("cable_type", set()).add(match[0].replace(" ", "").replace("(a)", "(а)"))
    for match in _PART_CODE.finditer(text):
        result.setdefault("part_code", set()).add(match[0].replace("‑", "-").replace("‐", "-"))
    for match in _DIMENSIONS.finditer(text):
        token = re.sub(r"\s*[хx×]\s*", "x", match[0]).replace(",", ".")
        result.setdefault("dimensions_text", set()).add(token)
    return result
