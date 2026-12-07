from __future__ import annotations

import pytest

from averon_import.services.sourcing.web_content import page_cards
from test_internet_search_lite import COMPENSATOR, scenario
from test_internet_search_review import json_page, offer, product, run_with


def property_value(name, value):
    return {"name": name, "value": value}


def microdata(*, relation="", price_text="50", modifiers=""):
    return f"""
    <section itemscope itemtype="https://schema.org/Product" itemid="#unit">
      <meta itemprop="name" content="Испытательный модуль">
      <meta itemprop="sku" content="Z-17"><meta itemprop="model" content="M1">
      <section itemscope itemprop="offers" itemtype="https://schema.org/Offer" itemid="#offer">
        <span itemscope itemprop="seller" itemtype="https://schema.org/Organization" itemid="#seller">
          <meta itemprop="name" content="Поставщик"></span>
        {relation}<span itemprop="price" content="50">{price_text}</span>
        <meta itemprop="priceCurrency" content="RUB"><meta itemprop="unitText" content="шт.">
        {modifiers}
      </section>
    </section>
    """.encode()


def test_web_polarity_is_not_removed(scenario):
    scenario.row["required_attributes"] = {"Контакт": "N+"}
    scenario.save_result()
    _, card = run_with(scenario, product(additionalProperty=[property_value("Контакт", "N-")]))
    assert card["match"] == "REJECT"


def test_web_conflicting_models_remain_observations(scenario):
    scenario.row["type_mark"] = "XR-1"
    scenario.save_result()
    _, card = run_with(scenario, product(
        model="XR-1", additionalProperty=[property_value("model", "XR-2")],
    ))
    assert card["match"] == "REVIEW"
    assert {"XR-1", "XR-2"} <= {proof["value"] for proof in card["evidence"].values()}


def test_microdata_nested_item_offered_contradicts_product():
    payload = microdata(relation="""
      <span itemprop="itemOffered" itemscope itemtype="https://schema.org/Product">
        <meta itemprop="sku" content="Z-17"><meta itemprop="model" content="M2">
      </span>""")
    card, = [card for card in page_cards(payload, COMPENSATOR) if card.model == "M1"]
    assert card.price is None
    assert card.evidence["offer_binding [0]"].locator.endswith(".itemOffered")


def test_visible_minimum_cannot_become_exact_price():
    card, = page_cards(microdata(price_text="от 50"), COMPENSATOR)
    assert card.price is None


def test_compatible_observation_enriches_one_identified_offer():
    identified = product(**{"@id": "#product"}, offers=offer(**{"@id": "#offer"}))
    richer = {**identified, "additionalProperty": [property_value("Изоляция", "Керамика")]}
    card, = page_cards(json_page(identified, richer), COMPENSATOR)
    assert card.attributes["Изоляция"] == "Керамика" and card.price is not None


@pytest.mark.parametrize(("key", "required", "observed", "expected"), [
    ("Контакт", "N−", "N-", "MATCH"),
    ("Контакт", "N+", "N-", "REJECT"),
    ("mpn", "007", "7", "REJECT"),
    ("Режим", "A/B", "AB", "REJECT"),
    ("Коэффициент", "1,23", "12,3", "REJECT"),
    ("Напряжение", "−1,25 В", "-1.25 V", "MATCH"),
    ("Напряжение", "−1,25 В", "1.25 V", "REJECT"),
    ("power", "1.5 кВт", "1500 W", "MATCH"),
    ("Длина", "10–20 mm", "10..20 mm", "MATCH"),
    ("Длина", "10–20 mm", "30–40 mm", "REJECT"),
    ("Длина", "10–20 mm", "15–25 mm", "REVIEW"),
    ("Длина", "10 ± 0,1 mm", "10 +/- 0.1 mm", "MATCH"),
    ("Длина", "≥ 10 mm", ">=10 mm", "MATCH"),
    ("Длина", "≥ 10 mm", ">10 mm", "REVIEW"),
    ("Длина", "10 mm", "10 cm", "REVIEW"),
    ("Контакт", "N+", "не указано", "REVIEW"),
])
def test_web_technical_comparison_classes(scenario, key, required, observed, expected):
    scenario.row["required_attributes"] = {key: required}
    scenario.save_result()
    _, card = run_with(scenario, product(additionalProperty=[property_value(key, observed)]))
    assert card["match"] == expected
    assert {proof["value"] for proof in card["evidence"].values()} >= {observed}
    if expected == "REVIEW" and observed != "не указано":
        assert card["match_details"]["ambiguous_attributes"]
        assert not card["match_details"]["conflicting_attributes"]


def test_free_text_inequality_is_not_inferred_as_exact_scalar(scenario):
    scenario.row["note"] = "Требование ≥ 220 В"
    scenario.save_result()
    _, card = run_with(scenario, product(additionalProperty=[property_value("Напряжение", "220 В")]))
    assert card["match"] == "REVIEW"
    assert card["match_details"]["ambiguous_attributes"] == ["voltage"]


@pytest.mark.parametrize(("reference", "expected"), [
    ('<span itemprop="itemOffered" itemscope itemtype="https://schema.org/Product">'
     '<meta itemprop="model" content="M1"></span>', True),
    ('<link itemprop="itemOffered" href="#unit">', True),
    ('<link itemprop="itemOffered" href="https://supplier.example/compensator#unit">', True),
    ('<link itemprop="itemOffered" href="#other">', False),
    ('<link itemprop="itemOffered" href="http://[">', False),
    ('<span itemprop="description"><link itemprop="itemOffered" href="#unit"></span>', True),
    ('<span itemprop="description"><link itemprop="itemOffered" href="#other"></span>', False),
    ('<span hidden><link itemprop="itemOffered" href="#other"></span>', False),
    ('<span itemprop="itemOffered" itemscope itemtype="https://schema.org/Product" itemref="unread">'
     '<meta itemprop="model" content="M1"></span>', False),
    ('<span itemprop="itemOffered" itemscope itemtype="https://schema.org/Product"></span>', False),
    ('<span itemprop="itemOffered" hidden><meta itemprop="model" content="M2"></span>', False),
])
def test_microdata_price_requires_proven_relation(reference, expected):
    card, = [card for card in page_cards(microdata(relation=reference), COMPENSATOR) if card.model == "M1"]
    assert (card.price is not None) == expected
    if expected:
        assert card.terms.kind == "exact" and card.price.amount == 50


@pytest.mark.parametrize(("reference", "expected"), [
    ("#unit", True),
    ("#other", False),
    ({"sku": "FQ-17", "model": "M2"}, False),
    ({"sku": "FQ-17"}, True),
])
def test_jsonld_local_offer_reference_preserves_product_binding(reference, expected):
    item = product(**{"@id": "#unit"}, offers={"@id": "#offer"})
    quote = offer(**{"@id": "#offer"}, itemOffered=reference)
    card, = page_cards(json_page({"@graph": [item, quote]}), COMPENSATOR)
    assert (card.price is not None) == expected
    if expected:
        assert "offers" not in card.evidence["price"].locator


@pytest.mark.parametrize(("label", "kind", "confirmed"), [
    ("50", "exact", True),
    ("50,00", "exact", True),
    ("50 ₽", "exact", True),
    ("От 50 ₽", "minimum", False),
    ("from 50", "minimum", False),
    ("50 при покупке упаковки", "conditional", False),
    ("51", "unconfirmed", False),
    ("цена уточняется", "unconfirmed", False),
])
def test_microdata_preserves_visible_price_qualifiers(label, kind, confirmed):
    card, = page_cards(microdata(price_text=label), COMPENSATOR)
    assert card.terms.kind == kind
    assert (card.price is not None) == confirmed
    if label != "50":
        assert label in {fact.value for fact in card.evidence.values()}


@pytest.mark.parametrize(("quote", "kind"), [
    (offer(price="от 100"), "minimum"),
    (offer(priceSpecification={"minPrice": "100"}), "minimum"),
    (offer(priceSpecification={"eligibleQuantity": 10}), "conditional"),
    ({**offer(lowPrice="100"), "@type": "AggregateOffer"}, "minimum"),
])
def test_jsonld_price_qualifiers_restrict_confirmation(quote, kind):
    card, = page_cards(json_page(product(offers=quote)), COMPENSATOR)
    assert card.terms.kind == kind and card.price is None


def test_ambiguous_enrichment_does_not_transfer_an_offer_between_variants():
    item = product(**{"@id": "#product"})
    entries = [
        {**item, "offers": offer(price="10"), "additionalProperty": [property_value("Контакт", "N+")]},
        {**item, "offers": offer(price="15")},
        {**item, "offers": offer(price="20"), "additionalProperty": [property_value("Контакт", "N-")]},
    ]
    cards = page_cards(json_page(*entries), COMPENSATOR)
    assert len({card.variant_id for card in cards}) == 3
    assert {card.attributes.get("Контакт"): card.price.amount for card in cards} == {"N+": 10, None: 15, "N-": 20}


def test_different_offer_identifiers_are_kept_separate():
    item = product(**{"@id": "#product"}, offers=[offer(**{"@id": "#first"}), offer(**{"@id": "#second"})])
    first, second = page_cards(json_page(item), COMPENSATOR)
    assert first.variant_id == second.variant_id and first.card_id != second.card_id


def test_enrichment_preserves_saved_choice_and_changes_content_version(scenario):
    item = product(**{"@id": "#product"}, offers=offer(**{"@id": "#offer"}))
    earlier, old_card = run_with(scenario, item)
    saved = scenario.selection(earlier, old_card).json()["run"]["selection"]
    later, new_card = run_with(scenario, item, {**item, "additionalProperty": [property_value("Изоляция", "Керамика")]})
    assert new_card["card_id"] == old_card["card_id"]
    assert new_card["card_version"] != old_card["card_version"]
    assert scenario.selection(later, old_card).status_code == 409
    assert scenario.request("GET", earlier).json()["run"]["selection"] == saved
    scenario.restart()
    assert scenario.request("GET", earlier).json()["run"]["selection"] == saved


def test_conflicting_commercial_observations_cannot_be_restored_by_third_duplicate():
    cards = page_cards(json_page(*[
        product(**{"@id": "#product"}, offers=offer(
            **{"@id": "#offer"}, price=value, priceCurrency=currency, unitText=unit,
        ))
        for value, currency, unit in [("50", "RUB", "шт."), ("60", "USD", "кг"), ("70", "EUR", "м")]
    ]), COMPENSATOR)
    card, = cards
    assert card.price is None and card.terms.kind == "unconfirmed"


def test_visible_currency_cannot_confirm_conflicting_structured_currency():
    payload = microdata(price_text="50 ₽").replace(b'content="RUB"', b'content="USD"')
    card, = page_cards(payload, COMPENSATOR)
    assert card.price is None and not card.terms.currency_verified


def test_same_offer_id_cannot_be_attributed_to_two_products():
    quote = offer(**{"@id": "#shared"})
    cards = page_cards(json_page(
        product(model="M1", offers=quote),
        product(model="M2", offers=quote),
    ), COMPENSATOR)
    assert len(cards) == 2 and all(card.price is None for card in cards)


def test_item_offered_sku_alone_does_not_identify_variant_when_page_shares_sku():
    ambiguous = offer(itemOffered={"sku": "FQ-17"})
    cards = page_cards(json_page(product(offers=ambiguous), product(model="M2", offers=offer())), COMPENSATOR)
    first, second = cards
    assert first.model == "M1" and first.price is None
    assert first.evidence["offer_binding"].locator.endswith(".itemOffered.sku")
    assert second.model == "M2" and second.price is not None


def test_shared_offer_identity_is_ambiguous_after_splitting_variants():
    quote = offer(**{"@id": "#shared"})
    item = product(**{"@id": "#product"}, offers=quote)
    cards = page_cards(json_page(
        {**item, "additionalProperty": [property_value("Контакт", "N+")]},
        {**item, "additionalProperty": [property_value("Контакт", "N-")]},
    ), COMPENSATOR)
    assert len(cards) == 2 and all(card.price is None for card in cards)


@pytest.mark.parametrize("as_jsonld", [False, True])
def test_repeated_direct_model_fields_preserve_conflict(as_jsonld):
    if as_jsonld:
        payload = json_page(product(model=["M1", "M2"], offers=offer()))
    else:
        payload = microdata().replace(b'<meta itemprop="model" content="M1">',
                                      b'<meta itemprop="model" content="M1"><meta itemprop="model" content="M2">')
    card, = page_cards(payload, COMPENSATOR)
    assert card.price is None and "model" in card.observation_conflicts
    assert {proof.value for proof in card.evidence.values() if ".model" in proof.locator} == {"M1", "M2"}


def test_amount_with_visible_currency_still_needs_structured_currency():
    payload = microdata(price_text="50 ₽").replace(b'itemprop="priceCurrency"', b'itemprop="unknown"')
    card, = page_cards(payload, COMPENSATOR)
    assert card.price is None and not card.terms.currency_verified


def test_visible_price_with_unrelated_nested_item_cannot_confirm_amount():
    card, = [card for card in page_cards(microdata(price_text="""
        50<span itemscope itemtype="https://schema.org/Product">
          <meta itemprop="name" content="Другой товар">от 100
        </span>
    """), COMPENSATOR) if card.model == "M1"]
    assert card.price is None and card.terms.kind == "unconfirmed"
@pytest.mark.parametrize(("key", "required", "observed", "expected"), [
    ("power_w", 1500, "1.5 kW", "MATCH"),
    ("power_w", 1500, "1500 kW", "REJECT"),
    ("power_kw", 1.5, "1500 W", "MATCH"),
    ("power_w", "1500 W", "1.5 kW", "MATCH"),
    ("power_w", "1500 kW", "1500 kW", "REVIEW"),
])
def test_power_alias_units_are_preserved_in_web_requirements(scenario, key, required, observed, expected):
    scenario.row["required_attributes"] = {key: required}
    scenario.save_result()
    _, card = run_with(scenario, product(additionalProperty=[property_value("power", observed)]))
    assert card["match"] == expected


def test_model_only_item_offered_reference_is_ambiguous_with_duplicate_models():
    first = product(**{
        "@id": "#p1", "sku": "S1", "model": "M1",
        "offers": offer(itemOffered={"model": "M1"}, price="50"),
    })
    second = product(**{
        "@id": "#p2", "sku": "S2", "model": "M1",
        "offers": offer(price="60"),
    })
    cards = page_cards(json_page(first, second), COMPENSATOR)
    by_sku = {card.article: card for card in cards}
    assert by_sku["S1"].price is None
    assert by_sku["S1"].terms.kind == "unconfirmed"
    assert by_sku["S2"].price is not None and by_sku["S2"].price.amount == 60


def test_full_item_offered_identity_combination_remains_confirmed():
    first = product(**{
        "@id": "#p1", "sku": "S1", "model": "M1",
        "offers": offer(itemOffered={"sku": "S1", "model": "M1"}, price="50"),
    })
    second = product(**{
        "@id": "#p2", "sku": "S2", "model": "M1",
        "offers": offer(price="60"),
    })
    cards = page_cards(json_page(first, second), COMPENSATOR)
    by_sku = {card.article: card for card in cards}
    assert by_sku["S1"].price is not None and by_sku["S1"].price.amount == 50
    assert by_sku["S2"].price is not None and by_sku["S2"].price.amount == 60


@pytest.mark.parametrize("prefix", ["от ", "<span>от</span> "])
def test_microdata_preceding_minimum_qualifier_restricts_exact_price(prefix):
    card, = page_cards(microdata(relation=prefix), COMPENSATOR)
    assert card.terms.kind == "minimum" and card.price is None
    assert any("от 50" in proof.value.casefold() for proof in card.evidence.values())


def test_minimum_qualifier_in_neighbor_product_does_not_change_exact_price():
    neighbor = """
      <section itemscope itemtype="https://schema.org/Product" itemid="#neighbor">
        <meta itemprop="name" content="Другой товар"><meta itemprop="sku" content="N-1">
        <span>от</span>
      </section>
    """
    cards = page_cards(neighbor.encode() + microdata(), COMPENSATOR)
    card, = [item for item in cards if item.model == "M1"]
    assert card.terms.kind == "exact" and card.price is not None


def test_minimum_prefix_in_one_offer_does_not_change_adjacent_exact_offer():
    page = """
      <section itemscope itemtype="https://schema.org/Product" itemid="#p">
        <meta itemprop="name" content="Product"><meta itemprop="sku" content="S1">
        <meta itemprop="model" content="M1">
        <section itemscope itemprop="offers" itemtype="https://schema.org/Offer" itemid="#minimum">
          <span itemscope itemprop="seller" itemtype="https://schema.org/Organization">
            <meta itemprop="name" content="Seller"></span>
          <span>от</span> <span itemprop="price" content="50">50</span>
          <meta itemprop="priceCurrency" content="RUB"><meta itemprop="unitText" content="шт.">
        </section>
        <section itemscope itemprop="offers" itemtype="https://schema.org/Offer" itemid="#exact">
          <span itemscope itemprop="seller" itemtype="https://schema.org/Organization">
            <meta itemprop="name" content="Seller"></span>
          <span itemprop="price" content="60">60</span>
          <meta itemprop="priceCurrency" content="RUB"><meta itemprop="unitText" content="шт.">
        </section>
      </section>
    """.encode("utf-8")
    cards = page_cards(page, COMPENSATOR)
    terms_by_offer = {card.evidence["offer_id"].value: (card.terms.kind, card.price) for card in cards}
    assert terms_by_offer["#minimum"][0] == "minimum" and terms_by_offer["#minimum"][1] is None
    assert terms_by_offer["#exact"][0] == "exact" and terms_by_offer["#exact"][1] is not None


def test_shared_offer_id_blocks_prices_even_when_item_offered_references_are_unique():
    first = product(**{
        "@id": "#p1", "sku": "S1", "model": "M1",
        "offers": offer(**{"@id": "#shared"},
                         itemOffered={"@id": "#p1", "sku": "S1", "model": "M1"},
                         price="50"),
    })
    second = product(**{
        "@id": "#p2", "sku": "S2", "model": "M2",
        "offers": offer(**{"@id": "#shared"},
                         itemOffered={"@id": "#p2", "sku": "S2", "model": "M2"},
                         price="60"),
    })
    cards = page_cards(json_page(first, second), COMPENSATOR)
    assert len(cards) == 2
    assert all(card.price is None and card.terms.kind == "unconfirmed" for card in cards)


def test_minimum_prefix_before_nested_price_container_restricts_exact_price():
    html = """
      <section itemscope itemtype="https://schema.org/Product" itemid="#p">
        <meta itemprop="name" content="Product"><meta itemprop="sku" content="S1">
        <meta itemprop="model" content="M1">
        <section itemscope itemprop="offers" itemtype="https://schema.org/Offer" itemid="#offer">
          <span itemscope itemprop="seller" itemtype="https://schema.org/Organization">
            <meta itemprop="name" content="Seller"></span>
          <span>от</span>
          <span><span itemprop="price" content="50">50</span></span>
          <meta itemprop="priceCurrency" content="RUB"><meta itemprop="unitText" content="шт.">
        </section>
      </section>
    """.encode("utf-8")
    card, = page_cards(html, COMPENSATOR)
    assert card.terms.kind == "minimum" and card.price is None


def test_item_offered_sku_and_shared_offer_id_guards_both_apply():
    first = product(**{
        "@id": "#p1", "sku": "S1", "model": "M1",
        "offers": offer(**{"@id": "#shared"}, itemOffered={"sku": "S1"}, price="50"),
    })
    second = product(**{
        "@id": "#p2", "sku": "S1", "model": "M2",
        "offers": offer(**{"@id": "#shared"}, itemOffered={"sku": "S1"}, price="60"),
    })
    cards = page_cards(json_page(first, second), COMPENSATOR)
    assert len(cards) == 2 and all(card.price is None for card in cards)
    for card in cards:
        locators = {proof.locator for key, proof in card.evidence.items() if key.startswith("offer_binding")}
        assert any(locator.endswith(".itemOffered.sku") for locator in locators)
        assert any(locator.endswith(".@id") for locator in locators)


def test_table_row_prefix_does_not_confirm_price_in_another_row():
    html = """
      <section itemscope itemtype="https://schema.org/Product" itemid="#p">
        <meta itemprop="name" content="Product"><meta itemprop="sku" content="S1">
        <meta itemprop="model" content="M1">
        <section itemscope itemprop="offers" itemtype="https://schema.org/Offer">
          <span itemscope itemprop="seller" itemtype="https://schema.org/Organization">
            <meta itemprop="name" content="Seller"></span>
          <table><tbody><tr><td><span>от</span></td></tr></tbody>
            <tbody><tr><td><span itemprop="price" content="50">50</span></td></tr></tbody></table>
          <meta itemprop="priceCurrency" content="RUB"><meta itemprop="unitText" content="шт.">
        </section>
      </section>
    """.encode("utf-8")
    card, = page_cards(html, COMPENSATOR)
    assert card.price is None and card.terms.kind == "unconfirmed"
