"""Internet candidates are review evidence only. Keep the chosen origin on export."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from io import BytesIO
import json
import time

from openpyxl import Workbook
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from averon_import.services.sourcing.web_search import (
    WebSearchError, YandexWebSearch, extract_cards, public_url, search_query,
)
from .price_export import PriceOption, TenderPriceDecision, TenderPriceResolver
from .repository import MAX_TENDER_RUN_BYTES, TenderWorkspaceError


class WebChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    index: StrictInt = Field(ge=0, le=4)
    confirmed_price: StrictStr = Field(default="", pattern=r"^(?:\d{1,9}(?:[.,]\d{1,6})?)?$")


class WebSource(BaseModel):
    name: StrictStr = Field(min_length=1, max_length=4000)
    article: StrictStr = Field(default="", max_length=300)
    model: StrictStr = Field(default="", max_length=300)
    manufacturer: StrictStr = Field(default="", max_length=300)
    raw_unit: StrictStr = Field(default="", max_length=80)
    quantity: StrictStr = Field(default="", max_length=80)


class WebRequest(BaseModel):
    rows: list[WebSource] = Field(min_length=1, max_length=500)
    location: StrictStr = Field(default="", max_length=80, pattern=r"^[\w .,-]*$")


def selection_workbook(result, choices: dict[str, WebChoice]) -> bytes:
    """Export a new comparison sheet for manual entry and recognized PDF rows."""
    data = result["rows"]
    if not choices or choices.keys() - {row["source_row_id"] for row in data}:
        raise TenderWorkspaceError("Выберите найденный вариант.", 400, "WEB_CHOICE_INVALID")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Подбор в интернете"
    sheet.append(["Материал", "Марка", "Артикул", "Производитель", "Количество", "Ед.", "Выбранный вариант", "Источник", "Цена пользователя, ₽/ед."])
    for column, width in zip("ABCDEFGHI", (42, 18, 18, 20, 14, 12, 46, 48, 28)):
        sheet.column_dimensions[column].width = width
    sheet.freeze_panes = "B2"
    for index, (source, row) in enumerate(zip(result["sources"], data, strict=True), 2):
        choice = choices.get(row["source_row_id"])
        fields = [source[key] for key in ("name", "model", "article", "manufacturer", "quantity", "raw_unit")]
        if choice:
            card, price = _selected(row, choice)
            fields += [card["title"], card["url"], price]
        else:
            fields.append("Вариант не выбран")
        for column, value in enumerate(fields, 1):
            cell = sheet.cell(index, column, value)
            if isinstance(value, str):
                cell.data_type = "s"
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _selected(row, choice):
    cards = row.get("cards", [])
    if choice.index >= len(cards) or not public_url(cards[choice.index].get("url")):
        raise TenderWorkspaceError("Карточка недоступна.", 400, "WEB_CHOICE_INVALID")
    price = Decimal(choice.confirmed_price.replace(",", ".")) if choice.confirmed_price else None
    if price is not None and price <= 0:
        raise TenderWorkspaceError("Проверьте цену.", 400, "WEB_PRICE_INVALID")
    return cards[choice.index], price


def search_web_rows(rows: list[dict], client: YandexWebSearch, location: str, progress):
    """Bound time and storage per run. Retain every physical row, including errors."""
    queries = [search_query(row, location) for row in rows]
    remaining = Counter(queries)
    cache = {}
    results = []
    stop = ""
    deadline = time.monotonic() + 600
    failures = 0
    requests = 0
    for i, (row, query) in enumerate(zip(rows, queries, strict=True)):
        progress(i, len(rows), f"Ищем в интернете · строка {row['excel_row']}")
        error = ""
        if time.monotonic() > deadline:
            stop = stop or "timeout"
        if query not in cache and not stop:
            try:
                requests += 1
                cache[query] = client.search(query)
                failures = 0
            except WebSearchError as exc:
                error = str(exc)
                failures += 1
                if error in {"access", "quota"} or failures >= 3:
                    stop = error
        docs = cache.get(query)
        cards = extract_cards(docs, row) if docs else []
        remaining[query] -= 1
        if not remaining[query]:
            cache.pop(query, None)
        results.append({
            "source_row_id": row["source_row_id"], "physical_excel_row": row["excel_row"],
            "status": "completed", "cards": cards, "error": (error or stop) if docs is None else "",
        })
    # Share the existing bounded run fairly. Drop lower ranks first across all rows.
    def size(value):
        return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))

    budget = MAX_TENDER_RUN_BYTES - 32000 - size([{**row, "cards": []} for row in results])
    limited = 0
    for rank in range(5):
        for row in results:
            if len(row["cards"]) <= rank:
                continue
            cost = size(row["cards"][rank]) + 1
            if cost > budget:
                limited += 1
                del row["cards"][rank:]
            else:
                budget -= cost
    found = sum(bool(row["cards"]) for row in results)
    progress(len(rows), len(rows), "Подготовили карточки для проверки")
    return results, {
        "positions_total": len(rows), "positions_processed": len(rows), "positions_matched": 0,
        "positions_review": found, "positions_without_offers": len(rows) - found,
        "requests": requests, "limited": limited, "location": location,
    }


def web_decisions(workspace, run, choices: dict[str, WebChoice]):
    sources, rows = TenderPriceResolver.validate_run(
        workspace, run, tender_id=workspace["tender_id"], run_id=run["run_id"],
    )
    if run["source_mode"] != "web_search" or not choices or choices.keys() - rows.keys():
        raise TenderWorkspaceError("Выберите карточку из этого интернет-поиска.", 400, "WEB_CHOICE_INVALID")
    decisions = []
    for row_id, row in rows.items():
        source = sources[row_id]
        choice = choices.get(row_id)
        if choice is None:
            decisions.append(TenderPriceDecision(
                row_id, source["excel_row"], False, "NOT_SELECTED", None, None, None, False,
                {"message": "Вариант не выбран"},
            ))
            continue
        card, price = _selected(row, choice)
        basis = source["unit_basis"]
        if price is not None and (
            price <= 0 or not source["quantity_trusted"] or not basis["trusted"]
            or basis["dimension"] in {"package", "set"}
        ):
            raise TenderWorkspaceError("Проверьте цену, количество и единицу строки.", 400, "WEB_PRICE_INVALID")
        total = price * Decimal(source["quantity"]) if price is not None else None
        option = PriceOption(card["title"], "", card["url"], "", "", "", "",
                             source["raw_unit"], price, price, total)
        message = f"Выбрано вручную · ₽/{source['raw_unit']}" if price else "Выбрано без цены"
        decisions.append(TenderPriceDecision(
            row_id, source["excel_row"], price is not None, None if price else "NO_PRICE",
            price, total, "web_search", False, {"message": message}, True, (option,),
        ))
    return decisions
