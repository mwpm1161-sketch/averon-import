"""Internet discovery through Yandex web search. Returned URLs are never fetched."""

from __future__ import annotations

import base64
from decimal import Decimal
import http.client
import json
import re
from urllib.parse import urlsplit, urlunsplit

from .material_identity import canonical_name, is_concrete, material_text, technical_markers
from averon_import.core.unit_normalization import normalize_unit_family

_HOST = "searchapi.api.cloud.yandex.net"
_LIMIT = 2 * 1024 * 1024
_PRICE = re.compile(
    r"(?<![\d.,])(\d{1,3}(?: \d{3})+|\d{1,9})(?:[.,](\d{1,2}))?\s*"
    r"(?:₽|руб(?:лей|ля|ль)?\.?|р\.)\s*(?:/|за\s+)\s*"
    r"(шт|штуку|кг|тонну|тонна|т|м[23]?|л)(?!\w)", re.I,
)
_UNSAFE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
_WORD = re.compile(r"[^\W_]+(?:[./-][^\W_]+)*")


class WebSearchError(Exception):
    """Only predefined codes may reach run history."""


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(_UNSAFE.sub(" ", value).split())[:limit]


def public_url(value: object) -> str:
    if not isinstance(value, str) or len(value.encode("utf-8", "replace")) > 900:
        return ""
    if _UNSAFE.search(value) or re.search(r'[\s\\<>"\x27]', value):
        return ""
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        if (parts.scheme not in {"https", "http"} or parts.username is not None
                or parts.port not in {None, 80, 443} or not re.fullmatch(r"[\w.-]+\.[^\W\d_]{2,}|[\w.-]+\.xn--[\w-]+", host)
                or host.endswith((".local", ".internal", ".localhost"))):
            return ""
    except ValueError:
        return ""
    return urlunsplit(parts._replace(fragment=""))


def _price_hint(text: str, unit: str) -> str:
    text = material_text(text)
    if re.search(r"\b(?:от|до|скидка|старая цена|доставка)\s*\d|\d\s*[-–—]\s*\d[\d .,]*\s*(?:₽|руб|р\.)", text):
        return ""
    values = set()
    for match in _PRICE.finditer(text):
        actual = {"тонну": "т", "штуку": "шт"}.get(match[3], match[3])
        value = Decimal(match[1].replace(" ", "") + "." + (match[2] or "0"))
        values.add((value, normalize_unit_family(actual)))
    if len(values) != 1:
        return ""
    price, family = values.pop()
    return str(price) if price > 0 and family and family == normalize_unit_family(unit) else ""


def search_query(row: dict, location: str) -> str:
    name = canonical_name(_text(row.get("name"), 20000))
    parts = [_text(row.get(key), 300) for key in ("article", "model", "manufacturer")]
    words = name.split()
    # Keep tail designations even when a long note precedes the specification.
    typed = [word for word in words if any(char.isdigit() for char in word)]
    priority = [*parts[:2], *words[:3], *typed[-6:], parts[2], *typed, *words]
    chosen = []
    length = 0
    for token in dict.fromkeys(filter(None, priority)):
        if length + len(token) <= 300 and len(chosen) < 24:
            chosen.append(token)
            length += len(token) + 1
    return " ".join(filter(None, [" ".join(chosen), "купить цена", _text(location, 80)]))


def _identifier_status(value: str, text: str) -> str:
    if re.search(r"(?<![\w./-])" + re.escape(value) + r"(?![\w/-]|\.\w)", text):
        return "present"
    prefix = re.match(r"^([a-zа-я]{2,}[-./]?)\d", value)
    if prefix and re.search(r"(?<!\w)" + re.escape(prefix[1]) + r"\d", text):
        return "conflict"
    return "missing"


def extract_cards(docs: list, row: dict) -> list[dict]:
    name = canonical_name(row.get("name"))
    requested = technical_markers(f"{name} {row.get('model') or ''}")
    keys = {key for key in _WORD.findall(name) if len(key) > 2}
    identifiers = [canonical_name(row.get(key)) for key in ("article", "model", "manufacturer") if row.get(key)]
    seen = set()
    ranked = []
    for doc in docs[:30]:
        if not isinstance(doc, dict):
            continue
        url = public_url(doc.get("FullUrl"))
        title = _text(doc.get("DocumentTitle"), 4000)
        passage = _text(doc.get("info_context"), 2400) or _text(doc.get("Description"), 1200)
        if not url or url in seen or not title:
            continue
        text = canonical_name(f"{title} {passage}")
        tokens = set(_WORD.findall(text))
        statuses = [_identifier_status(value, text) for value in identifiers]
        if "conflict" in statuses:
            continue
        ids = statuses.count("present")
        markers = technical_markers(title, search_result=True)
        evidence = technical_markers(text, search_result=True)
        if any(key in markers and not markers[key] & values for key, values in requested.items()):
            continue
        if "part_code" in requested and "part_code" in evidence and not requested["part_code"] & evidence["part_code"]:
            continue
        overlap = len(keys & tokens)
        if keys and not overlap and not ids:
            continue
        matched = sum(markers.get(key) == value and evidence.get(key) == value and len(value) == 1
                      for key, value in requested.items())
        checks = []
        if matched < len(requested):
            checks.append("марку и размеры")
        if ids < len(identifiers):
            checks.append("артикул, модель или производителя")
        # A generic hit on the brand or an accessory is insufficient price evidence.
        if re.search(r"\b(?:для|аналог|замена|ремонт|доставка)\b", material_text(title)) and name not in material_text(title):
            checks.append("совместимость")
        if (is_concrete(name) and not is_concrete(title)) or (keys and overlap < min(2, len(keys)) and not ids):
            checks.append("назначение товара")
        price = "" if checks else _price_hint(text, row.get("raw_unit") or "")
        seen.add(url)
        score = 10 * ids + 5 * matched + 2 * overlap + int(bool(price))
        ranked.append((score, {
            "url": url, "title": title if len(title) <= 220 else title[:130] + " … " + title[-86:],
            "excerpt": passage[:200], "price_hint": price, "check": ", ".join(checks),
        }))
    ranked.sort(key=lambda pair: -pair[0])
    return [card for _, card in ranked[:5]]


class YandexWebSearch:
    def __init__(self, folder: str, key: str):
        self._folder = folder
        self._key = key

    def search(self, query: str) -> list:
        body = json.dumps({
            "query": {"searchType": "SEARCH_TYPE_RU", "queryText": query, "fixTypoMode": "FIX_TYPO_MODE_OFF"},
            "folderId": self._folder, "metadata": {"fields": {"x-genesis-info-context": "on"}},
            "groupSpec": {"groupMode": "GROUP_MODE_DEEP", "groupsOnPage": "10", "docsInGroup": "1"},
        }).encode()
        connection = http.client.HTTPSConnection(_HOST, timeout=18)
        try:
            connection.request("POST", "/v2/web/search", body, {
                "Authorization": "Api-Key " + self._key, "Content-Type": "application/json",
            })
            response = connection.getresponse()
            if response.status in (401, 403):
                raise WebSearchError("access")
            if response.status == 429:
                raise WebSearchError("quota")
            if response.status != 200:
                raise WebSearchError("unavailable")
            data = response.read(_LIMIT + 1)
            if len(data) > _LIMIT:
                raise WebSearchError("invalid")
            payload = json.loads(base64.b64decode(json.loads(data)["rawData"], validate=True))
            docs = payload["docs"]
            if not isinstance(docs, list):
                raise WebSearchError("invalid")
            return [
                {"DocumentTitle": _text(doc.get("DocumentTitle"), 4000),
                 "FullUrl": public_url(doc.get("FullUrl")),
                 "info_context": _text(doc.get("info_context"), 2400) or _text(doc.get("Description"), 1200)}
                for doc in docs[:30] if isinstance(doc, dict)
            ]
        except (OSError, http.client.HTTPException):
            raise WebSearchError("unavailable") from None
        except (KeyError, ValueError, TypeError, RecursionError):
            raise WebSearchError("invalid") from None
        finally:
            connection.close()
