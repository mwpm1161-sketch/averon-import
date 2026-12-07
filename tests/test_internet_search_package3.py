from __future__ import annotations

import json
import threading
import time

from test_internet_search_lite import scenario
from test_internet_search_review import json_page, offer, product


def _search_xml(urls):
    groups = "".join(f"<group><doc><url>{url}</url></doc></group>" for url in urls)
    return ("<yandexsearch><response><results><grouping>" + groups
            + "</grouping></results></response></yandexsearch>").encode()


def test_saturated_catalog_page_cannot_hide_exact_alternative_candidate(scenario):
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
            return _search_xml([catalog_url])
        if query == "Промышленный насос A17":
            return _search_xml([target_url])
        return _search_xml([])

    catalog = [
        product(
            **{"@id": f"#catalog-{index}"},
            name=f"Насос серии {index}",
            sku=f"C-{index}",
            additionalProperty=[],
            offers=offer(),
        )
        for index in range(20)
    ]

    def page_html(url):
        visits.append(url)
        if url == catalog_url:
            return json_page(*catalog)
        return json_page(product(
            **{"@id": "#pump-a17"},
            name="Промышленный насос",
            sku="A17",
            additionalProperty=[{"name": "Напор", "value": "30 м"}],
            offers=offer(),
        ))

    scenario.transport.search_xml = search_xml
    scenario.transport.page_html = page_html
    run = scenario.wait(scenario.start(), status="completed")

    assert calls == ["Промышленный насос", "Промышленный насос A17"]
    assert visits == [catalog_url, target_url]
    matches = [card for card in run["cards"] if card["url"] == target_url]
    assert len(matches) == 1 and matches[0]["match"] == "MATCH"
    assert len(run["cards"]) <= 20
    assert all(card["price"] is None for card in run["cards"])


def test_page_downloads_are_parallel_but_never_parallel_for_one_host(scenario):
    scenario.row.update({"name": "Насос", "search_synonyms": ["pump"]})
    scenario.save_result()
    urls = [
        "https://one.example/pump",
        "https://two.example/pump",
        "https://three.example/pump",
    ]
    scenario.transport.search_xml = lambda query: _search_xml(urls if query == "Насос" else [])
    barrier = threading.Barrier(3)
    lock = threading.Lock()
    active = 0
    maximum = 0

    def page_html(url):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        try:
            barrier.wait(timeout=2)
            return json_page(product(
                **{"@id": url}, name="Насос", sku=url.split("/")[2], offers=offer(),
            ))
        finally:
            with lock:
                active -= 1

    scenario.transport.page_html = page_html
    scenario.wait(scenario.start())
    assert maximum == 3

    same_host_urls = [f"https://supplier.example/item-{index}" for index in range(3)]
    scenario.transport.search_xml = lambda query: _search_xml(same_host_urls if query == "Насос" else [])
    entered = threading.Event()
    release = threading.Event()
    active = 0
    maximum = 0

    def serialized_page_html(url):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
            entered.set()
        try:
            release.wait(timeout=2)
            return json_page(product(
                **{"@id": url}, name="Насос", sku=url.rsplit("-", 1)[-1], offers=offer(),
            ))
        finally:
            with lock:
                active -= 1

    scenario.transport.page_html = serialized_page_html
    release_thread = threading.Thread(target=lambda: (entered.wait(2), time.sleep(0.05), release.set()))
    release_thread.start()
    scenario.wait(scenario.start())
    release_thread.join(timeout=1)
    assert maximum == 1
