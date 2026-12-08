from __future__ import annotations

import socket
import time
from pathlib import Path
from threading import Event, local

import pytest

from averon_import.services.auth import CurrentUser, Role, get_current_user
from averon_import.services.jobs import INTERNET_SOURCING, SOURCING, JobCoordinator
from averon_import.services.manual_tenders.price_export import TenderPriceResolver
from averon_import.services.sourcing.internet_search import InternetSearchLite, WebRun
from averon_import.services.sourcing.web_content import WebCard
from averon_import.services.workspace import WorkspaceService
from test_auth_roles import _asgi_request


FIXTURES = Path(__file__).parent / "data" / "internet_search"
COMPENSATOR = "https://supplier.example/compensator"
UNPRICED = "https://catalog.example/compensator"
PUMP = "https://catalog.example/pump"
NAME = "Фазовый компенсатор FQ-17"


class FixtureTransport:
    def __init__(self):
        self.xml = (FIXTURES / "search.xml").read_bytes()
        self.queries = []
        self.visits = []
        self.fail_page = None
        self.entered_failure = Event()
        self.release_failure = Event()

    def search_xml(self, public_name):
        self.queries.append(public_name)
        return self.xml

    def page_html(self, url):
        self.visits.append(url)
        if url == self.fail_page:
            self.entered_failure.set()
            assert self.release_failure.wait(5)
            raise OSError("fixture failure")
        pages = {COMPENSATOR: "compensator.html", UNPRICED: "compensator-unpriced.html", PUMP: "pump.html"}
        return (FIXTURES / pages[url]).read_bytes()


class Scenario:
    def __init__(self, main, workspace, store, transport, jobs, monkeypatch):
        self.main = main
        self.workspace = workspace
        self.store = store
        self.transport = transport
        self.jobs = jobs
        self.monkeypatch = monkeypatch
        self.path = f"/api/documents/{workspace.document_id}/sourcing/internet/row-1"
        self.row = {"id": "row-1", "name": NAME, "code": "FQ-17", "row_type": "item"}
        self.user = CurrentUser("buyer", Role.USER, "buyer-id")
        self.save_result()

    def save_result(self, *, revision=3):
        self.store.write_json(self.workspace.result_path, {"revision": revision, "rows": [self.row]})

    def request(self, method, path=None, *, body=None, user=None):
        auth = self.main.app.dependency_overrides
        auth[get_current_user] = lambda: user or self.user
        try:
            return _asgi_request(self.main.app, method, path or self.path, json=body)
        finally:
            del auth[get_current_user]

    def start(self):
        response = self.request("POST", body={"expected_revision": 3})
        assert response.status_code == 202, response.content
        return self.path + "/" + response.json()["run_id"]

    def wait(self, path, *, status=None):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            response = self.request("GET", path)
            assert response.status_code == 200, response.content
            run = response.json()["run"]
            if run["status"] not in {"queued", "running"}:
                if status is not None:
                    assert run["status"] == status, run
                return run
            time.sleep(0.01)
        pytest.fail("Internet job did not finish")

    def selection(self, path, card, *, user=None, variant=None):
        return self.request("PUT", path + "/selection", user=user, body={
            "card_id": card["card_id"], "variant_id": card["variant_id"] if variant is None else variant,
            "card_version": card["card_version"],
        })

    def restart(self):
        self.monkeypatch.setattr(self.main.app.state, "internet_search", InternetSearchLite(
            self.transport, self.store.write_json,
        ))


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    from averon_import import main

    attempts = []

    def forbid_network(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("Package 1 made a network call")

    # asyncio uses a private loopback socket pair on Windows.
    socketpair = socket.socketpair
    connect = socket.socket.connect
    guard = local()

    def self_pipe(*args, **kwargs):
        guard.creating_self_pipe = True
        try:
            return socketpair(*args, **kwargs)
        finally:
            guard.creating_self_pipe = False

    def guarded_connect(sock, address):
        if getattr(guard, "creating_self_pipe", False) and address[0] in {"127.0.0.1", "::1"}:
            return connect(sock, address)
        return forbid_network(sock, address)

    monkeypatch.setattr(socket, "socketpair", self_pipe)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    for name in ("connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", forbid_network)

    store = WorkspaceService(tmp_path / "workspace")
    source_pdf = tmp_path / "fixture.pdf"
    source_pdf.write_bytes(b"%PDF-1.4 fixture")
    workspace = store.create(source_pdf, {})
    jobs = JobCoordinator()
    transport = FixtureTransport()
    monkeypatch.setattr(main, "workspace_service", store)
    monkeypatch.setattr(main, "job_service", jobs)
    monkeypatch.setattr(main.app.state, "internet_search_enabled", True)
    monkeypatch.setattr(main.app.state, "internet_search", InternetSearchLite(transport, store.write_json))
    case = Scenario(main, workspace, store, transport, jobs, monkeypatch)
    yield case
    transport.release_failure.set()
    jobs.executor.shutdown()
    assert attempts == []


def test_real_routes_extract_prove_and_save_offline(scenario):
    rendered_index = scenario.request("GET", "/")
    assert b'id="internet-sourcing-actions"' in rendered_index.content
    original = scenario.workspace.result_path.read_bytes()
    path = scenario.start()
    run = scenario.wait(path, status="completed")
    first, second = run["cards"]
    assert scenario.transport.queries == [NAME]
    assert scenario.transport.visits == [COMPENSATOR, UNPRICED]
    assert first["url"] == COMPENSATOR and first["article"] == "FQ-17"
    assert first["seller"] == "Лабораторные системы"
    assert first["price"] == {"amount": "1250.40", "currency": "RUB", "unit": "комплект"}
    assert first["attributes"] == {"Когерентность фронта": "0,92", "Импульсная синхронизация": "false"}
    assert first["evidence"]["price"]["locator"].endswith("offers[1].price")
    assert second["url"] == UNPRICED and second["article"] == "FQ-17"
    assert second["attributes"] == {"Геометрия волновода": "Трапециевидная"}
    assert second["price"] is None
    assert second["evidence"]["price"]["value"] == "2590" and "unitText" not in second["evidence"]

    # A browsable card without a price can be selected. The repeat is idempotent.
    first_save = scenario.selection(path, second)
    assert first_save.status_code == 200
    chosen = first_save.json()["run"]["selection"]
    assert chosen["card_id"] == second["card_id"] and chosen["variant_id"] == second["variant_id"]
    assert scenario.selection(path, second).json()["run"]["selection"] == chosen
    assert scenario.request("GET").json()["run"]["selection"] == chosen
    assert scenario.workspace.result_path.read_bytes() == original

    scenario.restart()
    restored = scenario.request("GET", path).json()["run"]
    assert restored["cards"] == run["cards"] and restored["selection"] == chosen
    assert scenario.transport.queries == [NAME]


def test_selection_rejects_other_user_variant_and_stale_saved_source(scenario):
    path = scenario.start()
    first, _ = scenario.wait(path)["cards"]
    other = CurrentUser("other", Role.USER, "other-id")
    assert scenario.request("GET", path, user=other).status_code == 404
    assert scenario.selection(path, first, user=other).status_code == 404
    assert scenario.selection(path, first, variant="FQ-18").status_code == 404
    assert scenario.selection(path, {**first, "card_id": "0" * 64}).status_code == 404
    scenario.save_result(revision=4)
    assert scenario.request("GET", path).json()["current"] is False
    assert scenario.selection(path, first).status_code == 409
    assert scenario.request("POST", body={"expected_revision": 3}).status_code == 409
    scenario.row["name"] += " (изменено)"
    scenario.save_result()
    assert scenario.selection(path, first).status_code == 409


@pytest.mark.parametrize(("xml", "status"), [
    (b"<yandexsearch><response><results><grouping/></results></response></yandexsearch>", "empty"),
    (b"<yandexsearch><response>", "failed"),
    (b"<yandexsearch><response/></yandexsearch>", "failed"),
    (b"<yandexsearch><response><results><grouping><group><doc/></group></grouping></results></response></yandexsearch>", "failed"),
])
def test_distinguishes_empty_from_broken_xml(scenario, xml, status):
    scenario.transport.xml = xml
    assert scenario.wait(scenario.start(), status=status)["cards"] == []
    assert scenario.transport.visits == []


def test_published_card_survives_page_failure_and_catalog_lane_runs(scenario):
    scenario.transport.fail_page = UNPRICED
    path = scenario.start()
    assert scenario.transport.entered_failure.wait(3)
    snapshot = scenario.request("GET", path).json()["run"]
    assert snapshot["status"] == "running" and len(snapshot["cards"]) == 1
    assert scenario.start() == path
    catalog_ready = Event()
    scenario.jobs.submit(lambda _progress: catalog_ready.set(), lane=SOURCING)
    assert catalog_ready.wait(2)
    assert any(job.lane == INTERNET_SOURCING for job in scenario.jobs.jobs.values())
    scenario.transport.release_failure.set()
    partial = scenario.wait(path, status="partial")
    assert partial["cards"] == snapshot["cards"]
    assert scenario.selection(path, partial["cards"][0]).status_code == 200


def test_running_progress_snapshot_keeps_cards_and_selection_after_recovery(scenario):
    scenario.transport.fail_page = UNPRICED
    path = scenario.start()
    assert scenario.transport.entered_failure.wait(3)
    snapshot = scenario.request("GET", path).json()["run"]
    assert snapshot["status"] == "running" and len(snapshot["cards"]) == 1
    assert snapshot["page_http_attempts"] >= 1
    chosen_card = snapshot["cards"][0]
    selected = scenario.selection(path, chosen_card)
    assert selected.status_code == 200
    saved_selection = selected.json()["run"]["selection"]

    scenario.restart()
    interrupted = scenario.request("GET", path).json()["run"]
    assert interrupted["status"] == "interrupted"
    assert interrupted["cards"] == snapshot["cards"]
    assert interrupted["selection"] == saved_selection

    scenario.transport.release_failure.set()
    scenario.jobs.executor.shutdown(wait=True)
    recovered = scenario.request("GET", path).json()["run"]
    assert recovered["status"] == "interrupted"
    assert recovered["cards"] == snapshot["cards"]
    assert recovered["selection"] == saved_selection


def test_no_match_is_completed_with_insufficient_candidates_reason(scenario):
    scenario.row["required_attributes"] = {"Напор": "999 м"}
    scenario.save_result()
    path = scenario.start()
    run = scenario.wait(path, status="completed")
    assert run["cards"] and all(card["match"] != "MATCH" for card in run["cards"])
    assert run["status"] == "completed"
    assert run["reason"] == "insufficient_candidates"
    assert run["qualified_candidates"] == 0


def test_interrupted_snapshot_keeps_card_and_choice_without_resuming(scenario):
    path = scenario.start()
    run = scenario.wait(path, status="completed")
    assert scenario.selection(path, run["cards"][0]).status_code == 200
    folder = scenario.main.app.state.internet_search.folder("buyer-id", scenario.workspace.root, "row-1")
    snapshot_path = folder / (run["run_id"] + ".json")
    saved = WebRun.model_validate_json(snapshot_path.read_bytes())
    scenario.store.write_json(snapshot_path, saved.model_copy(update={"status": "running"}).model_dump(mode="json"))
    scenario.restart()
    after = scenario.request("GET", path).json()["run"]
    assert after["status"] == "interrupted" and after["cards"] == run["cards"]
    assert after["selection"]["card_id"] == run["cards"][0]["card_id"]
    assert scenario.transport.queries == [NAME]


def test_disabled_and_missing_runtime_block_routes_and_ui(scenario, monkeypatch):
    path = scenario.start()
    first = scenario.wait(path)["cards"][0]
    monkeypatch.setattr(scenario.main.app.state, "internet_search_enabled", False)
    assert b'id="internet-sourcing-actions"' not in scenario.request("GET", "/").content
    assert scenario.request("GET", path).status_code == 404
    assert scenario.request("POST", body={"expected_revision": 3}).status_code == 404
    assert scenario.selection(path, first).status_code == 404
    monkeypatch.setattr(scenario.main.app.state, "internet_search_enabled", True)
    monkeypatch.setattr(scenario.main.app.state, "internet_search", None)
    assert scenario.request("POST", body={"expected_revision": 3}).status_code == 404
    assert scenario.transport.queries == [NAME]


def test_web_choice_is_absent_from_catalog_and_financial_exports(scenario, monkeypatch):
    service = scenario.main.sourcing_service

    def forbid_commercial(*_args, **_kwargs):
        pytest.fail("Web sourcing entered automatic commercial selection")

    monkeypatch.setattr(service, "select_provider_commercial_winner", forbid_commercial)
    path = scenario.start()
    first = scenario.wait(path)["cards"][0]
    assert scenario.selection(path, first).status_code == 200
    projection = WebCard.model_validate(first).offer()
    assert projection.price is None and projection.price_unit == "" and projection.currency == ""
    rejected = scenario.request("POST", "/api/sourcing/search", body={
        "row": scenario.row, "provider": "internet", "providers": ["internet"], "source_mode": "provider_only",
    })
    assert rejected.status_code == 400
    resolver = TenderPriceResolver()
    canonical = {
        "recommended_offer": projection.model_dump(mode="json"),
        "recommended_match": {"offer_id": projection.offer_id, "decision": "MATCH"},
        "provider_source": {"provider": "internet"},
        "price_provenance": {"source": "internet", "source_item_id": projection.source_item_id},
    }
    decision = resolver.resolve({}, canonical, {"source_mode": "provider_only"}, include_historical_prices=False)
    assert decision.reason_code == "PRICE_INVALID"
    # Injecting a price as if the projection supplied it still cannot grant export authority.
    canonical["recommended_offer"].update(price="1250.40", price_unit="комплект", currency="RUB")
    decision = resolver.resolve({}, canonical, {"source_mode": "provider_only"}, include_historical_prices=False)
    assert decision.reason_code == "PRICE_BASIS_UNPROVEN"


def test_internet_sourcing_browser(scenario, tmp_path):
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable")
    path = scenario.start()
    current = scenario.wait(path, status="completed")
    saved = scenario.selection(path, current["cards"][1])
    assert saved.status_code == 200
    fixture = tmp_path / "browser.json"
    fixture.write_text(json.dumps({
        "html": scenario.request("GET", "/").text,
        "row": scenario.row,
        "documentId": scenario.workspace.document_id,
        "url": scenario.path,
        "current": {"run": current, "current": True},
        "saved": saved.json(),
    }, ensure_ascii=False), encoding="utf-8")
    script = Path(__file__).parent / "js" / "internet_sourcing_browser.cjs"
    result = subprocess.run(
        [node, str(script), str(fixture)], capture_output=True, encoding="utf-8", timeout=40,
    )
    if result.stdout.startswith("SKIP:"):
        pytest.skip(result.stdout.strip())
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert "PASS: real sourcing modal" in result.stdout



def test_html_product_block_preserves_arbitrary_characteristics_for_second_category(scenario):
    scenario.row.update(name="Насос НЦ-4", code="НЦ-4")
    scenario.save_result()
    scenario.transport.xml = scenario.transport.xml.replace(
        COMPENSATOR.encode(), PUMP.encode(),
    ).replace(UNPRICED.encode(), PUMP.encode())
    card, = scenario.wait(scenario.start(), status="completed")["cards"]
    assert scenario.transport.queries == ["Насос НЦ-4"]
    assert scenario.transport.visits == [PUMP]
    assert card["article"] == "НЦ-4"
    assert card["attributes"] == {"Межосевое расстояние": "110 мм"}
    assert card["price"] is None
