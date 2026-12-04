"""Bounded decoding and product evidence for the offline web sourcing slice."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import urlsplit
from xml.etree import ElementTree

from pydantic import BaseModel, ConfigDict

from averon_import.services.jobs import stable_fingerprint
from averon_import.services.sourcing.models import MatchDecision, MatchResult, Offer
from averon_import.services.sourcing.web_requirements import web_offer_attributes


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
    explanation: str = ""

    @classmethod
    def from_match(cls, match: MatchResult, source_conflicts: tuple[str, ...]) -> WebMatchDetails:
        return cls(
            matched_attributes=tuple(match.matched_attributes),
            supporting_attributes=tuple(match.supporting_attributes),
            conflicting_attributes=tuple(match.conflicting_attributes),
            missing_attributes=tuple(match.missing_attributes),
            source_conflicts=source_conflicts,
            explanation=match.explanation,
        )


class WebCard(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    card_id: str
    variant_id: str
    title: str
    seller: str
    article: str
    url: str
    retrieved_at: datetime
    price: WebPrice | None
    attributes: dict[str, str]
    evidence: dict[str, WebEvidence]
    match: MatchDecision = MatchDecision.REVIEW
    match_details: WebMatchDetails | None = None

    def offer(self) -> Offer:
        """Identity projection only. Commercial selection must never use it."""
        return Offer(
            offer_id=self.card_id,
            provider=WEB_PROVIDER,
            source_item_id=self.variant_id,
            title=self.title,
            article=self.article,
            price=None,
            price_unit="",
            url=self.url,
            attributes=web_offer_attributes(self.attributes),
            retrieved_at=self.retrieved_at,
        )


@dataclass
class _Element:
    tag: str
    attrs: dict[str, str]
    children: list[_Element | str] = field(default_factory=list)


class _Page(HTMLParser):
    _void = frozenset("area base br col embed hr img input link meta param source track wbr".split())

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Element("", {})
        self.stack = [self.root]
        self.elements: list[_Element] = []

    def handle_starttag(self, tag, attrs):
        node = _Element(tag, {key: value or "" for key, value in attrs})
        self.elements.append(node)
        self.stack[-1].children.append(node)
        if tag not in self._void:
            if len(self.stack) >= 64:
                raise InvalidWebContent("HTML nesting limit exceeded")
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self._void:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _text_content(node: _Element) -> str:
    if node.tag in {"script", "style", "template"} or "hidden" in node.attrs:
        return ""
    return " ".join(
        _text_content(child) if isinstance(child, _Element) else child.strip()
        for child in node.children
    ).strip()


def _microdata(node: _Element) -> dict:
    item: dict = {"@type": node.attrs.get("itemtype", "").split("/")[-1]}

    def add_children(parent: _Element) -> None:
        for child in parent.children:
            if not isinstance(child, _Element) or child.tag in {"script", "style", "template"}:
                continue
            name = child.attrs.get("itemprop", "")
            if "itemscope" in child.attrs:
                if name:
                    item.setdefault(name, []).append(_microdata(child))
                continue
            if name:
                value = child.attrs.get("content") or child.attrs.get("value") or _text_content(child)
                item.setdefault(name, []).append(value)
            else:
                add_children(child)

    add_children(node)
    return {key: value[0] if isinstance(value, list) and len(value) == 1 else value
            for key, value in item.items()}


def _objects(value: object) -> list[dict]:
    values = value if isinstance(value, list) else [value]
    return [item for item in values if isinstance(item, dict)]


def _scalar(value: object, limit: int = 300) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        return ""
    value = str(value).strip()
    return value if len(value) <= limit else ""


def _price(offer: dict, base: str) -> tuple[WebPrice | None, dict[str, WebEvidence]]:
    specs = _objects(offer.get("priceSpecification"))
    if len(specs) > 1:
        return None, {}
    spec = specs[0] if specs else {}
    conditional = {"minPrice", "maxPrice", "eligibleQuantity", "eligibleTransactionVolume", "validForMemberTier"}
    if conditional.intersection(offer) or conditional.intersection(spec):
        return None, {}
    fields: dict[str, WebEvidence] = {}
    for key in ("price", "priceCurrency", "unitText"):
        direct = _scalar(offer.get(key))
        scoped = _scalar(spec.get(key))
        if (key in offer and not direct) or (key in spec and not scoped):
            return None, {}
        if direct and scoped and direct != scoped:
            return None, {}
        value = direct or scoped
        if not value:
            return None, {}
        locator = f"{base}.{key}" if direct else f"{base}.priceSpecification.{key}"
        fields[key] = WebEvidence(locator=locator, value=value)
    amount = fields["price"].value
    currency = fields["priceCurrency"].value
    unit = fields["unitText"].value
    if not re.fullmatch(r"[0-9]{1,12}(?:[.,][0-9]{1,4})?", amount):
        return None, {}
    if not re.fullmatch(r"[A-Z]{3}", currency) or unit.casefold() in {"-", "—", "unknown", "не указано"}:
        return None, {}
    price = Decimal(amount.replace(",", "."))
    if price <= 0:
        return None, {}
    return WebPrice(amount=price, currency=currency, unit=unit), fields


def _bound_offer(offer: dict, article: str, product_id: str) -> bool:
    if offer.get("@type") != "Offer":
        return False
    if "sku" in offer and (_scalar(offer["sku"]) != article or not article):
        return False
    if "itemOffered" not in offer:
        return True
    offered = offer["itemOffered"]
    if not isinstance(offered, dict):
        return False
    sku = _scalar(offered.get("sku"))
    identity = _scalar(offered.get("@id"), 2048)
    return bool((sku or identity) and (not sku or sku == article) and (not identity or identity == product_id))


def _product_cards(product: dict, locator: str, url: str, observed: datetime) -> list[WebCard]:
    if product.get("@type") != "Product" or product.get("hasVariant"):
        return []
    title = _scalar(product.get("name"))
    if not title:
        return []
    article = _scalar(product.get("sku"))
    product_id = _scalar(product.get("@id"), 2048)
    variant = article or product_id or _scalar(product.get("model")) or title
    evidence = {"name": WebEvidence(locator=f"{locator}.name", value=title)}
    if article:
        evidence["sku"] = WebEvidence(locator=f"{locator}.sku", value=article)
    attributes: dict[str, str] = {}
    for index, attribute in enumerate(_objects(product.get("additionalProperty"))[:60]):
        name = _scalar(attribute.get("name"))
        raw_value = attribute.get("value")
        value = str(raw_value).lower() if isinstance(raw_value, bool) else _scalar(raw_value)
        if name and value and name not in attributes:
            attributes[name] = value
            evidence[f"attribute:{name}"] = WebEvidence(
                locator=f"{locator}.additionalProperty[{index}]", value=value,
            )

    result = []
    offers = [
        (index, offer) for index, offer in enumerate(_objects(product.get("offers"))[:MAX_PAGES])
        if _bound_offer(offer, article, product_id)
    ]
    for index, offer in offers or [(0, {})]:
        base = f"{locator}.offers[{index}]"

        raw_seller = offer.get("seller")
        seller = _scalar(raw_seller.get("name")) if isinstance(raw_seller, dict) else ""
        item_evidence = dict(evidence)
        price = None
        if seller:
            item_evidence["seller"] = WebEvidence(locator=f"{base}.seller.name", value=seller)
            if article or product_id or _scalar(product.get("model")):
                price, price_evidence = _price(offer, base)
                item_evidence.update(price_evidence)
        result.append(WebCard(
            card_id=stable_fingerprint([url, variant, seller]),
            variant_id=variant,
            title=title,
            seller=seller,
            article=article,
            url=url,
            retrieved_at=observed,
            attributes=attributes,
            evidence=item_evidence,
            price=price,
        ))
    return result


def page_cards(payload: bytes, url: str) -> list[WebCard]:
    if len(payload) > MAX_BODY or not source_url(url):
        raise InvalidWebContent("Invalid HTML source")
    page = _Page()
    try:
        page.feed(payload.decode("utf-8-sig"))
        page.close()
    except UnicodeError as exc:
        raise InvalidWebContent("Invalid HTML encoding") from exc
    observed = datetime.now(timezone.utc)
    cards: dict[str, WebCard] = {}
    for index, node in enumerate(page.elements):
        if node.tag == "script" and node.attrs.get("type", "").lower() == "application/ld+json":
            try:
                raw = json.loads("".join(part for part in node.children if isinstance(part, str)),
                                 parse_float=Decimal)
            except (ValueError, RecursionError):
                continue
            products = _objects(raw.get("@graph")) if isinstance(raw, dict) and "@graph" in raw else _objects(raw)
            source = f"JSON-LD[{index}]"
        elif "itemscope" in node.attrs and node.attrs.get("itemtype", "").endswith("/Product"):
            products = [_microdata(node)]
            source = f"HTML[{index}]"
        else:
            continue
        for offset, product in enumerate(products):
            for card in _product_cards(product, f"{source}[{offset}]", url, observed):
                earlier = cards.get(card.card_id)
                if earlier is None:
                    cards[card.card_id] = card
                elif earlier.price != card.price:
                    evidence = {key: value for key, value in earlier.evidence.items()
                                if key not in {"price", "priceCurrency", "unitText"}}
                    cards[card.card_id] = earlier.model_copy(update={"price": None, "evidence": evidence})
    return list(cards.values())[:MAX_PAGES]
