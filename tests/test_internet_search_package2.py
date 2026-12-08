from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from averon_import.services.jobs import INTERNET_SOURCING
from averon_import.services.sourcing.internet_search import (
    InternetSearchLite,
    plan_web_search_queries,
)
from averon_import.services.sourcing.models import ProductUnderstandingProvenance, ProductUnderstandingResult
from averon_import.services.sourcing.web_requirements import build_web_intent
from averon_import.services.sourcing.web_content import WebCard, page_cards
from test_internet_search_lite import COMPENSATOR, scenario
from test_internet_search_review import json_page, offer, product, run_with


def _search_xml(url: str | None = None) -> bytes:
    return _search_xml_many([url] if url else [])


def _search_xml_many(urls: list[str]) -> bytes:
    document = "".join(f"<group><doc><url>{url}</url></doc></group>" for url in urls)
    return (
        "<yandexsearch><response><results><grouping>" + document
        + "</grouping></results></response></yandexsearch>"
    ).encode()


def _fallback_understanding(baseline):
    return ProductUnderstandingResult(
        baseline_intent=baseline,
        resolved_intent=baseline,
        mode="fallback",
        provenance=ProductUnderstandingProvenance(
            provider="deterministic-offline-stub",
            parser_revision="package2-test",
        ),
    )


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


def test_full_first_page_budget_is_shared_with_alternative_queries(scenario):
    scenario.row.update({
        "name": "Промышленный насос",
        "code": "P-17",
        "manufacturer": "АкваТех",
        "required_attributes": {"Напор": "30 м"},
        "search_synonyms": ["industrial pump P-17"],
    })
    scenario.save_result()
    broad_urls = [f"https://catalog.example/broad-{index}" for index in range(20)]
    target = "https://supplier.example/pump-p17"
    queries = []
    visits = []
    responses = {
        "Промышленный насос": _search_xml_many(broad_urls),
        "Промышленный насос P-17": _search_xml_many([broad_urls[0], target]),
    }

    def search_xml(query):
        queries.append(query)
        return responses.get(query, _search_xml_many([]))

    def page_html(url):
        visits.append(url)
        if url == target:
            return json_page(product(
                **{"@id": "#p17"},
                name="Промышленный насос",
                sku="P-17",
                manufacturer="АкваТех",
                offers=offer(),
                additionalProperty=[{"name": "Напор", "value": "30 м"}],
            ))
        index = int(url.rsplit("-", 1)[1])
        return json_page(product(
            **{"@id": f"#broad-{index}"},
            name=f"Насос исполнения {index}",
            sku=f"B-{index}",
            offers=offer(),
        ))

    scenario.transport.search_xml = search_xml
    scenario.transport.page_html = page_html

    run = scenario.wait(scenario.start(), status="completed")

    assert queries[0] == "Промышленный насос"
    assert "Промышленный насос P-17" in queries[1:]
    assert len(queries) <= 4 and len(queries) == len(set(queries))
    assert len(visits) <= 20
    assert len(visits) == len(set(visits))
    assert len(run["cards"]) <= 20
    exact = [card for card in run["cards"] if card["url"] == target]
    assert len(exact) == 1 and exact[0]["match"] == "MATCH"


@pytest.mark.parametrize("catalog_card_count", [19, 20])
def test_saturated_catalog_page_cannot_consume_alternative_card_budget(scenario, catalog_card_count):
    scenario.row.update({
        "name": "Промышленный насос",
        "code": "A17",
        "required_attributes": {"Напор": "30 м"},
    })
    scenario.save_result()
    catalog_url = "https://catalog.example/pumps"
    target_url = "https://supplier.example/pump-a17"
    calls = []
    visits = []

    def search_xml(query):
        calls.append(query)
        if query == "Промышленный насос":
            return _search_xml(catalog_url)
        if query == "Промышленный насос A17":
            return _search_xml(target_url)
        return _search_xml()

    catalog_products = [
        product(
            **{"@id": f"#catalog-{index}"},
            name=f"Насос серии {index}",
            sku=f"C-{index}",
            offers=offer(),
        )
        for index in range(catalog_card_count)
    ]

    def page_html(url):
        visits.append(url)
        if url == catalog_url:
            return json_page(*catalog_products)
        return json_page(product(
            **{"@id": "#product-a17"},
            name="Промышленный насос",
            sku="A17",
            offers=offer(),
            additionalProperty=[{"name": "Напор", "value": "30 м"}],
        ))

    scenario.transport.search_xml = search_xml
    scenario.transport.page_html = page_html

    run = scenario.wait(scenario.start(), status="completed")

    assert len(calls) <= 4
    assert visits == [catalog_url, target_url]
    assert len(run["cards"]) == 20
    assert any(card["url"] == target_url and card["match"] == "MATCH" for card in run["cards"])


def test_interleaving_deduplicates_overlapping_and_redistributes_short_results():
    from averon_import.services.sourcing.internet_search import _interleave_unique_urls

    selected = _interleave_unique_urls([
        ["u1", "u2", "u3", "u4", "u5", "u6"],
        ["u1", "u3", "u7"],
        [],
        ["u8"],
    ], limit=6)

    assert selected == ["u1", "u8", "u2", "u3", "u7", "u4"]
    assert len(selected) == len(set(selected)) == 6


def test_article_standalone_query_runs_after_empty_combined_identity_search(scenario):
    scenario.row.update({
        "name": "Промышленный насос",
        "code": "P-17",
        "required_attributes": {"Напор": "30 м"},
    })
    scenario.save_result()
    target = "https://supplier.example/pump-p17"
    queries = []

    def search_xml(query):
        queries.append(query)
        return _search_xml(target if query == "P-17" else None)

    scenario.transport.search_xml = search_xml
    scenario.transport.page_html = lambda _url: json_page(product(
        name="Промышленный насос",
        sku="P-17",
        offers=offer(),
        additionalProperty=[{"name": "Напор", "value": "30 м"}],
    ))

    run = scenario.wait(scenario.start(), status="completed")

    assert queries[:3] == ["Промышленный насос", "Промышленный насос P-17", "P-17"]
    assert len(queries) <= 4
    assert len(run["cards"]) == 1 and run["cards"][0]["match"] == "MATCH"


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


def test_duplicate_active_start_does_not_repeat_offline_understanding(scenario):
    entered = Event()
    release = Event()
    calls = []
    submitted = []

    def offline_understanding(_row, baseline):
        calls.append(True)
        acquired = runtime.lock.acquire(timeout=0.1)
        assert acquired
        runtime.lock.release()
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        return _fallback_understanding(baseline)

    runtime = InternetSearchLite(
        scenario.transport, scenario.store.write_json,
        offline_understanding=offline_understanding,
    )
    folder = runtime.folder("buyer-id", scenario.workspace.root, "row-1")

    with ThreadPoolExecutor(max_workers=3) as executor:
        def submit(function, **_options):
            submitted.append(executor.submit(function, lambda *_args, **_kwargs: None))

        args = (
            folder, scenario.row, 3, "buyer-id", scenario.main.sourcing_service,
        )
        first = executor.submit(runtime.start, *args, submit, lambda: True)
        assert entered.wait(3)
        try:
            duplicate = runtime.start(*args, submit, lambda: True)
            assert len(calls) == 1
            assert first.result(timeout=3).run_id == duplicate.run_id
        finally:
            release.set()
        for job in submitted:
            job.result(timeout=5)
    assert runtime.latest(folder).status == "completed"


def test_rejected_admission_does_not_run_offline_understanding(scenario, monkeypatch):
    entered = Event()
    release = Event()
    calls = []

    def hold_worker(_progress):
        entered.set()
        assert release.wait(5)

    scenario.jobs.submit(hold_worker, lane=INTERNET_SOURCING)
    assert entered.wait(3)
    scenario.jobs.submit(lambda _progress: None, lane=INTERNET_SOURCING)
    scenario.jobs.submit(lambda _progress: None, lane=INTERNET_SOURCING)

    runtime = InternetSearchLite(
        scenario.transport, scenario.store.write_json,
        offline_understanding=lambda _row, baseline: (
            calls.append(True) or _fallback_understanding(baseline)
        ),
    )
    monkeypatch.setattr(scenario.main.app.state, "internet_search", runtime)
    try:
        response = scenario.request("POST", body={"expected_revision": 3})
        assert response.status_code == 409
        assert calls == []
    finally:
        release.set()


def test_expired_queued_job_does_not_run_offline_understanding(scenario, monkeypatch):
    entered = Event()
    release = Event()
    calls = []

    def hold_worker(_progress):
        entered.set()
        assert release.wait(5)

    scenario.jobs.submit(hold_worker, lane=INTERNET_SOURCING)
    assert entered.wait(3)
    runtime = InternetSearchLite(
        scenario.transport, scenario.store.write_json,
        offline_understanding=lambda _row, baseline: (
            calls.append(True) or _fallback_understanding(baseline)
        ),
    )
    monkeypatch.setattr(scenario.main.app.state, "internet_search", runtime)
    path = scenario.start()
    scenario.jobs.queue_wait_seconds = 0
    release.set()

    run = scenario.wait(path, status="expired")

    assert run["reason"] == "JOB_QUEUE_EXPIRED"
    assert calls == []


def test_disabled_runtime_does_not_run_offline_understanding(scenario, monkeypatch):
    calls = []
    runtime = InternetSearchLite(
        scenario.transport, scenario.store.write_json,
        offline_understanding=lambda _row, baseline: (
            calls.append(True) or _fallback_understanding(baseline)
        ),
    )
    monkeypatch.setattr(scenario.main.app.state, "internet_search", runtime)
    monkeypatch.setattr(scenario.main.app.state, "internet_search_enabled", False)

    response = scenario.request("POST", body={"expected_revision": 3})

    assert response.status_code == 404
    assert calls == []


def test_disabled_execution_gate_skips_understanding_for_admitted_job(scenario):
    calls = []
    runtime = InternetSearchLite(
        scenario.transport, scenario.store.write_json,
        offline_understanding=lambda _row, baseline: (
            calls.append(True) or _fallback_understanding(baseline)
        ),
    )

    def run_inline(function, **_options):
        function(lambda *_args, **_kwargs: None)

    runtime.start(
        runtime.folder("buyer-id", scenario.workspace.root, "row-1"),
        scenario.row, 3, "buyer-id", scenario.main.sourcing_service,
        run_inline, lambda: False,
    )

    assert calls == []
    assert scenario.transport.queries == []


def test_understanding_error_falls_back_to_deterministic_queries(scenario, monkeypatch):
    def fail_understanding(_row, _baseline):
        raise RuntimeError("offline stub failure")

    runtime = InternetSearchLite(
        scenario.transport, scenario.store.write_json,
        offline_understanding=fail_understanding,
    )
    monkeypatch.setattr(scenario.main.app.state, "internet_search", runtime)

    path = scenario.start()
    run = scenario.wait(path, status="completed")

    assert run["cards"]
    assert scenario.transport.queries == [scenario.row["name"]]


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
