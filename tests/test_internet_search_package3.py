from __future__ import annotations

import json
import threading
import time

from averon_import.services.jobs import INTERNET_SOURCING
from averon_import.services.sourcing.internet_search import InternetSearchLite

from test_internet_search_lite import scenario
from test_internet_search_review import json_page, offer, product


def _search_xml(urls):
    groups = "".join(f"<group><doc><url>{url}</url></doc></group>" for url in urls)
    return ("<yandexsearch><response><results><grouping>" + groups
            + "</grouping></results></response></yandexsearch>").encode()


def test_disable_before_queued_job_starts_skips_understanding_and_all_transport(scenario):
    enabled = [True]
    understanding_calls = []
    runtime = InternetSearchLite(
        scenario.transport,
        scenario.store.write_json,
        offline_understanding=lambda *_args: understanding_calls.append(True),
        execution_enabled=lambda: enabled[0],
    )
    scenario.monkeypatch.setattr(scenario.main.app.state, "internet_search", runtime)
    scenario.monkeypatch.setattr(scenario.main.app.state, "internet_search_enabled", True)

    blocker_started = threading.Event()
    release_blocker = threading.Event()

    def block_lane(_progress):
        blocker_started.set()
        assert release_blocker.wait(3)

    scenario.jobs.submit(block_lane, lane=INTERNET_SOURCING)
    assert blocker_started.wait(2)
    run_path = scenario.start()
    enabled[0] = False
    release_blocker.set()

    run = scenario.wait(run_path, status="failed")
    assert run["reason"] == "source_disabled"
    assert understanding_calls == []
    assert scenario.transport.queries == []
    assert scenario.transport.visits == []


def test_disable_after_search_rate_wait_cancels_without_api_send(scenario):
    enabled = [True]

    class LiveTransport:
        is_live = True

        def __init__(self):
            self.search_calls = []
            self.page_calls = []

        def search_xml(self, query, *, before_request=None, before_send=None):
            self.search_calls.append(query)
            if before_request is not None:
                before_request()
            if before_send is not None:
                before_send()
            return _search_xml([])

        def page_html(self, url, **callbacks):
            self.page_calls.append(url)
            return b""

    class Budget:
        def __init__(self):
            self.reserved = []
            self.waited = []
            self.authorized = []
            self.cancelled = []

        def reserve_attempt(self, run_id, **_limits):
            reservation_id = len(self.reserved) + 1
            self.reserved.append((run_id, reservation_id))
            return reservation_id

        def wait_for_rate_slot(self, reservation_id):
            self.waited.append(reservation_id)
            enabled[0] = False

        def authorize_attempt(self, reservation_id, **_limits):
            self.authorized.append(reservation_id)

        def cancel_attempt(self, reservation_id):
            self.cancelled.append(reservation_id)

        def record_outcome(self, *_args):
            pass

    transport = LiveTransport()
    budget = Budget()
    runtime = InternetSearchLite(
        transport,
        scenario.store.write_json,
        execution_enabled=lambda: enabled[0],
        search_budget=budget,
        daily_search_limit=2,
    )
    scenario.monkeypatch.setattr(scenario.main.app.state, "internet_search", runtime)
    scenario.monkeypatch.setattr(scenario.main.app.state, "internet_search_enabled", True)

    run = scenario.wait(scenario.start(), status="failed")
    assert run["reason"] == "source_disabled"
    assert len(budget.reserved) == 1 and budget.waited == [1]
    assert budget.authorized == [] and budget.cancelled == [1]
    assert transport.search_calls == [] and transport.page_calls == []


def test_disable_during_page_loading_keeps_completed_partial_card(scenario):
    enabled = [True]
    runtime = InternetSearchLite(
        scenario.transport,
        scenario.store.write_json,
        execution_enabled=lambda: enabled[0],
        parallel_downloads=1,
    )
    scenario.monkeypatch.setattr(scenario.main.app.state, "internet_search", runtime)
    scenario.monkeypatch.setattr(scenario.main.app.state, "internet_search_enabled", True)
    page_html = scenario.transport.page_html

    def disable_after_first_page(url):
        payload = page_html(url)
        enabled[0] = False
        return payload

    scenario.transport.page_html = disable_after_first_page
    run = scenario.wait(scenario.start(), status="partial")

    assert run["reason"] == "source_disabled"
    assert len(run["cards"]) == 1
    assert scenario.transport.visits == ["https://supplier.example/compensator"]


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
