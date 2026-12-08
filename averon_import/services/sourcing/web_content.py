"""Bounded decoding and product evidence for the offline web sourcing slice."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

from lxml.etree import ParserError
from lxml.html import HTMLParser, document_fromstring
from pydantic import BaseModel, ConfigDict

from averon_import.core.unit_normalization import normalize_unit_family
from averon_import.services.jobs import stable_fingerprint
from averon_import.services.sourcing.models import MatchDecision, MatchResult, Offer
from averon_import.services.sourcing.web_requirements import collect_web_attributes, compare_web_values


WEB_PROVIDER = "internet"
MAX_PAGES = 20
MAX_BODY = 512 * 1024


class InvalidWebContent(ValueError):
    pass


def source_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 2048 or any(
        char.isspace() or ord(char) < 32 or char == "\\" for char in value
    ):
        return ""
    try:
        parts = urlsplit(value)
        if parts.scheme in {"http", "https"} and parts.hostname and not (
            parts.username is not None or parts.password is not None
        ):
            return value
    except ValueError:
        pass
    return ""


def search_urls(payload: bytes) -> list[str]:
    """Decode the XML inside a Search API response, in provider order."""
    try:
        if len(payload) > MAX_BODY:
            raise InvalidWebContent("XML is too large")
        text = payload.decode("utf-8-sig")
        if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
            raise InvalidWebContent("XML declarations are unsupported")
        root = ElementTree.fromstring(text)
    except (UnicodeError, ElementTree.ParseError) as exc:
        raise InvalidWebContent("Malformed search response") from exc
    response = root.find("response")
    if root.tag != "yandexsearch" or response is None or response.find("error") is not None:
        raise InvalidWebContent("Unexpected search response")
    grouping = response.find("results/grouping")
    if grouping is None:
        raise InvalidWebContent("Search results are missing")
    docs = grouping.findall("group/doc")
    urls = [source_url(doc.findtext("url")) for doc in docs]
    if (len(grouping) and not docs) or not all(urls):
        raise InvalidWebContent("Search results contain no usable URLs")
    return list(dict.fromkeys(url for url in urls if url))[:MAX_PAGES]


class WebEvidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    locator: str
    value: str


class WebPrice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    amount: Decimal
    currency: str
    unit: str


class WebMatchDetails(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    matched_attributes: tuple[str, ...] = ()
    supporting_attributes: tuple[str, ...] = ()
    conflicting_attributes: tuple[str, ...] = ()
    missing_attributes: tuple[str, ...] = ()
    source_conflicts: tuple[str, ...] = ()
    observation_conflicts: tuple[str, ...] = ()
    ambiguous_attributes: tuple[str, ...] = ()
    explanation: str = ""

    @classmethod
    def from_match(
        cls, match: MatchResult, source_conflicts: tuple[str, ...], observation_conflicts: tuple[str, ...],
    ) -> WebMatchDetails:
        return cls(
            matched_attributes=tuple(match.matched_attributes),
            supporting_attributes=tuple(match.supporting_attributes),
            conflicting_attributes=tuple(match.conflicting_attributes),
            missing_attributes=tuple(match.missing_attributes),
            source_conflicts=source_conflicts,
            observation_conflicts=observation_conflicts,
            ambiguous_attributes=tuple(match.deterministic_evidence.get("ambiguous_attributes", ())),
            explanation=match.explanation,
        )


class WebTerms(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["exact", "minimum", "conditional", "unconfirmed"] = "unconfirmed"
    amount: Decimal | None = None
    currency: str | None = None
    currency_verified: bool = False
    unit: str | None = None
    unit_verified: bool = False
    vat: Literal["unknown", "included", "excluded", "conflict"] = "unknown"


class WebCard(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    card_id: str
    card_version: str | None = None
    variant_id: str
    title: str
    seller: str
    article: str
    model: str = ""
    manufacturer: str = ""
    url: str
    retrieved_at: datetime
    price: WebPrice | None
    terms: WebTerms = WebTerms()
    attributes: dict[str, str]
    evidence: dict[str, WebEvidence]
    observation_conflicts: tuple[str, ...] = ()
    ambiguous_attributes: tuple[str, ...] = ()
    match: MatchDecision = MatchDecision.REVIEW
    match_details: WebMatchDetails | None = None

    def offer(self) -> Offer:
        """Identity projection only. Commercial selection must never use it."""
        facts = list(self.attributes.items())
        if self.model:
            facts.append(("model", self.model))
        if self.article:
            facts.append(("article", self.article))
        attributes, _, _ = collect_web_attributes(facts)
        for key in (*self.observation_conflicts, *self.ambiguous_attributes):
            attributes.pop(key, None)
        return Offer(
            offer_id=self.card_id,
            provider=WEB_PROVIDER,
            source_item_id=self.variant_id,
            title=self.title,
            article=self.article,
            manufacturer=self.manufacturer,
            price=None,
            price_unit="",
            url=self.url,
            attributes=attributes,
            retrieved_at=self.retrieved_at,
        )


_HIDDEN_HTML = {"script", "style", "template"}


def _excluded_html(node) -> bool:
    return not isinstance(node.tag, str) or node.tag in _HIDDEN_HTML or "hidden" in node.attrib


def _item_type(node) -> str:
    return node.get("itemtype", "").split("/")[-1]


_PRICE_MINIMUM_PREFIX = re.compile(
    r"(?:^|[\s:])(?P<label>от|from|starting\s+at|не\s+менее|≥|>=)\s*$",
    re.IGNORECASE,
)
_INLINE_PRICE_PREFIX_TAGS = {"b", "em", "i", "label", "small", "span", "strong"}


def _price_prefix_before(node, scope) -> str:
    current = node
    while current is not scope:
        parent = current.getparent()
        if parent is None or parent.tag in {"table", "thead", "tbody", "tfoot", "tr"}:
            return ""
        if parent is not scope and "itemscope" in parent.attrib:
            return ""

        previous = current.getprevious()
        if previous is None:
            text = parent.text or ""
        else:
            if previous.tag in {"table", "thead", "tbody", "tfoot", "tr", "td", "th"}:
                return ""
            if "itemscope" in previous.attrib and _item_type(previous) in {
                "Product", "ProductGroup", "Offer", "AggregateOffer",
            }:
                return ""
            if "price" in previous.get("itemprop", "").split() or any(
                "price" in descendant.get("itemprop", "").split()
                for descendant in previous.iterdescendants()
            ):
                return ""
            text = previous.tail or ""
            if (previous.tag in _INLINE_PRICE_PREFIX_TAGS
                    and "itemscope" not in previous.attrib and not _excluded_html(previous)):
                text = f"{previous.text_content()} {text}"
            elif (not _excluded_html(previous) and "itemscope" not in previous.attrib
                  and previous.text_content().strip() in {"от", "from", "starting at", "не менее", "≥", ">="}):
                text = f"{previous.text_content()} {text}"

        match = _PRICE_MINIMUM_PREFIX.search(text)
        if match:
            return match.group("label")
        if text.strip() or parent is scope or parent.tag in {"td", "th"}:
            return ""
        if parent.tag not in _INLINE_PRICE_PREFIX_TAGS:
            return ""
        current = parent
    return ""


def _microdata(node) -> dict:
    item: dict = {"@type": _item_type(node)}
    if node.get("itemid"):
        item["@id"] = node.get("itemid")
    if node.get("itemref"):
        item["_unresolved"] = True

    def add(name: str, value: object) -> None:
        item.setdefault(name, []).append(value)

    def collect(parent) -> None:
        for child in parent:
            names = child.get("itemprop", "").split()
            # Even a recovered or nested table row is a separate record.
            if _excluded_html(child) or child.tag == "tr":
                if "itemOffered" in names or item["@type"] in ("Offer", "AggregateOffer") and any(
                    "itemOffered" in descendant.get("itemprop", "").split()
                    for descendant in child.iterdescendants()
                ):
                    add("itemOffered", None)
                continue
            if "itemscope" in child.attrib:
                for name in names:
                    if name == "itemOffered" or _item_type(child) not in {"Product", "ProductGroup"}:
                        add(name, _microdata(child))
                continue
            if not names:
                collect(child)
                continue

            content = child.get("content") or child.get("value")
            scoped = not any(
                _excluded_html(descendant) or "itemscope" in descendant.attrib or descendant.tag == "tr"
                for descendant in child.iterdescendants()
            )
            visible = child.text_content().strip() if scoped else ""
            for name in names:
                if name == "itemOffered":
                    reference = child.get("href") or child.get("src") or content
                    add(name, {"@id": reference} if reference else None)
                else:
                    add(name, content or visible)
                    if name == "price":
                        prefix = _price_prefix_before(child, node)
                        if prefix:
                            add("_visible_price", f"{prefix} {visible or content}".strip())
                        elif not scoped or visible and visible != content and content:
                            add("_visible_price", visible if scoped else None)
            collect(child)

    collect(node)
    return {
        key: value[0] if isinstance(value, list) and len(value) == 1 else value
        for key, value in item.items()
    }


def _objects(value: object) -> list[dict]:
    values = value if isinstance(value, list) else [value]
    return [item for item in values if isinstance(item, dict)]


def _scalar(value: object, limit: int = 300) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return ""
    value = str(value).strip()
    return value if len(value) <= limit else ""


# Currencies recognized in this slice. Other labels remain visible as observations.
_CURRENCIES = frozenset("AED AMD AUD AZN BYN CAD CHF CNY EUR GBP GEL HKD INR JPY KRW KGS KZT RUB TRY UAH USD UZS".split())
_IDENTITY_KEYS = ("sku", "@id", "model", "mpn", "variant", "gtin", "brand", "manufacturer")
_CONDITIONAL_PRICE_FIELDS = (
    "maxPrice", "eligibleQuantity", "eligibleTransactionVolume",
    "validForMemberTier", "priceType", "validFrom", "validThrough",
)
_MINIMUM = re.compile(r"^(?:от|from|starting at|не менее|≥|>=)\s*(\d+(?:[.,]\d+)?)(?![\d.,])(?:\s.*)?$", re.I)
_PRICE_NUMBER = r"\d{1,12}(?:[.,]\d{1,4})?"
_PRICE_LABEL = re.compile(
    rf"(?:цена\s*:\s*|price\s*:\s*)?({_PRICE_NUMBER})\s*(₽|руб\.?|[A-Z]{{3}})?\Z",
    re.IGNORECASE,
)
_CONDITION_TEXT = re.compile(
    rf"({_PRICE_NUMBER})\s*(?:₽|руб\.?|[A-Z]{{3}})?\s+(?:при\b|только\b|for\b|when\b).+",
    re.IGNORECASE,
)
_VAT_VALUES = {"true": "included", "1": "included", "false": "excluded", "0": "excluded"}


def _amount(raw: str) -> Decimal | None:
    if re.fullmatch(r"[0-9]{1,12}(?:[.,][0-9]{1,4})?", raw):
        amount = Decimal(raw.replace(",", "."))
        if amount > 0:
            return amount
    return None


def _commercial(offer: dict, base: str) -> tuple[WebTerms, WebPrice | None, dict[str, WebEvidence]]:
    specs = _objects(offer.get("priceSpecification"))
    sources = [(base, offer), *((f"{base}.priceSpecification[{i}]", spec) for i, spec in enumerate(specs))]
    evidence: dict[str, WebEvidence] = {}

    def observations(field: str) -> list[str]:
        values = []
        for index, (locator, item) in enumerate(sources):
            if field not in item:
                continue
            raw = item[field]
            observations_at_source = raw if isinstance(raw, list) else [raw]
            for position, observation in enumerate(observations_at_source):
                value = str(observation).lower() if isinstance(observation, bool) else _scalar(observation)
                values.append(value)
                if value:
                    key = field if field not in evidence else f"{field} [{index}.{position}]"
                    suffix = f"[{position}]" if isinstance(raw, list) else ""
                    label = "visibleText" if field == "_visible_price" else field
                    evidence[key] = WebEvidence(locator=f"{locator}.{label}{suffix}", value=value)
        return values

    numeric = observations("price") + observations("_visible_price")
    floors = observations("minPrice") + observations("lowPrice")
    amounts = {_amount(value) for value in floors}
    visible_currencies = []
    minimum = bool(floors or offer.get("@type") == "AggregateOffer")
    conditional_text = False
    for value in numeric:
        lower = _MINIMUM.fullmatch(value)
        restricted = _CONDITION_TEXT.fullmatch(value)
        label = _PRICE_LABEL.fullmatch(value)
        parsed = lower or restricted or label
        amounts.add(_amount(parsed.group(1) if parsed else value))
        minimum = minimum or lower is not None
        conditional_text = conditional_text or restricted is not None
        if label and label.group(2):
            symbol = label.group(2)
            visible_currencies.append("RUB" if symbol.casefold() in {"₽", "руб", "руб."} else symbol.upper())

    for field in _CONDITIONAL_PRICE_FIELDS:
        observations(field)
    conditional = conditional_text or any(
        any(field in item for field in _CONDITIONAL_PRICE_FIELDS) or item.get("_unresolved")
        for _, item in sources
    )
    currencies = observations("priceCurrency")
    units = observations("unitText")
    vats = {_VAT_VALUES[value.casefold()] for value in observations("valueAddedTaxIncluded")
            if value.casefold() in _VAT_VALUES}

    currency_codes = {value.upper() for value in currencies + visible_currencies}
    unit_families = {normalize_unit_family(value) for value in units}
    currency = currencies[0] if currencies and len(currency_codes) == 1 else None
    unit = units[0] if units and (len(set(units)) == 1 or len(unit_families) == 1 and None not in unit_families) else None
    terms = WebTerms(
        kind="conditional" if conditional else "minimum" if minimum else "unconfirmed",
        amount=next(iter(amounts)) if len(amounts) == 1 else None,
        currency=currency,
        currency_verified=bool(currency and currency.upper() in _CURRENCIES),
        unit=unit,
        unit_verified=bool(unit and normalize_unit_family(unit)),
        vat="conflict" if len(vats) > 1 else next(iter(vats), "unknown"),
    )
    price = None
    if (terms.amount is not None and terms.currency_verified and terms.unit_verified
            and terms.vat != "conflict" and not conditional and not minimum and len(specs) <= 1):
        assert currency and unit
        price = WebPrice(amount=terms.amount, currency=currency.upper(), unit=unit)
        terms = terms.model_copy(update={"kind": "exact"})
    return terms, price, evidence


def _reference_id(url: str, value: str) -> str:
    if not value:
        return ""
    try:
        return urljoin(url, value)
    except ValueError:
        return ""


def _identity_claims(item: dict):
    for key in _IDENTITY_KEYS:
        raw = item.get(key)
        for index, value in enumerate(raw if isinstance(raw, list) else [raw]):
            if isinstance(value, dict):
                value = value.get("@id") or value.get("name")
            text = _scalar(value, 2048)
            if text:
                yield key, f"[{index}]" if isinstance(raw, list) else "", text


def _identity(item: dict) -> dict[str, str]:
    values, _, _ = collect_web_attributes((key, value) for key, _, value in _identity_claims(item))
    return values


def _property_claims(item: dict):
    for index, attribute in enumerate(_objects(item.get("additionalProperty"))[:60]):
        name = _scalar(attribute.get("name"))
        raw_value = attribute.get("value")
        value = str(raw_value).lower() if isinstance(raw_value, bool) else _scalar(raw_value)
        if name and value:
            yield index, name, value


def _bound_offer(
    offer: dict, identity: dict[str, str], title: str, attributes: dict[str, str], url: str,
) -> bool:
    if offer.get("@type") not in ("Offer", "AggregateOffer") or offer.get("_unresolved"):
        return False

    def matches(markers: dict[str, str]) -> bool:
        for key, value in markers.items():
            present = identity.get(key)
            if present is None:
                return False
            if key == "@id":
                reference = _reference_id(url, value)
                if not reference or _reference_id(url, present) != reference:
                    return False
            elif compare_web_values(present, value, key) != "match":
                return False
        return True

    markers = {key: value for key, value in _identity(offer).items() if key != "@id"}
    if any(key in offer and key not in markers for key in _IDENTITY_KEYS if key != "@id"):
        return False
    if "itemOffered" in offer:
        item = offer["itemOffered"]
        if isinstance(item, str):
            item = {"@id": item}
        if not isinstance(item, dict) or item.get("_unresolved") or item.get("@type") not in (None, "", "Product"):
            return False
        reference = _identity(item)
        if not reference or any(key in item and key not in reference for key in _IDENTITY_KEYS):
            return False
        if not matches(reference):
            return False
        ref_title = _scalar(item.get("name"))
        if "name" in item and (not ref_title or compare_web_values(ref_title, title, "name") != "match"):
            return False
        present, _, _ = collect_web_attributes(attributes.items())
        for _, name, value in _property_claims(item):
            ref, _, _ = collect_web_attributes([(name, value)])
            if any(key not in present or compare_web_values(present[key], wanted, key) != "match"
                   for key, wanted in ref.items()):
                return False
    return matches(markers)


def _product_cards(
    product: dict, locator: str, url: str, observed: datetime,
    known_offers: dict[str, tuple[dict, str]],
) -> list[WebCard]:
    if product.get("@type") != "Product" or product.get("hasVariant"):
        return []
    title = _scalar(product.get("name"))
    if not title:
        return []
    observations = list(_identity_claims(product))
    identity, _, _ = collect_web_attributes((key, value) for key, _, value in observations)
    evidence = {"name": WebEvidence(locator=f"{locator}.name", value=title)}
    for key, position, value in observations:
        label = f"{key} {position}" if key in evidence else key
        evidence[label] = WebEvidence(locator=f"{locator}.{key}{position}", value=value)
    property_values: dict[str, set[str]] = {}
    for index, name, value in _property_claims(product):
        values = property_values.setdefault(name, set())
        if value in values:
            continue
        values.add(value)
        label = f"attribute:{name}" if len(values) == 1 else f"attribute:{name} [{index}]"
        evidence[label] = WebEvidence(locator=f"{locator}.additionalProperty[{index}]", value=value)
    attributes = {key: next(iter(values)) for key, values in property_values.items() if len(values) == 1}
    facts = [(name, value) for name, values in property_values.items() for value in sorted(values)]
    facts.extend((key, value) for key, _, value in observations)
    facts.extend(("article", value) for key, _, value in observations if key == "sku")
    article = identity.get("sku", "")
    _, observation_conflicts, ambiguities = collect_web_attributes(facts)
    product_key = {**identity}
    if "@id" in product_key:
        reference = _reference_id(url, product_key.pop("@id"))
        if reference:
            product_key["@id"] = reference
    established = "@id" in product_key or "gtin" in product_key or {"sku", "model"} <= product_key.keys()
    variant = stable_fingerprint([
        product_key, title,
        {} if established else {key: sorted(values) for key, values in property_values.items()},
    ])

    result = []
    offers = []
    for index, entry in enumerate(_objects(product.get("offers"))[:MAX_PAGES]):
        offer, base = entry, f"{locator}.offers[{index}]"
        if set(offer) == {"@id"} and isinstance(offer["@id"], str):
            offer, base = known_offers.get(_reference_id(url, offer["@id"]), (offer, base))
        if _bound_offer(offer, identity, title, attributes, url):
            offers.append((offer, base))
        else:
            field = "itemOffered" if "itemOffered" in offer else "@id" if set(entry) == {"@id"} else "@type"
            evidence[f"offer_binding [{index}]"] = WebEvidence(
                locator=f"{base}.{field}", value="Связь предложения с изделием не подтверждена",
            )
    for offer, base in offers or [({}, locator)]:
        raw_seller = offer.get("seller")
        seller = _scalar(raw_seller.get("name")) if isinstance(raw_seller, dict) else ""
        seller_id = _scalar(raw_seller.get("@id"), 2048) if isinstance(raw_seller, dict) else ""
        item_evidence = dict(evidence)
        terms, price, numeric_evidence = _commercial(offer, base)
        item_evidence.update(numeric_evidence)
        if seller:
            item_evidence["seller"] = WebEvidence(locator=f"{base}.seller.name", value=seller)
        if seller_id:
            item_evidence["seller_id"] = WebEvidence(locator=f"{base}.seller.@id", value=seller_id)
        item_offered = offer.get("itemOffered")
        item_reference = (
            {"@id": item_offered} if isinstance(item_offered, str)
            else _identity(item_offered) if isinstance(item_offered, dict) else {}
        )
        if item_reference:
            item_evidence["offer_item_reference"] = WebEvidence(
                locator=f"{base}.itemOffered",
                value=json.dumps(item_reference, ensure_ascii=False, sort_keys=True),
            )
        if isinstance(item_offered, dict):
            markers = _identity(item_offered)
            if "sku" in markers and not {"@id", "gtin", "model"}.intersection(markers):
                item_evidence["offer_item_sku"] = WebEvidence(
                    locator=f"{base}.itemOffered.sku", value=markers["sku"],
                )
        offer_id = _scalar(offer.get("@id"), 2048)
        offer_url = _scalar(offer.get("url"), 2048)
        if offer_id:
            item_evidence["offer_id"] = WebEvidence(locator=f"{base}.@id", value=offer_id)
        if (not seller or not product_key or product.get("_unresolved") or observation_conflicts
                or ambiguities or "@id" in offer and not _reference_id(url, offer_id)):
            if terms.kind == "exact":
                terms = terms.model_copy(update={"kind": "unconfirmed"})
            price = None
        result.append(WebCard(
            card_id=stable_fingerprint([
                url, variant, _reference_id(url, seller_id), seller,
                _reference_id(url, offer_id), _reference_id(url, offer_url),
            ]),
            variant_id=variant,
            title=title,
            seller=seller,
            article=article,
            model=identity.get("model", ""),
            manufacturer=identity.get("manufacturer", ""),
            url=url,
            retrieved_at=observed,
            attributes=attributes,
            evidence=item_evidence,
            terms=terms,
            price=price,
            observation_conflicts=tuple(sorted(observation_conflicts)),
            ambiguous_attributes=tuple(sorted(ambiguities)),
        ))
    return result


def _reconcile(first: WebCard, second: WebCard) -> WebCard:
    left, right = first.terms, second.terms
    evidence = dict(first.evidence)
    for key, proof in second.evidence.items():
        old = evidence.get(key)
        if old is None:
            evidence[key] = proof
        elif old.value != proof.value:
            evidence[f"{key} ({proof.locator})"] = proof
    attributes = {**second.attributes, **first.attributes}
    update = {"attributes": attributes, "evidence": evidence}
    if left == right:
        return first.model_copy(update=update)
    vats = {left.vat, right.vat} - {"unknown"}
    vat = "conflict" if len(vats) > 1 else next(iter(vats), "unknown")
    terms = WebTerms(
        kind=left.kind if left.kind == right.kind and left.kind in {"minimum", "conditional"} else "unconfirmed",
        amount=left.amount if left.amount == right.amount else None,
        currency=left.currency if left.currency == right.currency else None,
        currency_verified=left.currency == right.currency and left.currency_verified and right.currency_verified,
        unit=left.unit if left.unit == right.unit else None,
        unit_verified=left.unit == right.unit and left.unit_verified and right.unit_verified,
        vat=vat,
    )
    return first.model_copy(update={**update, "price": None, "terms": terms})


def _merge_group(group: list[WebCard]) -> list[WebCard]:
    if len(group) == 1:
        return group
    known: dict[str, object] = {}
    compatible = True
    for card in group:
        facts = card.offer().attributes
        if card.observation_conflicts or card.ambiguous_attributes or any(
            key in known and compare_web_values(known[key], value, key) != "match"
            for key, value in facts.items()
        ):
            compatible = False
            break
        known.update(facts)

    variants: dict[str, WebCard] = {}
    for card in group:
        if not compatible:
            # There is no unique compatible variant for enrichment in this
            # group. Keep each distinct set of observations with its own offer.
            observations = sorted({
                (name.split(" [", 1)[0], item.value)
                for name, item in card.evidence.items()
                if name.startswith("attribute:") or name.split(" [", 1)[0] in _IDENTITY_KEYS
            })
            card = card.model_copy(update={
                "variant_id": stable_fingerprint([card.variant_id, observations]),
                "card_id": stable_fingerprint([card.card_id, observations]),
            })
        prior = variants.get(card.card_id)
        variants[card.card_id] = card if prior is None else _reconcile(prior, card)
    return list(variants.values())


def _json_claims(pairs: list[tuple[str, object]]) -> dict[str, object]:
    record: dict[str, object] = {}
    for key, value in pairs:
        if key in record:
            prior = record[key]
            left = prior if isinstance(prior, list) else [prior]
            right = value if isinstance(value, list) else [value]
            record[key] = [*left, *right]
        else:
            record[key] = value
    return record


def _json_items(payload: object, locator: str, depth: int = 0):
    if depth >= 32:
        return
    if isinstance(payload, list):
        for index, item in enumerate(payload):
            yield from _json_items(item, f"{locator}[{index}]", depth + 1)
    elif isinstance(payload, dict):
        if "@graph" in payload:
            yield from _json_items(payload["@graph"], f"{locator}.@graph", depth + 1)
        else:
            yield payload, locator


def _item_reference_matches_card(markers: dict[str, str], card: WebCard, url: str) -> bool:
    for key, wanted in markers.items():
        proofs = [
            proof.value for label, proof in card.evidence.items()
            if label == key or label.startswith(f"{key} [")
        ]
        if not proofs:
            return False
        if key == "@id":
            expected = _reference_id(url, wanted)
            if not expected or not any(_reference_id(url, value) == expected for value in proofs):
                return False
        elif not any(compare_web_values(value, wanted, key) == "match" for value in proofs):
            return False
    return True


def page_cards(payload: bytes, url: str, *, search_result_url: str | None = None) -> list[WebCard]:
    origin_url = search_result_url if search_result_url is not None else url
    if len(payload) > MAX_BODY or not source_url(url) or not source_url(origin_url):
        raise InvalidWebContent("Invalid HTML source")
    try:
        # The HTML parser repairs omitted table end tags without fetching anything.
        page = document_fromstring(payload, parser=HTMLParser(encoding="utf-8", no_network=True))
    except ParserError:
        return []
    observed = datetime.now(timezone.utc)
    groups: dict[str, list[WebCard]] = {}
    for index, node in enumerate(page.iter()):
        if any(_excluded_html(parent) for parent in node.iterancestors()):
            continue
        if node.tag == "script" and node.get("type", "").lower() == "application/ld+json" and "hidden" not in node.attrib:
            try:
                raw = json.loads(node.text or "", parse_float=Decimal, object_pairs_hook=_json_claims)
            except (ValueError, RecursionError):
                continue
            products = list(_json_items(raw, f"JSON-LD[{index}]"))
        elif not _excluded_html(node) and "itemscope" in node.attrib and _item_type(node) == "Product":
            products = [(_microdata(node), f"HTML[{index}]")]
        else:
            continue
        known_offers = {}
        duplicate_ids = set()
        for item, locator in products:
            if item.get("@type") in ("Offer", "AggregateOffer") and isinstance(item.get("@id"), str):
                key = _reference_id(url, item["@id"])
                if not key:
                    continue
                if key in known_offers and known_offers[key][0] != item:
                    duplicate_ids.add(key)
                known_offers.setdefault(key, (item, locator))
        for key in duplicate_ids:
            known_offers.pop(key)
        for product, locator in products:
            for card in _product_cards(product, locator, url, observed, known_offers):
                if origin_url != url:
                    evidence = dict(card.evidence)
                    evidence["search_result_url"] = WebEvidence(
                        locator="SearchResult.url", value=origin_url,
                    )
                    card = card.model_copy(update={"evidence": evidence})
                groups.setdefault(card.card_id, []).append(card)
    merged = [card for group in groups.values() for card in _merge_group(group)]
    offer_products: dict[str, set[str]] = {}
    sku_products: dict[str, set[str]] = {}
    for card in merged:
        reference = card.evidence.get("offer_id")
        if reference:
            offer_products.setdefault(_reference_id(url, reference.value), set()).add(card.variant_id)
        if card.article:
            sku_products.setdefault(card.article, set()).add(card.variant_id)
    cards = []
    for card in merged[:MAX_PAGES]:
        reference = card.evidence.get("offer_id")
        item_reference = card.evidence.get("offer_item_reference")
        sku_reference = card.evidence.get("offer_item_sku")
        ambiguous_bindings = []
        if item_reference:
            markers = json.loads(item_reference.value)
            matching_variants = {
                candidate.variant_id for candidate in merged
                if _item_reference_matches_card(markers, candidate, url)
            }
            if matching_variants != {card.variant_id}:
                ambiguous_bindings.append(sku_reference or item_reference)
        if sku_reference and len(sku_products.get(sku_reference.value, ())) > 1:
            if all(proof.locator != sku_reference.locator for proof in ambiguous_bindings):
                ambiguous_bindings.append(sku_reference)
        if reference and len(offer_products[_reference_id(url, reference.value)]) > 1:
            ambiguous_bindings.append(reference)

        if ambiguous_bindings:
            kind = "unconfirmed" if card.terms.kind == "exact" else card.terms.kind
            evidence = dict(card.evidence)
            index = 0
            for proof in ambiguous_bindings:
                key = "offer_binding" if index == 0 else f"offer_binding [{index}]"
                while key in evidence:
                    index += 1
                    key = f"offer_binding [{index}]"
                evidence[key] = WebEvidence(
                    locator=proof.locator,
                    value="Предложение может относиться к нескольким изделиям",
                )
                index += 1
            card = card.model_copy(update={
                "price": None,
                "terms": card.terms.model_copy(update={"kind": kind}),
                "evidence": evidence,
            })
        cards.append(card)
    return cards
