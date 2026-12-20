import hashlib
import asyncio
import base64
from datetime import datetime
import json
from decimal import Decimal
from types import SimpleNamespace

import pytest
from openpyxl import Workbook, load_workbook

from averon_import.services.manual_tenders.automatic import AutomaticHistoryPolicy, select_history_prices
from averon_import.services.manual_tenders.parser import TenderWorkbookParser, parse_unit_basis
from averon_import.services.manual_tenders.web import search_web_rows
from averon_import.services.sourcing.web_search import YandexWebSearch, WebSearchError, extract_cards, public_url, search_query
from averon_import.services.sourcing.product_understanding import build_fallback_intent
from test_manual_tender_xlsx import (
    _api_request, _auth_headers, _confirm_ivy_history_tender, _post_tender_sourcing, _wait_tender_job, tender_api,
)
from test_one_c_history_sourcing import _event, _provider
from test_one_c_history_import import _import_preview, _make_service, _operation_import_headers, _xlsx_bytes


def purchase(number, price, name="Бетон В15", unit="т", **kwargs):
    code = str(kwargs.pop("code", number))
    return _event(f"code:{code}", item_code=code, row=number, name=name, unit=unit,
                  price=str(price), reported=str(price), amount=str(price * 2), **kwargs)


def source(**kwargs):
    row = dict(name="Бетон 15В", model="", article="", manufacturer="", raw_unit="т",
               source_row_id="a"*32, excel_row=2, quantity_trusted=True, quantity="2")
    row.update(kwargs)
    row["unit_basis"] = parse_unit_basis(row["raw_unit"])
    return row


def test_all_purchases_before_limit_and_source_row_preservation(tmp_path):
    repo, _ = _provider(tmp_path, [
        *[purchase(i, 100 - i, "Бетон B15 П3 W6") for i in range(2, 28)],
        purchase(28, 1, "Бетон В150"), purchase(29, 1, "Бетон В15.5"),
        purchase(30, 2, "Бетон В15", "м³"), purchase(31, 1, "Добавка для бетона В15"),
        purchase(32, 1, "Бетон В15", currency="USD"), purchase(33, 1, "Бетон В15 В25"),
        purchase(34, 1, "Бетон В15", document_type="Возврат товаров поставщику"),
    ])
    snapshot = repo.read_catalog_snapshot()
    rows = [source(), source(source_row_id="b"*32, excel_row=3, raw_unit="кг"),
            source(excel_row=4, raw_unit="м³"), source(name="Бетон"), source(name="Бетон В15 W8")]
    results = select_history_prices(rows, snapshot, AutomaticHistoryPolicy(unit="т"), lambda *_: None)
    assert [r.excel_row for r in results] == [2, 3, 4, 2, 2]
    assert [o.price for o in results[0].options] == [73, 74, 75]
    assert results[1].source_unit_price == Decimal("0.073")
    assert [r.reason_code for r in results[2:]] == ["UNIT_MISMATCH", "INSUFFICIENT_IDENTITY", "NO_MATCH"]
    expensive = select_history_prices(rows[:1], snapshot, AutomaticHistoryPolicy(count=1, order="expensive"), lambda *_: None)
    assert expensive[0].options[0].price == 98


def test_automatic_end_to_end(tender_api, tmp_path, monkeypatch):
    main, repository = tender_api
    workspace = _confirm_ivy_history_tender(main, repository, tmp_path, source_name="Бетон 15В", source_unit="т")
    repo, _ = _provider(tmp_path, [
        purchase(2, 1, code=1, counterparty="А", when="2025-01-01"),
        purchase(3, 700, code=1, counterparty="А"),
        purchase(4, 500, code=1, counterparty="=1+1"),
        purchase(5, 600, "Бетон B15 П3"),
    ])
    monkeypatch.setattr(main, "one_c_history_repository", repo)
    tender_id = workspace["tender_id"]
    request = dict(source_row_ids=[workspace["rows"][0]["source_row_id"]], source_mode="one_c_only",
                   automatic={"count": 3, "unit": "т"})
    assert _post_tender_sourcing(main, tender_id, {**request, "source_mode": "provider_only"}).status_code == 400
    assert _post_tender_sourcing(main, tender_id, {**request, "automatic": {"count": 10}}).status_code == 422
    job = _post_tender_sourcing(main, tender_id, request).json()
    result = _wait_tender_job(main, job["id"], timeout=10)
    assert result["status"] == "completed", main.job_service.jobs[job["id"]].traceback
    artifact = result["result"]["artifact"]
    runs_path = f"/api/manual-tenders/{tender_id}/runs"
    listed = _api_request(main.app, "GET", runs_path, headers=_auth_headers()).json()["runs"][0]
    saved = _api_request(main.app, "GET", f"{runs_path}/{listed['run_id']}", headers=_auth_headers()).json()
    assert listed["summary"]["automatic"]["count"] == saved["rows"][0]["count"] == 3
    assert saved["summary"]["export_id"] == artifact["export_id"]
    directory = repository.workspace_root / tender_id
    assert hashlib.sha256((directory / "source.xlsx").read_bytes()).hexdigest() == workspace["source_sha256"]
    book = load_workbook(directory / "exports" / (artifact["export_id"] + ".xlsx"))
    sheet = book[workspace["sheet_name"]]
    assert sheet["B2"].value == "Бетон 15В"
    assert [sheet[key].value for key in ("K2", "O2", "S2")] == [500, 600, 700]
    assert sheet["J2"].data_type == "s" and sheet["J2"].value == "=1+1"
    assert sheet["L2"].value == "=ROUND(D2*K2,2)"
    assert "2026-08-01" in sheet["K2"].comment.text
    book.close()


def doc(title="Бетон В15", url="https://example.org/b15", text="Цена 5 000 ₽/т"):
    return {"DocumentTitle": title, "FullUrl": url, "info_context": text}


def test_internet_card_provenance_and_ambiguity():
    cards = extract_cards([doc(), doc(), doc("Бетон В25", "https://example.org/b25"), doc(url="javascript:alert(1)")], source())
    assert len(cards) == 1 and Decimal(cards[0]["price_hint"]) == 5000
    for text in ("от 200 ₽/т", "99 руб/м³", "400 ₽/т или 440 ₽/т", "цена по запросу"):
        assert not extract_cards([doc(text=text)], source())[0]["price_hint"]
    assert not public_url("https://example.org@bad.org")
    assert not public_url("http://127.0.0.1/")
    assert not public_url("https://localhost/")


def test_web_error_does_not_drop_later_rows():
    calls = []
    def search(query):
        calls.append(query)
        if "доска" in query:
            raise WebSearchError("unavailable")
        return [doc()]
    rows = [source(), source(name="Доска"), source(), source()]
    result, summary = search_web_rows(rows, SimpleNamespace(search=search), "", lambda *_: None)
    assert len(result) == 4 and len(calls) == 2 and summary["positions_review"] == 3
    assert result[1]["error"] == "unavailable"


def test_web_select_export(tender_api, tmp_path, monkeypatch):
    main, repo = tender_api
    workspace = _confirm_ivy_history_tender(main, repo, tmp_path, source_name="Бетон В15", source_unit="т")
    tender_id = workspace["tender_id"]
    row_id = workspace["rows"][0]["source_row_id"]
    monkeypatch.setattr(main, "_web_search_client", lambda: SimpleNamespace(search=lambda query: [doc()]))
    response = _post_tender_sourcing(main, tender_id, dict(source_row_ids=[row_id], source_mode="web_search"))
    search = _wait_tender_job(main, response.json()["id"])
    run_id = search["result"]["run_id"]
    saved = _api_request(main.app, "GET", f"/api/manual-tenders/{tender_id}/runs/{run_id}", headers=_auth_headers()).json()
    assert saved["source_mode"] == "web_search" and saved["rows"][0]["source_row_id"] == row_id
    assert saved["rows"][0]["cards"][0]["url"] == doc()["FullUrl"]
    path = f"/api/manual-tenders/{tender_id}/runs/{run_id}/export"
    def export(index):
        return _api_request(main.app, "POST", path, headers={**_auth_headers(), "Content-Type":"application/json"},
            body=json.dumps({"web_choices": {row_id: {"index": index, "confirmed_price": "5000"}}, "allow_partial": True}).encode())
    assert export(4).status_code == 400
    job = export(0).json()
    result = _wait_tender_job(main, job["id"], timeout=10)
    assert result["status"] == "completed", main.job_service.jobs[job["id"]].traceback
    book = load_workbook(repo.workspace_root / tender_id / "exports" / (result["result"]["export_id"] + ".xlsx"))
    sheet = book[workspace["sheet_name"]]
    assert sheet["J2"].value == doc()["FullUrl"] and sheet["K2"].value == 5000
    book.close()


def test_total_is_a_brand_and_not_a_subtotal(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.append(["Наименование материала", "Производитель", "Ед. измерения", "Кол-во"])
    sheet.append(["Масло 5W30", "TOTAL", "л", 5])
    sheet.append(["Итого по разделу", "", "", 5])
    path = tmp_path / "input.xlsx"
    book.save(path)
    assert [row["row_type"] for row in TenderWorkbookParser().parse(path)["rows"]] == ["item", "total"]


def test_long_position_dimensions_article_and_repeated_physical_rows(tmp_path):
    head = "Кабель силовой ВВГнг(А)-LS " + "для стационарной прокладки в помещениях и на открытом воздухе " * 18
    source_name = head + "5 х 2,5 мм² IP54"
    target_name = head + "5×2.5 мм2 IP 54"
    repo, _ = _provider(tmp_path, [
        purchase(2, 1, head + "5×25 мм2 IP54", "м", article="КБ-05"),
        purchase(3, 2, head + "5×2,5 мм2 IP55", "м", article="КБ-05"),
        purchase(4, 3, target_name, "м", article="КБ-050"),
        purchase(5, 4, target_name, "м", article="КБ-05"),
        purchase(6, 5, target_name, "м", article="КБ-05", characteristic="IP55"),
    ])
    rows = [source(name=source_name, article="КБ-05", raw_unit="м", excel_row=i, source_row_id=f"{i:032x}")
            for i in range(2, 502)]
    decisions = select_history_prices(rows, repo.read_catalog_snapshot(), AutomaticHistoryPolicy(), lambda *_: None)
    assert [d.source_row_id for d in decisions] == [r["source_row_id"] for r in rows]
    assert all([o.price for o in d.options] == [4] for d in decisions)
    query = search_query(rows[0], "Ростов-на-Дону")
    assert len(query) <= 400 and all(term in query for term in ("5x2.5", "ip54", "КБ-05"))
    cards = extract_cards([
        doc(target_name + " КБ-050", "https://example.org/1"),
        doc(target_name + " КБ-05", "https://example.org/2", "6 ₽/м"),
        doc(head + "5х2,5 мм² IP55 КБ-05", "https://example.org/3"),
    ], rows[0])
    assert [card["url"] for card in cards] == ["https://example.org/2"]


def test_reversed_grade_is_not_voltage_and_no_unrequested_characteristic(tmp_path):
    assert "voltage" not in build_fallback_intent({"name":"Бетон 15В", "unit":"т"}).required_attributes
    assert build_fallback_intent({"name":"Адаптер 15В", "unit":"шт"}).required_attributes["voltage"] == 15
    repo, _ = _provider(tmp_path, [
        purchase(2, 1, "Бетон В15", characteristic="В20"),
        purchase(3, 2, "Бетон В15 W4"),
        purchase(4, 3, "Бетон В15 W6"),
        purchase(5, 4, "Клапан фланцевый DN 50 PN16", "шт", characteristic="DN80"),
    ])
    rows = [source(model="W6"), source(name="Бетон В15 В20"),
            source(name="Клапан фланцевый ДУ50 PN16", raw_unit="шт")]
    results = select_history_prices(rows, repo.read_catalog_snapshot(), AutomaticHistoryPolicy(), lambda *_: None)
    assert [[o.price for o in d.options] for d in results] == [[3], [], []]


def test_ambiguous_search_snippet_has_no_price():
    cards = extract_cards([doc(text="Бетон В25 и В15, 7000 руб/т")], source())
    assert cards[0]["check"] and not cards[0]["price_hint"]


def test_equivalent_voltages_in_search():
    cards = extract_cards([doc("Шкаф 400 В IP54", text="Цена 5000 руб/шт")],
                          source(name="Шкаф 0,4 кВ IP54", raw_unit="шт"))
    assert len(cards) == 1 and not cards[0]["check"]


def test_part_number_embedded_in_a_long_name_and_range_price():
    name = "Насос циркуляционный с мокрым ротором для контура отопления XPS-32/4-180"
    cards = extract_cards([
        doc("Насос циркуляционный", text="Недорогой XPS-32/6-180, 4000 ₽/шт"),
        doc(name, "https://example.org/correct", "Цена 5000 руб/шт"),
        doc(name, "https://example.org/range", "Цена 4400 – 6200 ₽/шт"),
    ], source(name=name, raw_unit="шт"))
    assert [card["url"] for card in cards] == ["https://example.org/correct", "https://example.org/range"]
    assert Decimal(cards[0]["price_hint"]) == 5000 and not cards[1]["price_hint"]


@pytest.mark.parametrize("requested,wrong", [
    ("Насос XPS-32/4-180", "Насос XPS-32/4-1800"),
    ("Бетон 15В", "Купить бетон В25 в Москве"),
    ("Кабель ВВГнг(А)-LS 3х2,5", "Кабель ВВГнг(А)-FRLS 3×2.5"),
    ("Светильник IP65 24 В", "Светильник IP65 220 В"),
    ("Труба SDR 11", "Труба SDR 17"),
    ("Клапан ДУ 50 РУ 16", "Клапан DN50 PN10"),
    ("Бетон В15 W6 F200", "Бетон B15 W6 F100"),
])
def test_wrong_grade_or_rating_excluded_from_web(requested, wrong):
    cards = extract_cards([doc(wrong), doc(requested, "https://example.org/correct")], source(name=requested))
    assert [card["url"] for card in cards] == ["https://example.org/correct"]


def test_shared_web_job_is_owner_bound_and_exports_literal_text(tender_api, monkeypatch):
    from io import BytesIO
    main, _ = tender_api
    monkeypatch.setattr(main, "_web_search_client", lambda: SimpleNamespace(search=lambda query: [doc()]))
    def post(path, payload, owner="tender-user"):
        return _api_request(main.app, "POST", path, headers={**_auth_headers(owner), "Content-Type":"application/json"},
                            body=json.dumps(payload).encode())
    result = post("/api/sourcing/web", {"rows": [{"name": "Бетон В15", "raw_unit": "т", "quantity": "=2+3"}]})
    job = _wait_tender_job(main, result.json()["id"])
    path = "/api/sourcing/web/" + job["id"] + "/export"
    choices = {"1": {"index": 0}}
    assert post(path, choices, "another-user").status_code == 404
    book = load_workbook(BytesIO(post(path, choices).content))
    assert book.active["E2"].data_type == "s" and book.active["H2"].value == doc()["FullUrl"]
    assert book.active["I2"].value is None
    book.close()


def test_real_import_multiple_suppliers_and_wrong_unit_before_display_limit(tmp_path):
    service = _make_service(tmp_path / "import")
    headers = [*_operation_import_headers(), "Валюта"]
    rows = [
        [f"ITEM-{i}", "Бетон товарный B15", unit, 2, price, price * 2, datetime(2025, 6, 12),
         "Поступление товаров и услуг", f"Поступление товаров и услуг №{i}", f"Поставщик {i}", "B-15", "RUB"]
        for i, (unit, price) in enumerate([("м3", 1), ("м3", 2), ("м3", 3), ("т", 9400), ("тонна", 8300)])
    ]
    payload = _xlsx_bytes(tmp_path / "purchases.xlsx", headers=headers, rows=rows)
    asyncio.run(_import_preview(service, payload))
    snapshot = service.repository.read_catalog_snapshot()
    assert sum(len(item.events) for item in snapshot.items) == len(rows)
    result = select_history_prices([source()], snapshot, AutomaticHistoryPolicy(), lambda *_: None)
    assert [option.price for option in result[0].options] == [8300, 9400]
    from averon_import.services.sourcing.providers.one_c_history import OneCHistoryProvider
    intent = build_fallback_intent({"name":"Бетон 15В", "article":"B-15", "unit":"т"})
    lookup = OneCHistoryProvider(service.repository).lookup(intent, limit=1)
    assert lookup.candidates[0].price in {8300, 9400}
    assert lookup.selected_offer is None  # The limit never proves uniqueness.


def test_smart_snippet_transport(monkeypatch):
    calls = []
    docs = [doc()]
    payload = json.dumps({"rawData":base64.b64encode(json.dumps({"docs":docs}).encode()).decode()}).encode()
    class Connection:
        def __init__(self, host, timeout):
            assert host == "searchapi.api.cloud.yandex.net" and timeout > 0
        def request(self, method, path, body, headers):
            assert method == "POST" and path == "/v2/web/search"
            assert headers["Authorization"] == "Api-Key test-key"
            calls.append(json.loads(body))
        def getresponse(self):
            return SimpleNamespace(status=200, read=lambda limit: payload[:limit])
        def close(self):
            pass
    monkeypatch.setattr("http.client.HTTPSConnection", Connection)
    client = YandexWebSearch("folder", "test-key")
    assert client.search("бетон В15") == docs
    assert calls[0]["metadata"]["fields"]["x-genesis-info-context"] == "on"
    assert calls[0]["query"]["fixTypoMode"] == "FIX_TYPO_MODE_OFF"
    assert "test-key" not in json.dumps(calls)
    payload = b'{"rawData":"invalid!"}'
    with pytest.raises(WebSearchError, match="invalid"):
        client.search("бетон")
