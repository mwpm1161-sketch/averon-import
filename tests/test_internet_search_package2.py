from __future__ import annotations

import pytest

from averon_import.services.sourcing.internet_search import InternetSearchLite, plan_web_search_queries
from averon_import.services.sourcing.models import ProductUnderstandingProvenance, ProductUnderstandingResult
from averon_import.services.sourcing.web_requirements import build_web_intent
from averon_import.services.sourcing.web_content import WebCard, page_cards
from test_internet_search_lite import COMPENSATOR, scenario
from test_internet_search_review import json_page, offer, product, run_with


def _search_xml(url: str | None = None) -> bytes:
    document = f"<group><doc><url>{url}</url></doc></group>" if url else ""
    return (
        "<yandexsearch><response><results><grouping>" + document
        + "</grouping></results></response></yandexsearch>"
    ).encode()


def test_alternative_article_query_finds_candidate_not_returned_for_name(scenario):
    scenario.row.update({
        "name": "Промышленный насос",
        "code": "P-17",
        "manufacturer": "АкваТех",
        "required_attributes": {"Напор": "30 м"},
    })
    scenario.save_result()
    target = "https://supplier.example/pump-p17"
    calls = []

    def search_xml(query):
        calls.append(query)
        return _search_xml(target if query == "Промышленный насос P-17" else None)

    scenario.transport.search_xml = search_xml
    scenario.transport.page_html = lambda _url: json_page(product(
        name="Промышленный насос",
        sku="P-17",
        manufacturer="АкваТех",
        offers=offer(),
        additionalProperty=[{"name": "Напор", "value": "30 м"}],
    ))

    run = scenario.wait(scenario.start(), status="completed")

    assert calls[0] == "Промышленный насос"
    assert "Промышленный насос P-17" in calls[1:]
    assert len(calls) <= 4 and len(calls) == len(set(calls))
    assert len(run["cards"]) == 1
    assert run["cards"][0]["match"] == "MATCH", run["cards"][0]["match_details"]
    assert WebCard.model_validate(run["cards"][0]).offer().price is None


def test_expanded_synonym_query_does_not_relax_source_requirements(scenario):
    scenario.row.update({
        "name": "Кабель силовой K-22",
        "code": "K-22",
        "required_attributes": {"Напряжение": "0,4 kV"},
        "search_synonyms": ["power cable K-22"],
    })
    scenario.save_result()
    target = "https://supplier.example/power-cable-k22"
    calls = []

    def search_xml(query):
        calls.append(query)
        return _search_xml(target if query == "power cable K-22" else None)

    scenario.transport.search_xml = search_xml
    scenario.transport.page_html = lambda _url: json_page(product(
        name="Power cable K-22",
        sku="K-22",
        offers=offer(),
    ))

    run = scenario.wait(scenario.start(), status="completed")

    assert "power cable K-22" in calls
    assert len(run["cards"]) == 1
    card = run["cards"][0]
    assert card["match"] == "REVIEW"
    assert card["match_details"]["missing_attributes"] == ["voltage"]
    assert WebCard.model_validate(card).offer().price is None


def test_offline_product_understanding_query_does_not_replace_source_requirements(scenario):
    scenario.row.update({
        "name": "Кабель силовой K-22",
        "code": "K-22",
        "required_attributes": {"Напряжение": "400 В"},
    })
    scenario.save_result()
    target = "https://supplier.example/power-cable-k22"
    calls = []

    def search_xml(query):
        calls.append(query)
        return _search_xml(target if query == "power cable K-22" else None)

    scenario.transport.search_xml = search_xml
    scenario.transport.page_html = lambda _url: json_page(product(
        name="Power cable K-22",
        sku="K-22",
        offers=offer(),
        additionalProperty=[{"name": "Напряжение", "value": "400 В"}],
    ))

    def offline_understanding(_row, baseline):
        proposal = baseline.model_copy(update={
            "search_queries": ["power cable K-22"],
            "required_attributes": {"Напряжение": "220 В"},
        })
        resolved = baseline.model_copy(update={"search_queries": ["power cable K-22"]})
        return ProductUnderstandingResult(
            baseline_intent=baseline,
            ai_proposal=proposal,
            resolved_intent=resolved,
            mode="qwen",
            provenance=ProductUnderstandingProvenance(
                provider="deterministic-offline-stub",
                model="fixture",
                parser_revision="package2-test",
            ),
        )

    scenario.monkeypatch.setattr(
        scenario.main.app.state,
        "internet_search",
        InternetSearchLite(
            scenario.transport, scenario.store.write_json,
            offline_understanding=offline_understanding,
        ),
    )

    run = scenario.wait(scenario.start(), status="completed")

    assert "power cable K-22" in calls
    assert len(run["cards"]) == 1
    assert run["cards"][0]["match"] == "MATCH"
    assert set(run["cards"][0]["match_details"]["matched_attributes"]) == {"article", "voltage"}
    assert WebCard.model_validate(run["cards"][0]).offer().price is None


def test_query_plan_is_bounded_and_keeps_model_article_units_and_operators():
    row = {
        "id": "row-2",
        "name": "Преобразователь",
        "type_mark": "PX-7",
        "code": "007",
        "manufacturer": "ЭнергоМодуль",
        "required_attributes": {"Порог напряжения": "≥ 10 V"},
        "search_synonyms": ["voltage converter PX-7"],
    }
    intent, _ = build_web_intent(row)

    queries = plan_web_search_queries(row, intent)

    assert queries[0] == "Преобразователь"
    assert len(queries) <= 4 and len({query.casefold() for query in queries}) == len(queries)
    assert any("PX-7" in query and "007" in query for query in queries)
    assert any("≥ 10 V" in query for query in queries)
    assert "voltage converter PX-7" in queries


def test_query_plan_can_fall_back_to_an_article_without_a_public_name():
    row = {"id": "row-3", "name": "", "code": "ZX-003"}
    intent, _ = build_web_intent(row)

    assert plan_web_search_queries(row, intent) == ("ZX-003",)


@pytest.mark.parametrize(("name", "code", "attribute", "value"), [
    ("Кабель управления", "C-14", "Материал оболочки", "LSZH"),
    ("Датчик давления", "S-2", "Выходной сигнал", "4–20 mA"),
    ("Оптический узел", "O-9", "Когерентность фронта", "0,92"),
])
def test_unknown_engineering_attributes_match_without_category_templates(
    scenario, name, code, attribute, value,
):
    scenario.row.update({
        "name": f"{name} {code}",
        "code": code,
        "required_attributes": {attribute: value},
    })
    scenario.save_result()
    card = product(
        name=f"{name} {code}",
        sku=code,
        offers=offer(),
        additionalProperty=[{"name": attribute, "value": value}],
    )
    _, result = run_with(scenario, card)
    assert result["match"] == "MATCH"
    assert attribute.casefold() in result["match_details"]["matched_attributes"]
    assert WebCard.model_validate(result).offer().price is None


def test_ambiguous_arbitrary_observations_remain_evidence_not_match():
    item = product(
        **{"@id": "#sensor"},
        additionalProperty=[
            {"name": "Выходной сигнал", "value": "4–20 mA"},
            {"name": "Выходной сигнал", "value": "0–10 V"},
        ],
    )

    card, = page_cards(json_page(item), COMPENSATOR)

    assert card.attributes.get("Выходной сигнал") is None
    assert "выходной сигнал" in (*card.observation_conflicts, *card.ambiguous_attributes)
    assert {
        proof.value for key, proof in card.evidence.items()
        if "Выходной сигнал" in key or "выходной сигнал" in key.casefold()
    } >= {"4–20 mA", "0–10 V"}
