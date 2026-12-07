from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from threading import Event

import pytest

from averon_import.services.auth import CurrentUser, Role
from averon_import.services.jobs import INTERNET_SOURCING
from averon_import.services.sourcing.internet_search import InternetSearchLite
from averon_import.services.sourcing.web_content import page_cards
from averon_import.services.workspace import WorkspaceService
from test_internet_search_lite import COMPENSATOR, NAME, Scenario, scenario


def product(**extra):
    return {"@type": "Product", "name": NAME, "sku": "FQ-17", "model": "M1", **extra}


def offer(**extra):
    return {"@type": "Offer", "seller": {"name": "Поставщик"},
            "price": "100", "priceCurrency": "RUB", "unitText": "шт.", **extra}


def json_page(*items):
    return ('<script type="application/ld+json">' + json.dumps(items, ensure_ascii=False) + "</script>").encode()


def run_with(scenario, *items):
    scenario.transport.page_html = lambda url: json_page(*items)
    scenario.transport.xml = scenario.transport.xml.replace(
        b"<group><doc><url>https://catalog.example/compensator</url></doc></group>", b"",
    )
    path = scenario.start()
    return path, scenario.wait(path, status="completed")["cards"][0]


@pytest.mark.parametrize("required", [
    {"source_text": NAME + " 220 В"},
    {"note": "Сеть 220 В"},
    {"note": "Сеть: 220 В"},
    {"source_text": NAME, "note": "Сеть 220 В"},
    {"required_attributes": {"Напряжение": "220 В"}},
    {"attributes": {"Напряжение": "220 В"}},
])
def test_review_mains_requirements_outside_public_name(scenario, required):
    scenario.row.update(required)
    scenario.save_result()
    _, card = run_with(scenario, product(additionalProperty=[
        {"name": "Напряжение", "value": "110 В"},
    ]))
    assert scenario.transport.queries[0] == NAME
    assert len(scenario.transport.queries) <= 4
    assert card["match"] == "REJECT"
    assert card["match_details"]["conflicting_attributes"] == ["voltage"]


def test_review_preserves_unknown_and_unfamiliar_requirements(scenario):
    scenario.row["required_attributes"] = {"Когерентность фронта": "0,97", "Напряжение": "220 В"}
    scenario.save_result()
    _, card = run_with(scenario, product(additionalProperty=[
        {"name": "Когерентность фронта", "value": "0,92"},
    ]))
    assert card["match"] == "REJECT"
    assert card["match_details"]["conflicting_attributes"] == ["когерентность фронта"]
    assert card["match_details"]["missing_attributes"] == ["voltage"]


def test_review_optional_html_table_end_tags():
    page = """
    <table><tr itemscope itemtype="https://schema.org/Product">
    <td><meta itemprop="name" content="Один товар"><td><meta itemprop="sku" content="A">
    <tr><td>Другой товар
    <td itemprop="offers" itemscope itemtype="https://schema.org/Offer">
    <span itemprop="seller" itemscope itemtype="https://schema.org/Organization"><span itemprop="name">Снабжение</span></span>
    <meta itemprop="price" content="990"><meta itemprop="priceCurrency" content="RUB">
    <meta itemprop="unitText" content="шт."></table>
    """
    card, = page_cards(page.encode(), COMPENSATOR)
    assert card.article == "A" and card.price is None


def test_review_same_sku_different_products_and_exact_duplicate():
    a = product(offers=offer(itemOffered={"sku": "FQ-17", "model": "M1"}))
    b = {**product(offers=offer(priceSpecification={"price": "100"})), "model": "M2"}
    cards = page_cards(json_page(a, b, a), COMPENSATOR)
    assert len(cards) == 2 and cards[0].variant_id != cards[1].variant_id


def test_review_item_offered_contradicts_product_model():
    card, = page_cards(json_page(product(offers=offer(itemOffered={"sku": "FQ-17", "model": "M2"}))), COMPENSATOR)
    assert card.price is None


@pytest.mark.parametrize("issues", [
    {"priceCurrency": "XYZ"},
    {"unitText": "нормо-импульс"},
    {"valueAddedTaxIncluded": True, "priceSpecification": {"valueAddedTaxIncluded": False}},
])
def test_review_partial_or_conflicting_commercial_facts(issues):
    card, = page_cards(json_page(product(offers={**offer(), **issues})), COMPENSATOR)
    assert card.seller and card.price is None
    if "unitText" in issues:
        assert card.terms.unit == "нормо-импульс" and not card.terms.unit_verified
    if "valueAddedTaxIncluded" in issues:
        assert card.terms.vat == "conflict"


def test_review_stale_card_version_cannot_select_new_price(scenario):
    old_path, old = run_with(scenario, product(offers=offer()))
    new_path, new = run_with(scenario, product(offers={**offer(), "price": "200"}))
    assert old_path != new_path and old["price"] != new["price"]
    assert scenario.selection(new_path, old).status_code == 409
    chosen = scenario.selection(new_path, new)
    assert chosen.status_code == 200
    assert scenario.selection(new_path, new).json() == chosen.json()


def test_review_document_lease_until_web_job_finishes(scenario):
    scenario.transport.fail_page = COMPENSATOR
    path = scenario.start()
    assert scenario.transport.entered_failure.wait(3)
    admin = CurrentUser("admin", Role.ADMIN, "admin")
    remove = f"/api/admin/documents/{scenario.workspace.document_id}"
    assert scenario.request("DELETE", remove, user=admin).status_code == 409
    scenario.transport.release_failure.set()
    scenario.wait(path)
    scenario.jobs.executor.shutdown()
    assert scenario.request("DELETE", remove, user=admin).status_code == 200
    assert scenario.request("GET", path).status_code == 404
    assert not scenario.workspace.root.exists()


def test_review_queue_expiry_reaches_web_snapshot(scenario):
    hold = Event()
    entered = Event()

    def block(_progress):
        entered.set()
        hold.wait(5)

    scenario.jobs.submit(block, lane=INTERNET_SOURCING)
    assert entered.wait(3)
    try:
        path = scenario.start()
        scenario.jobs.queue_wait_seconds = 0
    finally:
        hold.set()
    run = scenario.wait(path)
    assert run["status"] == "expired" and run["reason"] == "JOB_QUEUE_EXPIRED"
    scenario.restart()
    assert scenario.wait(path)["reason"] == "JOB_QUEUE_EXPIRED"
    assert scenario.transport.queries == []


@pytest.mark.skipif(os.name != "nt", reason="Windows path limit regression")
def test_review_post_creates_snapshot_at_path_over_max_path(scenario, tmp_path):
    base = tmp_path / ("w" * max(20, 164 - len(str(tmp_path))))
    store = WorkspaceService(base)
    source_pdf = tmp_path / "long-path.pdf"
    source_pdf.write_bytes(b"%PDF-1.4 fixture")
    workspace = store.create(source_pdf, {})
    scenario.monkeypatch.setattr(scenario.main, "workspace_service", store)
    scenario.monkeypatch.setattr(
        scenario.main.app.state, "internet_search",
        InternetSearchLite(scenario.transport, store.write_json),
    )
    case = Scenario(scenario.main, workspace, store, scenario.transport, scenario.jobs, scenario.monkeypatch)
    path = case.start()
    completed = case.wait(path, status="completed")
    assert completed["cards"]
    folder = case.main.app.state.internet_search.folder("buyer-id", workspace.root, "row-1")
    snapshot = folder / (completed["run_id"] + ".json")
    assert len(str(snapshot.with_suffix(".json.tmp")).removeprefix("\\\\?\\")) >= 287
    assert snapshot.is_file()
    chosen = case.selection(path, completed["cards"][0])
    assert chosen.status_code == 200
    case.restart()
    assert case.request("GET", path).json()["run"]["selection"] == chosen.json()["run"]["selection"]

    admin = CurrentUser("admin", Role.ADMIN, "admin")
    remove = f"/api/admin/documents/{workspace.document_id}"
    assert case.request("DELETE", remove, user=admin).status_code == 200
    assert not snapshot.exists()


def test_review_escape_html_preserves_greater_than():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is unavailable")
    source = (Path(__file__).parents[1] / "averon_import/static/app.js").read_text(encoding="utf-8")
    escape = source[source.index("function escapeHtml("):source.index("\nfunction autoHeight(")]
    result = subprocess.run([node, "-e", escape + "\nprocess.stdout.write(escapeHtml('>'));"],
                            capture_output=True, check=True, text=True)
    assert result.stdout == "&gt;"


def test_review_missing_voltage_is_not_a_contradiction(scenario):
    scenario.row["note"] = "Напряжение: 220 В"
    scenario.save_result()
    _, card = run_with(scenario, product(additionalProperty=[
        {"name": "Напряжение", "value": "не указано"},
    ]))
    assert card["match"] == "REVIEW"
    assert card["match_details"]["conflicting_attributes"] == []
    assert card["match_details"]["missing_attributes"] == ["voltage"]


def test_review_same_amount_with_opposite_vat_is_not_equivalent():
    card, = page_cards(json_page(
        product(offers=offer(valueAddedTaxIncluded=True)),
        product(offers=offer(valueAddedTaxIncluded=False)),
    ), COMPENSATOR)
    assert card.terms.amount == 100
    assert card.price is None and card.terms.vat == "conflict"
    assert {proof.value for key, proof in card.evidence.items() if key.startswith("valueAddedTaxIncluded")} == {
        "true", "false",
    }


def test_review_price_nested_in_another_product_is_not_used():
    page = """
    <div itemscope itemtype="https://schema.org/Product">
    <meta itemprop="name" content="Один товар"><meta itemprop="sku" content="A">
    <section itemprop="offers" itemscope itemtype="https://schema.org/Offer">
    <span itemprop="seller" itemscope itemtype="https://schema.org/Organization"><span itemprop="name">Снабжение</span></span>
    <meta itemprop="priceCurrency" content="RUB"><meta itemprop="unitText" content="шт.">
    <div itemprop="price"><div itemscope itemtype="https://schema.org/Product">
    <meta itemprop="name" content="Другой товар"><meta itemprop="sku" content="B">990
    </div></div></section></div>
    """
    cards = {card.article: card for card in page_cards(page.encode(), COMPENSATOR)}
    assert set(cards) == {"A", "B"} and cards["A"].price is None


def test_review_positive_table_row_keeps_its_own_offer():
    page = """
    <table><tr itemscope itemtype="https://schema.org/Product">
    <td itemprop="name">Товар A<td itemprop="sku">A
    <td itemprop="offers" itemscope itemtype="https://schema.org/Offer">
    <span itemprop="seller" itemscope itemtype="https://schema.org/Organization"><span itemprop="name">Снабжение</span></span>
    <meta itemprop="price" content="100"><meta itemprop="priceCurrency" content="RUB">
    <meta itemprop="unitText" content="шт."><tr><td>Другой товар</table>
    """
    card, = page_cards(page.encode(), COMPENSATOR)
    assert card.article == "A" and card.price is not None and card.price.amount == 100


def test_review_item_offered_contradicts_variant_characteristics():
    characteristic = {"name": "Когерентность фронта", "value": "0,92"}
    card, = page_cards(json_page(product(
        additionalProperty=[characteristic],
        offers=offer(itemOffered={
            "sku": "FQ-17", "model": "M1", "additionalProperty": [{**characteristic, "value": "0,70"}],
        }),
    )), COMPENSATOR)
    assert card.attributes[characteristic["name"]] == "0,92" and card.price is None


def test_review_false_arbitrary_requirement_matches_false_observation(scenario):
    scenario.row["required_attributes"] = {"Импульсная синхронизация": False}
    scenario.save_result()
    _, card = run_with(scenario, product(additionalProperty=[
        {"name": "Импульсная синхронизация", "value": False},
    ]))
    assert card["match"] == "MATCH"
    assert "импульсная синхронизация" in card["match_details"]["matched_attributes"]


def test_review_conflicting_vat_observations_in_one_offer():
    card, = page_cards(json_page(product(offers=offer(valueAddedTaxIncluded=[True, False]))), COMPENSATOR)
    assert card.terms.vat == "conflict" and card.price is None


def test_review_duplicate_json_keys_do_not_silently_discard_tax_conflict():
    page = json_page(product(offers=offer(valueAddedTaxIncluded=True))).replace(
        b'"valueAddedTaxIncluded": true', b'"valueAddedTaxIncluded": true, "valueAddedTaxIncluded": false',
    )
    card, = page_cards(page, COMPENSATOR)
    assert card.terms.vat == "conflict" and card.price is None
