from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Context, Decimal, ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, getcontext, localcontext, setcontext
import hashlib
import io
import json
import os
import stat
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import zipfile
from xml.etree import ElementTree as ET

import pytest
from fastapi import UploadFile
from openpyxl import Workbook, load_workbook

from averon_import.core.unit_normalization import normalize_unit_family
from averon_import.services.one_c_history.models import ImportMappingRequest, ImportProfile, PreviewMappingRequest
from averon_import.services.one_c_history.activity import OneCHistoryActivityConflict, OneCHistoryActivityRegistry
from averon_import.services.one_c_history.repository import OneCHistoryRepository
from averon_import.services.one_c_history import repository as one_c_history_repository
from averon_import.services.one_c_history.service import OneCHistoryImportService
from averon_import.services.one_c_history.read_model import OneCHistoryReadError
from averon_import.services.one_c_history import xlsx_import
from averon_import.services.sourcing.providers.one_c_history import HistoryMatchOutcome, OneCHistoryProvider
from averon_import.services.sourcing.models import ProductIntent
from averon_import.services.one_c_history.xlsx_import import (
    OneCImportError,
    EFFECTIVE_UNIT_PRICE_PRECISION,
    MAX_HEADER_SCAN_ROWS,
    MAX_ROWS,
    TOO_MANY_ROWS_MESSAGE,
    _effective_unit_price,
    _parse_decimal,
    detect_workbook,
    inspect_sheet_mapping,
    parse_workbook,
    preflight_xlsx,
)


HIERARCHICAL_HEADERS = [
    "Номенклатура, ед. изм.", "Цена с НДС", "Кол-во", "Сумма с НДС",
    "Дата документа", "Документ прихода", "Контрагент", "Договор", "Код номенклатуры",
]


def _xlsx_bytes(path: Path, *, headers=HIERARCHICAL_HEADERS, rows=(), sheet_name="TDSheet") -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    sheet.append(list(headers))
    for row in rows:
        sheet.append(list(row))
    workbook.save(path)
    return path.read_bytes()


def _flat_xlsx_bytes(path: Path, *, shift=0, sheet_name="TDSheet", name="Шайба") -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    for _ in range(shift):
        sheet.append(["Отчёт о закупках"])
    sheet.append(["Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС", "Сумма с НДС", "Контрагент"])
    sheet.append(["001", name, "шт", 2, 3, 6, "Поставщик"])
    workbook.save(path)
    return path.read_bytes()


def _two_event_flat_xlsx_bytes(
    path: Path, *, sheet_name="TDSheet", extra_value_column: int | None = None,
) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Контрагент",
    ])
    sheet.append(["ITEM-1", "Шайба", "шт", 2, 5, 10, "Поставщик A"])
    sheet.append(["ITEM-1", "Шайба", "шт", 1, 7, 7, "Поставщик B"])
    if extra_value_column is not None:
        sheet.cell(row=1, column=extra_value_column, value="Вне допустимого диапазона")
    workbook.save(path)
    return path.read_bytes()


def _rewrite_sheet_xml(path: Path, transform, *, sheet_part="xl/worksheets/sheet1.xml") -> None:
    temp_path = path.with_suffix(".rewritten.xlsx")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(temp_path, "w") as destination:
        for info in source.infolist():
            payload = source.read(info.filename)
            if info.filename == sheet_part:
                payload = transform(payload)
            destination.writestr(info, payload)
    temp_path.replace(path)


def _set_sheet_dimension(path: Path, dimension: str | None, *, sheet_part="xl/worksheets/sheet1.xml") -> None:
    main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

    def update(payload: bytes) -> bytes:
        root = ET.fromstring(payload)
        node = root.find(f"{{{main_ns}}}dimension")
        if dimension is None:
            if node is not None:
                root.remove(node)
        elif node is None:
            root.insert(0, ET.Element(f"{{{main_ns}}}dimension", {"ref": dimension}))
        else:
            node.set("ref", dimension)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    _rewrite_sheet_xml(path, update, sheet_part=sheet_part)


def _rewrite_row_coordinates(path: Path, row_number: int, *, remove_row_reference=False, remove_cell_references=False) -> None:
    main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

    def update(payload: bytes) -> bytes:
        root = ET.fromstring(payload)
        row = next(row for row in root.findall(f".//{{{main_ns}}}row") if row.attrib.get("r") == str(row_number))
        if remove_row_reference:
            row.attrib.pop("r", None)
        if remove_cell_references:
            for cell in row.findall(f"{{{main_ns}}}c"):
                cell.attrib.pop("r", None)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    _rewrite_sheet_xml(path, update)


def _reorder_row_cells(path: Path, row_number: int, first_index: int, second_index: int) -> None:
    main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"

    def update(payload: bytes) -> bytes:
        root = ET.fromstring(payload)
        row = next(row for row in root.findall(f".//{{{main_ns}}}row") if row.attrib.get("r") == str(row_number))
        cells = row.findall(f"{{{main_ns}}}c")
        cells[first_index], cells[second_index] = cells[second_index], cells[first_index]
        row[:] = cells
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    _rewrite_sheet_xml(path, update)


def _flat_warehouse_xlsx_bytes(path: Path, *, warehouse_a="Склад A", warehouse_b="Склад B", duplicate=False) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    headers = ["Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС", "Сумма с НДС", "Дата документа", "Контрагент", "Склад"]
    if duplicate:
        headers.append("Склад")
    sheet.append(headers)
    first = ["ITEM-1", "Шайба", "шт", 2, 3, 6, datetime(2026, 9, 1), "Поставщик A", warehouse_a]
    second = ["ITEM-1", "Шайба", "шт", 1, 5, 5, datetime(2026, 9, 2), "Поставщик B", warehouse_b]
    if duplicate:
        first.append("Другой склад A")
        second.append("Другой склад B")
    sheet.append(first)
    sheet.append(second)
    workbook.save(path)
    return path.read_bytes()


def _two_level_warehouse_xlsx_bytes(path: Path, *, warehouse_a="Склад события A", warehouse_b="") -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.cell(row=6, column=3, value="Склад: C6 report filter only")
    for row_number, values in (
        (9, ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None, None]),
        (10, ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор", "Склад"]),
        (11, ["Шайба, шт", "ITEM-1", "шт", None, None, None, None, "Склад группы не наследовать"]),
        (12, [3, 2, 6, datetime(2026, 9, 1), "Поступление №1", "Поставщик A", "Договор A", warehouse_a]),
        (13, [5, 1, 5, datetime(2026, 9, 2), "Поступление №2", "Поставщик B", "Договор B", warehouse_b]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)
    return path.read_bytes()


def _two_level_xlsx_bytes(path: Path, *, shift=0) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.cell(row=1, column=1, value="Отчёт о закупках")
    group_row = 9 + shift
    for row_number, values in (
        (group_row, ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None]),
        (group_row + 1, ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор"]),
        (group_row + 2, ["Шайба", "0001", "шт", None, None, None, None]),
        (group_row + 3, [3, 2, 6, datetime(2026, 9, 1), "Поступление №1", "Поставщик", "Договор"]),
        (group_row + 4, [None, None, None, None, None, None, None]),
        (group_row + 5, [4, 3, 12, datetime(2026, 9, 2), "Поступление №2", "Поставщик", "Договор"]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)
    return path.read_bytes()


def _parse_detected_workbook(path: Path):
    detected = detect_workbook(path)
    parsed = parse_workbook(
        path,
        filename=path.name,
        file_sha256="a" * 64,
        sheet_name=detected["sheet_name"],
        header_row=detected["header_row"],
        headers=detected["headers"],
        layout_type=detected["layout_type"],
        field_mapping=detected["field_mapping"],
        item_name_parse_strategy=detected["item_name_parse_strategy"],
        group_header_row=detected.get("group_header_row"),
        event_header_row=detected.get("event_header_row"),
        group_headers=detected.get("group_headers"),
        group_field_mapping=detected.get("group_field_mapping"),
        event_field_mapping=detected.get("event_field_mapping"),
        group_header_signature=detected.get("group_header_signature"),
        event_header_signature=detected.get("event_header_signature"),
    )
    return detected, parsed


@pytest.mark.parametrize(
    ("first_module", "second_module"),
    [
        ("averon_import.services.sourcing", "averon_import.services.one_c_history"),
        ("averon_import.services.one_c_history", "averon_import.services.sourcing"),
    ],
)
def test_sourcing_and_one_c_history_imports_are_order_independent(
    first_module, second_module,
):
    code = "\n".join((
        "import importlib",
        f"importlib.import_module({first_module!r})",
        f"importlib.import_module({second_module!r})",
        "from averon_import.services.one_c_history.service import OneCHistoryImportService",
        "from averon_import.services.sourcing.providers.one_c_history import OneCHistoryProvider",
    ))
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        check=False,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def _write_flat_comment_rows_xlsx(path: Path, *, data_rows: int, header_row: int = 50) -> None:
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("TDSheet")
    for row_number in range(1, header_row):
        sheet.append(["Отчёт о закупках"] if row_number == 1 else [None] * 8)
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Контрагент", "Комментарий",
    ])
    for index in range(data_rows):
        if index == 0:
            sheet.append(["ITEM-1", "Шайба", "шт", 1, 5, 5, "Поставщик", "первая строка данных"])
        else:
            sheet.append([None, None, None, None, None, None, None, f"строка данных {index:06d}"])
    workbook.save(path)


def _write_large_two_level_history_xlsx(path: Path, *, total_physical_rows: int = 61_907) -> int:
    """Write a deterministic TDSheet report with distinct purchase references."""
    group_header_row, event_header_row = 10, 11
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("TDSheet")
    for row_number in range(1, group_header_row):
        sheet.append(["Отчёт о закупках"] if row_number == 1 else [None] * 8)
    sheet.append([
        "Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.",
        None, None, None, None, None,
    ])
    sheet.append([
        "Цена с НДС", "Количество", "Сумма с НДС", "Дата документа",
        "Документ прихода", "Контрагент", "Договор", "Склад",
    ])
    sheet.append(["Шайба", "ITEM-1", "шт", None, None, None, None, None])
    event_count = total_physical_rows - event_header_row - 1
    for index in range(event_count):
        sheet.append([
            12.5, 2, 25, datetime(2025 + index % 2, index % 12 + 1, index % 28 + 1),
            f"Поступление-{index:06d}", f"Поставщик-{index % 17:02d}",
            f"Договор-{index % 11:02d}", f"Склад-{index % 5:02d}",
        ])
    workbook.save(path)
    return event_count


@pytest.mark.parametrize(
    "layout,header_row",
    [
        ("flat", 1),
        ("flat", 10),
        ("two_level", 10),
        ("two_level", 11),
        ("flat", 50),
        ("two_level", 50),
    ],
)
def test_one_c_header_scan_boundary_rows_preserve_flat_and_two_level_headers(tmp_path, layout, header_row):
    path = tmp_path / f"header-{layout}-{header_row}.xlsx"
    if layout == "flat":
        _flat_xlsx_bytes(path, shift=header_row - 1)
    else:
        _two_level_xlsx_bytes(path, shift=header_row - 10)

    detected, parsed = _parse_detected_workbook(path)

    assert detected["sheet_name"] == "TDSheet"
    assert (detected.get("event_header_row") or detected["header_row"]) == header_row
    assert detected["layout_type"] == ("hierarchical_grouped" if layout == "two_level" else "flat")
    assert len(parsed.events) == (2 if layout == "two_level" else 1)


def test_understated_worksheet_dimension_does_not_hide_physical_purchase_rows(tmp_path):
    path = tmp_path / "understated-dimension.xlsx"
    _two_event_flat_xlsx_bytes(path)
    _set_sheet_dimension(path, "A1:G2")

    with zipfile.ZipFile(path) as archive:
        sheet_xml = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    physical_cells = {cell.attrib.get("r") for cell in sheet_xml.findall(f".//{{{main_ns}}}c")}
    assert "A3" in physical_cells

    _detected, parsed = _parse_detected_workbook(path)

    assert [event.source_row for event in parsed.events] == [2, 3]


def test_overstated_dimension_is_ignored_and_actual_bounds_are_bounded(tmp_path):
    path = tmp_path / "overstated-dimension.xlsx"
    _two_event_flat_xlsx_bytes(path)
    _set_sheet_dimension(path, "A1:XFD1048576")

    _detected, parsed = _parse_detected_workbook(path)

    assert [event.source_row for event in parsed.events] == [2, 3]
    assert parsed.physical_row_count == 3


def test_missing_dimension_is_recovered_from_cell_coordinates(tmp_path):
    path = tmp_path / "missing-dimension.xlsx"
    _two_event_flat_xlsx_bytes(path)
    _set_sheet_dimension(path, None)

    _detected, parsed = _parse_detected_workbook(path)

    assert [event.source_row for event in parsed.events] == [2, 3]


def test_r1_t1_missing_row_reference_matches_read_only_reader(tmp_path):
    path = tmp_path / "missing-row-reference.xlsx"
    _two_event_flat_xlsx_bytes(path)
    _rewrite_row_coordinates(path, 3, remove_row_reference=True)

    reader = load_workbook(path, read_only=True, data_only=True)
    try:
        assert list(reader["TDSheet"].iter_rows(min_row=3, max_row=3, values_only=True))[0][0] == "ITEM-1"
    finally:
        reader.close()
    _detected, parsed = _parse_detected_workbook(path)
    assert [event.source_row for event in parsed.events] == [2, 3]


def test_r1_t2_missing_cell_references_match_read_only_reader(tmp_path):
    path = tmp_path / "missing-cell-references.xlsx"
    _two_event_flat_xlsx_bytes(path)
    _rewrite_row_coordinates(path, 3, remove_cell_references=True)

    reader = load_workbook(path, read_only=True, data_only=True)
    try:
        row = list(reader["TDSheet"].iter_rows(min_row=3, max_row=3, values_only=True))[0]
    finally:
        reader.close()
    assert row[:3] == ("ITEM-1", "Шайба", "шт")
    _detected, parsed = _parse_detected_workbook(path)
    assert [event.source_row for event in parsed.events] == [2, 3]


def test_r1_t3_missing_row_and_cell_references_match_read_only_reader(tmp_path):
    path = tmp_path / "missing-row-and-cell-references.xlsx"
    _two_event_flat_xlsx_bytes(path)
    _rewrite_row_coordinates(
        path, 3, remove_row_reference=True, remove_cell_references=True,
    )

    reader = load_workbook(path, read_only=True, data_only=True)
    try:
        row = list(reader["TDSheet"].iter_rows(min_row=3, max_row=3, values_only=True))[0]
    finally:
        reader.close()
    assert row[:3] == ("ITEM-1", "Шайба", "шт")
    _detected, parsed = _parse_detected_workbook(path)
    assert [event.source_row for event in parsed.events] == [2, 3]


def test_r1_t4_explicit_cells_in_nonascending_order_match_read_only_reader(tmp_path):
    path = tmp_path / "permuted-cell-elements.xlsx"
    _two_event_flat_xlsx_bytes(path)
    _reorder_row_cells(path, 3, 0, 1)

    reader = load_workbook(path, read_only=True, data_only=True)
    try:
        row = list(reader["TDSheet"].iter_rows(min_row=3, max_row=3, values_only=True))[0]
    finally:
        reader.close()
    assert row[:3] == ("ITEM-1", "Шайба", "шт")
    _detected, parsed = _parse_detected_workbook(path)
    assert [event.source_row for event in parsed.events] == [2, 3]


@pytest.mark.parametrize("omit_row_reference", [False, True])
def test_r1_t5_conflicting_row_and_cell_references_are_rejected(tmp_path, omit_row_reference):
    path = tmp_path / "mismatched-row-and-cell.xlsx"
    _two_event_flat_xlsx_bytes(path)
    if omit_row_reference:
        _rewrite_row_coordinates(path, 3, remove_row_reference=True)

    def mismatch(payload: bytes) -> bytes:
        main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        root = ET.fromstring(payload)
        cell = next(cell for cell in root.findall(f".//{{{main_ns}}}c") if cell.attrib.get("r") == "A3")
        cell.set("r", "A4")
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    _rewrite_sheet_xml(path, mismatch)
    with pytest.raises(OneCImportError, match="не совпадающую с номером строки"):
        detect_workbook(path)


def test_r1_t6_duplicate_cell_coordinates_are_rejected(tmp_path):
    path = tmp_path / "duplicate-cell-coordinates.xlsx"
    _two_event_flat_xlsx_bytes(path)

    def duplicate(payload: bytes) -> bytes:
        main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        root = ET.fromstring(payload)
        cell = next(cell for cell in root.findall(f".//{{{main_ns}}}c") if cell.attrib.get("r") == "B3")
        cell.set("r", "A3")
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    _rewrite_sheet_xml(path, duplicate)
    with pytest.raises(OneCImportError, match="повторные.*координаты"):
        detect_workbook(path)


def test_r1_t7_cell_coordinates_beyond_excel_limits_are_rejected(tmp_path):
    path = tmp_path / "cell-beyond-excel-limit.xlsx"
    _two_event_flat_xlsx_bytes(path)

    def move_beyond_limit(payload: bytes) -> bytes:
        main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        root = ET.fromstring(payload)
        cell = next(cell for cell in root.findall(f".//{{{main_ns}}}c") if cell.attrib.get("r") == "G3")
        cell.set("r", "XFE3")
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    _rewrite_sheet_xml(path, move_beyond_limit)
    with pytest.raises(OneCImportError, match="координату за пределами XLSX"):
        detect_workbook(path)


def test_r1_t8_recovered_coordinates_keep_later_source_rows(tmp_path):
    path = tmp_path / "missing-row-keeps-following-source-row.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Контрагент",
    ])
    for reference in ("R-1", "R-2", "R-3"):
        sheet.append(["ITEM-1", "Шайба", "шт", 1, 5, 5, reference])
    workbook.save(path)
    _rewrite_row_coordinates(path, 3, remove_row_reference=True)

    reader = load_workbook(path, read_only=True, data_only=True)
    try:
        reader_rows = list(reader["TDSheet"].iter_rows(min_row=2, max_row=4, values_only=True))
    finally:
        reader.close()
    assert [row[6] for row in reader_rows] == ["R-1", "R-2", "R-3"]
    _detected, parsed = _parse_detected_workbook(path)
    assert [event.source_row for event in parsed.events] == [2, 3, 4]


def test_malformed_dimension_fails_with_a_controlled_error(tmp_path):
    path = tmp_path / "malformed-dimension.xlsx"
    _two_event_flat_xlsx_bytes(path)
    _set_sheet_dimension(path, "not-a-cell-range")

    with pytest.raises(OneCImportError, match="атрибут dimension повреждён"):
        detect_workbook(path)


def test_zero_range_dimension_is_replaced_by_verified_cell_bounds(tmp_path):
    path = tmp_path / "zero-range-dimension.xlsx"
    _two_event_flat_xlsx_bytes(path)
    _set_sheet_dimension(path, "A1:A0")

    _detected, parsed = _parse_detected_workbook(path)

    assert [event.source_row for event in parsed.events] == [2, 3]


@pytest.mark.parametrize(
    ("invalid_reference", "message"),
    [
        ("A0", "некорректную координату ячейки"),
        ("A4", "не совпадающую с номером строки"),
        ("A999999999999999999999999999", "координату за пределами XLSX"),
    ],
)
def test_invalid_cell_coordinates_are_not_silently_repaired(tmp_path, invalid_reference, message):
    path = tmp_path / "invalid-cell-coordinate.xlsx"
    _two_event_flat_xlsx_bytes(path)

    def invalidate_cell(payload: bytes) -> bytes:
        main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        root = ET.fromstring(payload)
        target = next(cell for cell in root.findall(f".//{{{main_ns}}}c") if cell.attrib.get("r") == "A3")
        target.set("r", invalid_reference)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    _rewrite_sheet_xml(path, invalidate_cell)

    with pytest.raises(OneCImportError, match=message):
        detect_workbook(path)


def test_formula_beyond_understated_dimension_is_still_rejected(tmp_path):
    path = tmp_path / "formula-beyond-dimension.xlsx"
    _two_event_flat_xlsx_bytes(path)

    def add_formula(payload: bytes) -> bytes:
        main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        root = ET.fromstring(payload)
        cell = next(cell for cell in root.findall(f".//{{{main_ns}}}c") if cell.attrib.get("r") == "E3")
        for child in list(cell):
            cell.remove(child)
        ET.SubElement(cell, f"{{{main_ns}}}f").text = "1+1"
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    _rewrite_sheet_xml(path, add_formula)
    _set_sheet_dimension(path, "A1:G2")

    detected = detect_workbook(path)
    with pytest.raises(OneCImportError, match="Формулы"):
        parse_workbook(
            path, filename=path.name, file_sha256="e" * 64,
            sheet_name=detected["sheet_name"], header_row=detected["header_row"],
            headers=detected["headers"], layout_type=detected["layout_type"],
            field_mapping=detected["field_mapping"],
            item_name_parse_strategy=detected["item_name_parse_strategy"],
        )


def test_sparse_rows_keep_excel_source_numbers_and_style_only_rows_are_ignored(tmp_path):
    path = tmp_path / "sparse-rows.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Контрагент",
    ])
    sheet.cell(row=5, column=1, value="ITEM-1")
    for column, value in enumerate(["Шайба", "шт", 2, 5, 10, "Поставщик A"], start=2):
        sheet.cell(row=5, column=column, value=value)
    sheet.cell(row=100, column=1, value="ITEM-1")
    for column, value in enumerate(["Шайба", "шт", 1, 7, 7, "Поставщик B"], start=2):
        sheet.cell(row=100, column=column, value=value)
    sheet.cell(row=100_000, column=1).number_format = "0.00"
    workbook.save(path)
    _set_sheet_dimension(path, "A1:G2")

    _detected, parsed = _parse_detected_workbook(path)

    assert [event.source_row for event in parsed.events] == [5, 100]
    assert parsed.physical_row_count == 100


def test_value_beyond_column_limit_is_rejected_not_truncated(tmp_path):
    path = tmp_path / "wide-data.xlsx"
    _two_event_flat_xlsx_bytes(path, extra_value_column=101)

    with pytest.raises(OneCImportError, match="слишком много столбцов"):
        detect_workbook(path)
    with pytest.raises(OneCImportError, match="слишком много столбцов"):
        inspect_sheet_mapping(path, "TDSheet")


def test_style_only_cells_beyond_column_limit_do_not_count_as_data(tmp_path):
    path = tmp_path / "wide-style-only.xlsx"
    _two_event_flat_xlsx_bytes(path)

    def add_style_only_cell(payload: bytes) -> bytes:
        main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        root = ET.fromstring(payload)
        sheet_data = root.find(f"{{{main_ns}}}sheetData")
        row = next(row for row in sheet_data.findall(f"{{{main_ns}}}row") if row.attrib.get("r") == "1")
        ET.SubElement(row, f"{{{main_ns}}}c", {"r": "CW1", "s": "1"})
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    _rewrite_sheet_xml(path, add_style_only_cell)

    _detected, parsed = _parse_detected_workbook(path)

    assert len(parsed.events) == 2


def test_selected_sheet_detection_preview_mapping_and_import_share_physical_bounds(tmp_path):
    path = tmp_path / "multiple-sheets-understated.xlsx"
    workbook = Workbook()
    other = workbook.active
    other.title = "Other"
    tdsheet = workbook.create_sheet("TDSheet")
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Контрагент",
    ]
    for sheet, supplier in ((other, "Other Supplier"), (tdsheet, "TDSheet Supplier")):
        sheet.append(headers)
        sheet.append(["ITEM-1", "Шайба", "шт", 2, 5, 10, supplier])
        sheet.append(["ITEM-1", "Шайба", "шт", 1, 7, 7, supplier])
    workbook.save(path)
    _set_sheet_dimension(path, "A1:G2", sheet_part="xl/worksheets/sheet2.xml")

    detected = detect_workbook(path)
    inspected = inspect_sheet_mapping(path, "TDSheet")
    assert detected["sheet_name"] == "TDSheet"
    assert inspected["sheet_name"] == "TDSheet"

    service = _make_service(tmp_path / "multi-sheet-service")
    preview = asyncio.run(service.create_preview(_upload(path.read_bytes())))
    assert preview["sheet_name"] == "TDSheet"
    assert preview["summary"]["event_count"] == 2
    preview_mapping = asyncio.run(
        service.inspect_preview_sheet(preview["preview_id"], "TDSheet", header_row=1),
    )
    assert preview_mapping["headers"] == detected["headers"]
    request = ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
        header_row=preview["header_row"], layout_type=preview["layout_type"],
        field_mapping=preview["field_mapping"],
        item_name_parse_strategy=preview["item_name_parse_strategy"],
    )
    imported = asyncio.run(service.import_confirmed(request))
    assert imported["status"] == "succeeded"
    with sqlite3.connect(service.repository.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM purchase_events").fetchone()[0] == 2


def test_one_c_import_accepts_61907_physical_rows_and_persists_each_event_once(tmp_path):
    path = tmp_path / "synthetic-tdsheet-61907.xlsx"
    expected_events = _write_large_two_level_history_xlsx(path, total_physical_rows=61_907)
    detected = detect_workbook(path)
    service = _make_service(tmp_path / "history-service")

    preview = asyncio.run(service.create_preview(_upload(path.read_bytes())))

    assert preview["sheet_name"] == "TDSheet"
    assert detected["layout_type"] == preview["layout_type"] == "hierarchical_grouped", detected
    assert preview["group_header_row"] == 10
    assert preview["event_header_row"] == 11
    assert preview["summary"]["physical_row_count"] == 61_907
    assert preview["summary"]["event_count"] == expected_events
    assert expected_events == 61_895

    request = ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
        header_row=preview["header_row"], group_header_row=preview["group_header_row"],
        event_header_row=preview["event_header_row"], layout_type=preview["layout_type"],
        field_mapping=preview["field_mapping"], group_field_mapping=preview["group_field_mapping"],
        event_field_mapping=preview["event_field_mapping"],
        item_name_parse_strategy=preview["item_name_parse_strategy"],
    )
    imported = asyncio.run(service.import_confirmed(request))
    assert imported["status"] == "succeeded"

    with sqlite3.connect(service.repository.database_path) as connection:
        event_count, distinct_event_ids, distinct_source_rows = connection.execute(
            "SELECT COUNT(*), COUNT(DISTINCT event_id), COUNT(DISTINCT source_row) FROM purchase_events"
        ).fetchone()
    assert event_count == distinct_event_ids == distinct_source_rows == expected_events


def test_one_c_import_accepts_exactly_75000_data_rows_with_header_at_scan_limit(tmp_path):
    assert MAX_ROWS == 75_000
    assert MAX_HEADER_SCAN_ROWS == 50
    path = tmp_path / "exactly-75000-data-rows.xlsx"
    _write_flat_comment_rows_xlsx(path, data_rows=MAX_ROWS, header_row=MAX_HEADER_SCAN_ROWS)

    detected = detect_workbook(path)
    inspected = inspect_sheet_mapping(path, "TDSheet")
    parsed = parse_workbook(
        path, filename=path.name, file_sha256="b" * 64,
        sheet_name=detected["sheet_name"], header_row=detected["header_row"],
        headers=detected["headers"], layout_type=detected["layout_type"],
        field_mapping=detected["field_mapping"],
        item_name_parse_strategy=detected["item_name_parse_strategy"],
        group_header_row=detected.get("group_header_row"), event_header_row=detected.get("event_header_row"),
        group_headers=detected.get("group_headers"), group_field_mapping=detected["group_field_mapping"],
        event_field_mapping=detected["event_field_mapping"],
    )

    assert detected["header_row"] == inspected["header_row"] == MAX_HEADER_SCAN_ROWS
    assert parsed.physical_row_count == MAX_HEADER_SCAN_ROWS + MAX_ROWS
    assert len(parsed.events) == 1
    assert parsed.skipped_row_count == MAX_ROWS - 1


def test_one_c_import_rejects_75001_rows_with_specific_error_at_every_stage(tmp_path):
    path = tmp_path / "over-75000-data-rows.xlsx"
    _write_flat_comment_rows_xlsx(path, data_rows=75_001, header_row=MAX_HEADER_SCAN_ROWS)
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Контрагент", "Комментарий",
    ]
    field_mapping = {
        "item_code": 0, "item_name": 1, "unit": 2, "quantity": 3,
        "reported_unit_price_gross": 4, "amount_gross": 5, "counterparty": 6,
    }

    with pytest.raises(OneCImportError) as detected_error:
        detect_workbook(path)
    assert str(detected_error.value) == TOO_MANY_ROWS_MESSAGE

    with pytest.raises(OneCImportError) as inspected_error:
        inspect_sheet_mapping(path, "TDSheet", event_header_row=MAX_HEADER_SCAN_ROWS)
    assert str(inspected_error.value) == TOO_MANY_ROWS_MESSAGE

    with pytest.raises(OneCImportError) as parsed_error:
        parse_workbook(
            path, filename=path.name, file_sha256="c" * 64,
            sheet_name="TDSheet", header_row=MAX_HEADER_SCAN_ROWS,
            headers=headers, layout_type="flat", field_mapping=field_mapping,
            item_name_parse_strategy="none", event_header_row=MAX_HEADER_SCAN_ROWS,
        )
    assert str(parsed_error.value) == TOO_MANY_ROWS_MESSAGE

    service = _make_service(tmp_path / "over-limit-service")
    with pytest.raises(OneCImportError) as preview_error:
        asyncio.run(service.create_preview(_upload(path.read_bytes())))
    assert str(preview_error.value) == TOO_MANY_ROWS_MESSAGE


def test_flat_and_two_level_warehouse_is_event_provenance_only(tmp_path):
    flat_path = tmp_path / "flat-warehouse.xlsx"
    _flat_warehouse_xlsx_bytes(flat_path, warehouse_a="Склад A", warehouse_b="")
    flat_detected, flat = _parse_detected_workbook(flat_path)
    assert flat_detected["event_field_mapping"]["warehouse"] == 8
    assert [event.optional_facts["warehouse"] for event in flat.events] == ["Склад A", None]
    assert [event.source_facts["warehouse"] for event in flat.events] == ["Склад A", None]

    grouped_path = tmp_path / "two-level-warehouse.xlsx"
    _two_level_warehouse_xlsx_bytes(grouped_path)
    grouped_detected, grouped = _parse_detected_workbook(grouped_path)
    assert grouped_detected["layout_type"] == "hierarchical_grouped"
    assert grouped_detected["event_field_mapping"]["warehouse"] == 7
    assert grouped_detected["group_field_mapping"]["warehouse"] is None
    assert [event.optional_facts["warehouse"] for event in grouped.events] == ["Склад события A", None]
    assert [event.source_facts["warehouse"] for event in grouped.events] == ["Склад события A", None]
    assert all("group_warehouse" not in event.source_facts for event in grouped.events)


def test_warehouse_import_persists_event_facts_and_changes_semantic_fingerprint(tmp_path):
    service = _make_service(tmp_path / "service")
    payload_a = _flat_warehouse_xlsx_bytes(tmp_path / "warehouse-a.xlsx", warehouse_a="Склад A", warehouse_b="Склад B")
    _preview_a, result_a = asyncio.run(_import_preview(service, payload_a))
    assert result_a["status"] == "succeeded"
    metadata_a = service.repository.active_metadata()
    version_a = service.repository.catalog_version()
    with sqlite3.connect(service.repository.database_path) as connection:
        stored = connection.execute(
            "SELECT source_row, optional_facts_json, source_facts_json FROM purchase_events ORDER BY source_row"
        ).fetchall()
        descriptive = connection.execute(
            "SELECT descriptive_facts_json FROM nomenclature_items WHERE source_item_code='ITEM-1'"
        ).fetchone()[0]
    connection.close()
    assert [json.loads(row[1])["warehouse"] for row in stored] == ["Склад A", "Склад B"]
    assert [json.loads(row[2])["warehouse"] for row in stored] == ["Склад A", "Склад B"]
    assert "warehouse" not in json.loads(descriptive)

    payload_b = _flat_warehouse_xlsx_bytes(tmp_path / "warehouse-b.xlsx", warehouse_a="Склад A", warehouse_b="Склад B2")
    _preview_b, result_b = asyncio.run(_import_preview(service, payload_b))
    metadata_b = service.repository.active_metadata()
    version_b = service.repository.catalog_version()
    assert result_b["status"] == "succeeded"
    assert metadata_a["semantic_import_fingerprint"] != metadata_b["semantic_import_fingerprint"]
    assert version_a != version_b

    _preview_repeat, repeated = asyncio.run(_import_preview(service, payload_b))
    assert repeated["idempotent"] is True
    assert service.repository.catalog_version() == version_b


def test_full_warehouse_source_text_is_preserved_within_source_cell_limit(tmp_path):
    service = _make_service(tmp_path / "service")
    warehouse = "W" * 32_767
    payload = _flat_warehouse_xlsx_bytes(
        tmp_path / "long-warehouse.xlsx", warehouse_a=warehouse, warehouse_b="Склад B",
    )
    _preview, result = asyncio.run(_import_preview(service, payload))
    assert result["status"] == "succeeded"
    with sqlite3.connect(service.repository.database_path) as connection:
        stored = connection.execute(
            "SELECT optional_facts_json, source_facts_json FROM purchase_events ORDER BY source_row LIMIT 1"
        ).fetchone()
    assert json.loads(stored[0])["warehouse"] == warehouse
    assert json.loads(stored[1])["warehouse"] == warehouse
    event = min(service.repository.read_catalog_snapshot().items[0].events, key=lambda item: item.source_row)
    assert event.warehouse == warehouse


def test_duplicate_warehouse_headers_require_manual_event_mapping(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _flat_warehouse_xlsx_bytes(tmp_path / "duplicate-warehouse.xlsx", duplicate=True)

    async def exercise():
        preview = await service.create_preview(_upload(payload))
        assert preview["warehouse_header_ambiguous"] is True
        assert preview["mapping_required"] is True
        mapping = dict(preview["event_field_mapping"])
        assert mapping["warehouse"] is None
        mapping["warehouse"] = 8
        analyzed = await service.analyze_preview(
            preview["preview_id"],
            PreviewMappingRequest(
                sheet_name=preview["sheet_name"], header_row=preview["header_row"],
                layout_type=preview["layout_type"], field_mapping=mapping,
                event_field_mapping=mapping,
                item_name_parse_strategy=preview["item_name_parse_strategy"],
            ),
        )
        assert analyzed["mapping_required"] is False
        request = ImportMappingRequest(
            preview_id=preview["preview_id"], sheet_name=analyzed["sheet_name"],
            header_row=analyzed["header_row"], layout_type=analyzed["layout_type"],
            field_mapping=analyzed["field_mapping"],
            event_field_mapping=analyzed["event_field_mapping"],
            item_name_parse_strategy=analyzed["item_name_parse_strategy"],
        )
        return await service.import_confirmed(request)

    result = asyncio.run(exercise())
    assert result["status"] == "succeeded"
    with sqlite3.connect(service.repository.database_path) as connection:
        warehouses = [json.loads(row[0])["warehouse"] for row in connection.execute(
            "SELECT optional_facts_json FROM purchase_events ORDER BY source_row"
        )]
    assert warehouses == ["Склад A", "Склад B"]


@pytest.mark.parametrize(
    ("duplicate_field", "duplicate_headers"),
    [
        ("quantity", ("Количество", "Количество")),
        ("reported_unit_price_gross", ("Цена", "Цена с НДС")),
        ("reported_unit_price_gross", ("Цена с НДС", "Цена")),
        ("amount_gross", ("Сумма", "Сумма с НДС")),
        ("document_date", ("Дата документа", "Дата")),
    ],
)
def test_duplicate_significant_headers_do_not_auto_select_first_column(
    tmp_path, duplicate_field, duplicate_headers,
):
    headers = ["Код номенклатуры", "Наименование", "Ед. изм."]
    values = ["DUP-1", "Клапан тестовый", "шт"]
    duplicate_fields = {
        "quantity": "quantity",
        "reported_unit_price_gross": "price",
        "amount_gross": "amount",
        "document_date": "date",
    }
    for field, pair in ((duplicate_fields[duplicate_field], duplicate_headers),):
        headers.extend(pair)
        values.extend({
            "quantity": [2, 3],
            "price": [10, 99],
            "amount": [20, 297],
            "date": [datetime(2026, 6, 1), datetime(2026, 6, 2)],
        }[field])
    unique = {
        "quantity": ("Количество", 2),
        "reported_unit_price_gross": ("Цена с НДС", 10),
        "amount_gross": ("Сумма с НДС", 20),
        "document_date": ("Дата документа", datetime(2026, 6, 1)),
    }
    for field, (label, value) in unique.items():
        if field != duplicate_field:
            headers.append(label)
            values.append(value)
    headers.extend(["Документ прихода", "Контрагент"])
    values.extend(["Поступление №1", "Поставщик"])
    path = tmp_path / "duplicate-significant-header.xlsx"
    _xlsx_bytes(path, headers=headers, rows=[values])
    service = _make_service(tmp_path / "store")

    preview = asyncio.run(service.create_preview(_upload(path.read_bytes())))

    assert preview["mapping_required"] is True
    assert duplicate_field in preview["ambiguous_header_fields"]["event"]
    assert preview["event_field_mapping"][duplicate_field] is None


def test_legacy_profile_with_duplicate_price_headers_requires_remapping(tmp_path):
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена", "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода",
    ]
    path = tmp_path / "legacy-duplicate-price.xlsx"
    _xlsx_bytes(path, headers=headers, rows=[[
        "OLD-1", "Шайба", "шт", 2, 10, 12, 24, datetime(2026, 6, 1), "Поступление №1",
    ]])
    detected = detect_workbook(path)
    old_mapping = dict(detected["event_field_mapping"])
    old_mapping["reported_unit_price_gross"] = headers.index("Цена")
    old_profile = ImportProfile(
        name="Legacy duplicate price", layout_type="flat", sheet_name=detected["sheet_name"],
        header_row=detected["header_row"], field_mapping={k: v for k, v in old_mapping.items() if v is not None},
        event_field_mapping={k: v for k, v in old_mapping.items() if v is not None},
        header_signature=detected["header_signature"], parser_version=4,
    )
    service = _make_service(tmp_path / "store")
    service.repository.save_profile(old_profile)

    preview = asyncio.run(service.create_preview(_upload(path.read_bytes()), profile_id=old_profile.profile_id))

    assert preview["mapping_required"] is True
    assert preview["event_field_mapping"]["reported_unit_price_gross"] is None


def test_manual_duplicate_header_mapping_is_saved_and_reused_only_as_parser_v5_profile(tmp_path):
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена", "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода",
    ]
    payload = _xlsx_bytes(tmp_path / "manual-duplicate-price.xlsx", headers=headers, rows=[[
        "MAP-1", "Шайба", "шт", 2, 10, 12, 24, datetime(2026, 6, 1), "Поступление товаров и услуг №1",
    ]])
    service = _make_service(tmp_path / "service")
    selected_price_column = headers.index("Цена")

    async def exercise():
        preview = await service.create_preview(_upload(payload))
        assert preview["mapping_required"] is True
        event_mapping = dict(preview["event_field_mapping"])
        event_mapping["reported_unit_price_gross"] = selected_price_column
        analyzed = await service.analyze_preview(
            preview["preview_id"],
            PreviewMappingRequest(
                sheet_name=preview["sheet_name"], header_row=preview["header_row"],
                layout_type=preview["layout_type"], field_mapping=event_mapping,
                event_field_mapping=event_mapping, item_name_parse_strategy=preview["item_name_parse_strategy"],
            ),
        )
        assert analyzed["mapping_required"] is False
        assert analyzed["event_field_mapping"]["reported_unit_price_gross"] == selected_price_column
        imported = await service.import_confirmed(ImportMappingRequest(
            preview_id=preview["preview_id"], sheet_name=analyzed["sheet_name"],
            header_row=analyzed["header_row"], layout_type=analyzed["layout_type"],
            field_mapping=analyzed["field_mapping"], event_field_mapping=analyzed["event_field_mapping"],
            item_name_parse_strategy=analyzed["item_name_parse_strategy"], save_profile=True,
            profile_name="Explicit duplicate price column",
        ))
        assert imported["status"] == "succeeded"
        profile_id = imported["profile_id"]
        profile = service.repository.profile(profile_id)
        assert profile is not None and profile.parser_version == xlsx_import.PARSER_VERSION

        reused = await service.create_preview(_upload(payload), profile_id=profile_id)
        assert reused["mapping_required"] is False
        assert reused["event_field_mapping"]["reported_unit_price_gross"] == selected_price_column

    asyncio.run(exercise())


def test_grouped_single_header_duplicate_event_price_needs_no_group_price_mapping(tmp_path):
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена", "Цена с НДС", "Сумма с НДС", "Дата документа",
        "Документ прихода", "Контрагент",
    ]
    path = tmp_path / "grouped-single-header-duplicate-price.xlsx"
    payload = _xlsx_bytes(path, headers=headers, rows=[
        ["GROUP-1", "Клапан тестовый", "шт", None, None, None, None, None, None, None],
        [None, None, None, 2, 10, 12, 24, datetime(2026, 6, 1), "Поступление товаров и услуг №1", "Поставщик"],
    ])
    service = _make_service(tmp_path / "service")
    selected_price_column = headers.index("Цена")

    async def exercise():
        preview = await service.create_preview(_upload(payload))
        assert preview["layout_type"] == "hierarchical_grouped"
        assert preview["group_header_row"] == preview["event_header_row"]
        assert preview["mapping_required"] is True
        assert "reported_unit_price_gross" in preview["ambiguous_header_fields"]["group"]
        assert "reported_unit_price_gross" in preview["ambiguous_header_fields"]["event"]

        event_mapping = dict(preview["event_field_mapping"])
        event_mapping["reported_unit_price_gross"] = selected_price_column
        analyzed = await service.analyze_preview(
            preview["preview_id"],
            PreviewMappingRequest(
                sheet_name=preview["sheet_name"], header_row=preview["header_row"],
                group_header_row=preview["group_header_row"], event_header_row=preview["event_header_row"],
                layout_type=preview["layout_type"], field_mapping=event_mapping,
                group_field_mapping=preview["group_field_mapping"], event_field_mapping=event_mapping,
                item_name_parse_strategy=preview["item_name_parse_strategy"],
            ),
        )
        assert analyzed["mapping_required"] is False
        assert analyzed["event_field_mapping"]["reported_unit_price_gross"] == selected_price_column
        imported = await service.import_confirmed(ImportMappingRequest(
            preview_id=preview["preview_id"], sheet_name=analyzed["sheet_name"],
            header_row=analyzed["header_row"], group_header_row=analyzed["group_header_row"],
            event_header_row=analyzed["event_header_row"], layout_type=analyzed["layout_type"],
            field_mapping=analyzed["field_mapping"], group_field_mapping=analyzed["group_field_mapping"],
            event_field_mapping=analyzed["event_field_mapping"],
            item_name_parse_strategy=analyzed["item_name_parse_strategy"], save_profile=True,
            profile_name="Grouped single-header price",
        ))
        assert imported["status"] == "succeeded"
        profile = service.repository.profile(imported["profile_id"])
        assert profile is not None and profile.parser_version == xlsx_import.PARSER_VERSION

        reused = await service.create_preview(_upload(payload), profile_id=profile.profile_id)
        assert reused["mapping_required"] is False
        assert reused["event_field_mapping"]["reported_unit_price_gross"] == selected_price_column

    asyncio.run(exercise())


def test_two_level_tdsheet_duplicate_price_headers_map_only_active_role(tmp_path):
    path = tmp_path / "two-level-duplicate-price.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Код номенклатуры", "Наименование", "Ед. изм.", "Цена", "Цена с НДС", None, None, None, None, None]),
        (10, [None, None, "Ед. изм.", "Цена", "Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент"]),
        (11, ["GROUP-2", "Шайба тестовая", "шт", None, None, None, None, None, None, None]),
        (12, [None, None, "шт", 10, 12, 2, 24, datetime(2026, 6, 2), "Поступление товаров и услуг №2", "Поставщик"]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)
    payload = path.read_bytes()
    service = _make_service(tmp_path / "service")
    selected_price_column = 3

    async def exercise():
        preview = await service.create_preview(_upload(payload))
        assert preview["layout_type"] == "hierarchical_grouped"
        assert (preview["group_header_row"], preview["event_header_row"]) == (9, 10)
        assert preview["mapping_required"] is True
        assert "reported_unit_price_gross" in preview["ambiguous_header_fields"]["group"]
        assert "reported_unit_price_gross" in preview["ambiguous_header_fields"]["event"]

        event_mapping = dict(preview["event_field_mapping"])
        event_mapping["reported_unit_price_gross"] = selected_price_column
        analyzed = await service.analyze_preview(
            preview["preview_id"],
            PreviewMappingRequest(
                sheet_name=preview["sheet_name"], header_row=preview["header_row"],
                group_header_row=preview["group_header_row"], event_header_row=preview["event_header_row"],
                layout_type=preview["layout_type"], field_mapping=event_mapping,
                group_field_mapping=preview["group_field_mapping"], event_field_mapping=event_mapping,
                item_name_parse_strategy=preview["item_name_parse_strategy"],
            ),
        )
        assert analyzed["mapping_required"] is False
        imported = await service.import_confirmed(ImportMappingRequest(
            preview_id=preview["preview_id"], sheet_name=analyzed["sheet_name"],
            header_row=analyzed["header_row"], group_header_row=analyzed["group_header_row"],
            event_header_row=analyzed["event_header_row"], layout_type=analyzed["layout_type"],
            field_mapping=analyzed["field_mapping"], group_field_mapping=analyzed["group_field_mapping"],
            event_field_mapping=analyzed["event_field_mapping"],
            item_name_parse_strategy=analyzed["item_name_parse_strategy"], save_profile=True,
            profile_name="Two-level duplicate price",
        ))
        assert imported["status"] == "succeeded"
        profile = service.repository.profile(imported["profile_id"])
        assert profile is not None and profile.parser_version == xlsx_import.PARSER_VERSION

        reused = await service.create_preview(_upload(payload), profile_id=profile.profile_id)
        assert reused["mapping_required"] is False
        assert reused["event_field_mapping"]["reported_unit_price_gross"] == selected_price_column

    asyncio.run(exercise())


@pytest.mark.parametrize(("event_unit", "price_usable"), [("кг", False), ("штука", True)])
def test_group_event_units_are_compared_and_conflict_blocks_safe_match(tmp_path, event_unit, price_usable):
    path = tmp_path / "group-event-unit-conflict.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Код номенклатуры", "Наименование", "Ед. изм.", "Артикул", None, None, None, None, None]),
        (10, [None, "Цена с НДС", "Ед. изм.", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Артикул", "Валюта"]),
        (11, ["UNIT-1", "Клапан тестовый", "шт", "ART-UNIT-1", None, None, None, None, None, None]),
        (12, [None, 10, event_unit, 2, 20, datetime(2026, 6, 1), "Поступление товаров и услуг №1", "Поставщик", "ART-UNIT-1", "RUB"]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)
    service = _make_service(tmp_path / "service")

    async def activate():
        preview, result = await _import_preview(service, path.read_bytes())
        assert result["status"] == "succeeded"
        return preview

    preview = asyncio.run(activate())
    unit_warnings = [
        warning for warning in preview["summary"]["warnings"]
        if warning["code"] == "group_event_unit_conflicts"
    ]
    if price_usable:
        assert not unit_warnings
    else:
        assert unit_warnings[0]["source_rows"] == [12]
    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    with sqlite3.connect(service.repository.database_path) as connection:
        source_facts = json.loads(connection.execute(
            "SELECT source_facts_json FROM purchase_events ORDER BY source_row LIMIT 1"
        ).fetchone()[0])
    intent = ProductIntent(
        source_row_id="unit-conflict", source_text="Клапан тестовый", normalized_name="Клапан тестовый",
        article="ART-UNIT-1", unit="шт", model="", required_attributes={}, search_queries=[],
    )
    result = OneCHistoryProvider(service.repository).lookup(intent)

    assert source_facts["group_unit"] == "шт"
    assert source_facts["unit"] == event_unit
    assert event.price_usable is price_usable
    if price_usable:
        assert result.outcome == HistoryMatchOutcome.SAFE_MATCH
    else:
        assert result.outcome == HistoryMatchOutcome.REVIEW
        assert event.effective_unit_price_gross == Decimal("10")


def test_parser_v1_profile_bridge_maps_unique_warehouse_without_rewriting_profile(tmp_path):
    service = _make_service(tmp_path / "service")
    path = tmp_path / "legacy-profile.xlsx"
    payload = _flat_warehouse_xlsx_bytes(path)
    detected = detect_workbook(path)
    old_mapping = {key: value for key, value in detected["event_field_mapping"].items() if value is not None and key != "warehouse"}
    legacy = ImportProfile(
        name="Legacy parser profile", layout_type=detected["layout_type"],
        sheet_name=detected["sheet_name"], header_row=detected["header_row"],
        field_mapping=old_mapping, event_field_mapping=old_mapping,
        header_signature=detected["header_signature"], parser_version=1,
    )
    service.repository.save_profile(legacy)

    async def exercise():
        preview = await service.create_preview(_upload(payload), profile_id=legacy.profile_id)
        assert preview["mapping_required"] is False
        assert preview["event_field_mapping"]["warehouse"] == 8
        request = ImportMappingRequest(
            preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
            header_row=preview["header_row"], layout_type=preview["layout_type"],
            field_mapping=preview["field_mapping"],
            event_field_mapping=preview["event_field_mapping"],
            item_name_parse_strategy=preview["item_name_parse_strategy"],
        )
        return await service.import_confirmed(request)

    result = asyncio.run(exercise())
    assert result["status"] == "succeeded"
    saved = service.repository.profile(legacy.profile_id)
    assert saved is not None and saved.parser_version == 1
    assert "warehouse" not in saved.event_field_mapping
    with sqlite3.connect(service.repository.database_path) as connection:
        assert json.loads(connection.execute("SELECT optional_facts_json FROM purchase_events LIMIT 1").fetchone()[0])["warehouse"] == "Склад A"


@pytest.mark.parametrize("stored_warehouse", [None, 17])
def test_legacy_or_malformed_event_warehouse_is_display_only_and_does_not_block_price(tmp_path, stored_warehouse):
    service = _make_service(tmp_path / "service")
    payload = _flat_warehouse_xlsx_bytes(tmp_path / "legacy-warehouse.xlsx")
    asyncio.run(_import_preview(service, payload))
    with sqlite3.connect(service.repository.database_path) as connection:
        row = connection.execute("SELECT event_id, optional_facts_json FROM purchase_events ORDER BY source_row LIMIT 1").fetchone()
        optional = json.loads(row[1])
        if stored_warehouse is None:
            optional.pop("warehouse", None)
        else:
            optional["warehouse"] = stored_warehouse
        connection.execute(
            "UPDATE purchase_events SET optional_facts_json=? WHERE event_id=?",
            (json.dumps(optional, ensure_ascii=False, separators=(",", ":")), row[0]),
        )
        connection.commit()
    snapshot = service.repository.read_catalog_snapshot()
    event = min(snapshot.items[0].events, key=lambda item: item.source_row)
    assert event.warehouse == ""
    assert event.provenance_valid is True
    assert event.price_usable is True


def _hierarchical_rows(*, second_quantity=1):
    return [
        ["Прокладка, кг", None, None, None, None, None, None, None, None],
        # Use a locale-independent two-digit decimal; a textual 3-digit
        # suffix (for example "12,345") is intentionally treated as ambiguous.
        [None, "12,34", 2, "25.00", datetime(2026, 6, 23), "Поступление товаров и услуг №1", "Поставщик А", "Договор А", None],
        ["Прокладка, кг", None, None, None, None, None, None, None, None],
        [None, 2, second_quantity, 2, datetime(2026, 9, 22), "Авансовый отчет", None, None, None],
        ["Корректировка, шт", None, None, None, None, None, None, None, None],
        [None, None, 1, None, datetime(2026, 9, 22), "Корректировка поступления", None, None, None],
    ]


def _upload(payload: bytes, filename="history.xlsx"):
    return UploadFile(filename=filename, file=io.BytesIO(payload))


def _make_service(tmp_path: Path) -> OneCHistoryImportService:
    repository = OneCHistoryRepository(tmp_path / "data")
    service = OneCHistoryImportService(repository)
    service.temp_root = tmp_path / "temp"
    service.temp_root.mkdir()
    return service


def _p43_semantic_import_fingerprint(detected: dict, events: list) -> str:
    """Compute the accepted P4.3 fingerprint shape for a legacy snapshot."""
    layout_type = detected["layout_type"]
    event_mapping = OneCHistoryImportService._normalized_mapping(
        detected.get("event_field_mapping", detected.get("field_mapping"))
    )
    group_mapping = (
        OneCHistoryImportService._normalized_mapping(detected.get("group_field_mapping"))
        if layout_type == "hierarchical_grouped" else None
    )
    payload = {
        "sheet_name": detected["sheet_name"],
        "layout_type": layout_type,
        "group_header_row": detected.get("group_header_row") if layout_type == "hierarchical_grouped" else None,
        "event_header_row": detected.get("event_header_row") or detected.get("header_row"),
        "group_field_mapping": group_mapping,
        "event_field_mapping": event_mapping,
        "flat_field_mapping": event_mapping if layout_type == "flat" else None,
        "item_name_parse_strategy": detected["item_name_parse_strategy"],
        "group_header_signature": detected.get("group_header_signature") if layout_type == "hierarchical_grouped" else None,
        "event_header_signature": detected.get("event_header_signature") or detected.get("header_signature"),
        "parser_version": xlsx_import.PARSER_VERSION,
    }
    warehouse_rows = [
        [int(event.source_row), event.source_facts.get("warehouse")]
        for event in sorted(events, key=lambda item: int(item.source_row))
        if isinstance(getattr(event, "source_facts", None), dict)
    ]
    payload["event_warehouse_evidence_sha256"] = hashlib.sha256(json.dumps(
        warehouse_rows, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _import_preview(service: OneCHistoryImportService, payload: bytes, filename="history.xlsx", *, save_profile=False, profile_name=None):
    preview = await service.create_preview(_upload(payload, filename))
    request = ImportMappingRequest(
        preview_id=preview["preview_id"],
        sheet_name=preview["sheet_name"],
        header_row=preview["header_row"],
        layout_type=preview["layout_type"],
        field_mapping=preview["field_mapping"],
        item_name_parse_strategy=preview["item_name_parse_strategy"],
        save_profile=save_profile,
        profile_name=profile_name,
    )
    return preview, await service.import_confirmed(request)


def _read_row_ledger(repository: OneCHistoryRepository):
    connection = repository._connect()
    try:
        rows = [dict(row) for row in connection.execute(
            "SELECT * FROM source_row_ledger ORDER BY source_row"
        )]
        groups = [dict(row) for row in connection.execute(
            "SELECT * FROM source_groups ORDER BY group_number"
        )]
    finally:
        connection.close()
    return rows, groups


def test_successful_import_retains_original_xlsx_bytes_and_hash(tmp_path):
    service = _make_service(tmp_path / "store")
    payload = _xlsx_bytes(tmp_path / "source.xlsx", rows=_hierarchical_rows())

    _preview, result = asyncio.run(_import_preview(service, payload))

    assert result["status"] == "succeeded"
    source = result["active_import"]["original_source"]
    assert source["sha256"] == hashlib.sha256(payload).hexdigest()
    assert source["parser_version"] == result["active_import"]["parser_version"]
    assert source["size_bytes"] == len(payload)
    assert service.repository.read_original_source(source["sha256"]) == payload
    assert service.repository.has_valid_original_source(result["active_import"])
    assert "original_source" not in service.repository.public_status(include_audit=False)["active_import"]
    if os.name != "nt":
        source_path = service.repository._original_source_path(source["sha256"])
        assert stat.S_IMODE(service.repository.original_sources_root.stat().st_mode) == 0o700
        assert stat.S_IMODE(source_path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(source_path.stat().st_mode) == 0o400


@pytest.mark.parametrize("layout", ["grouped", "flat"])
def test_successful_snapshot_contains_source_row_ledger(tmp_path, layout):
    service = _make_service(tmp_path / layout)
    if layout == "grouped":
        payload = _xlsx_bytes(tmp_path / "grouped.xlsx", rows=_hierarchical_rows())
    else:
        payload = _flat_xlsx_bytes(tmp_path / "flat.xlsx", shift=2)

    _preview, result = asyncio.run(_import_preview(service, payload))

    assert result["status"] == "succeeded"
    active = service.repository.active_metadata()
    ledger = active["row_ledger"]
    assert ledger["version"] == xlsx_import.ROW_LEDGER_VERSION
    assert ledger["source_sha256"] == active["sha256"]
    assert ledger["sheet_name"] == active["sheet_name"]
    assert ledger["parser_version"] == active["parser_version"]
    assert len(ledger["interpretation_sha256"]) == 64
    rows, groups = _read_row_ledger(service.repository)
    assert len(rows) == ledger["row_count"]
    assert len(groups) == ledger["group_count"]
    assert all(len(row["evidence_sha256"]) == 64 for row in rows)
    assert service.repository.has_valid_row_ledger(active)


def test_grouped_row_ledger_covers_groups_events_gaps_totals_and_uncertainty(tmp_path):
    service = _make_service(tmp_path / "store")
    rows = [
        ["Клапан М-500, шт", None, None, None, None, None, None, None, None],
        [None, "12.50", 2, "25.00", datetime(2026, 6, 23), "Поступление №1", "Поставщик А", None, None],
        [None] * 9,
        ["Итого", None, None, "25.00", None, None, None, None, None],
        ["Шайба М8, шт", None, None, None, None, None, None, None, None],
        [None, "12abc34", 1, "12.00", datetime(2026, 6, 24), "Поступление №2", "Поставщик Б", None, None],
    ]
    payload = _xlsx_bytes(tmp_path / "grouped.xlsx", rows=rows)

    _preview, result = asyncio.run(_import_preview(service, payload))

    assert result["status"] == "succeeded"
    active = service.repository.active_metadata()
    ledger_rows, groups = _read_row_ledger(service.repository)
    by_row = {row["source_row"]: row for row in ledger_rows}
    assert {row: entry["role"] for row, entry in by_row.items()} == {
        1: "header", 2: "group", 3: "event", 5: "total", 6: "group", 7: "event",
    }
    assert 4 not in by_row
    assert by_row[5]["status"] == "ignored"
    assert by_row[7]["status"] == "uncertain"
    assert json.loads(by_row[7]["classification_basis_json"])["uncertainty_codes"] == [
        "invalid_or_ambiguous_numeric_value",
        "currency_missing",
        "operation_type_uncertain",
    ]
    assert by_row[3]["group_id"] == by_row[2]["group_id"]
    assert by_row[7]["group_id"] == by_row[6]["group_id"]
    assert [group["source_row"] for group in groups] == [2, 6]
    assert active["row_ledger"]["row_count"] == 6
    events = [event for item in service.repository.read_catalog_snapshot().items for event in item.events]
    assert len(events) == 2
    uncertain_event = next(event for event in events if event.source_row == 7)
    assert uncertain_event.price_usable is False
    assert uncertain_event.numeric_values_valid is False
    assert service.repository.has_valid_row_ledger(active)


def test_flat_row_ledger_covers_preamble_gaps_events_and_totals(tmp_path):
    service = _make_service(tmp_path / "store")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append(["Отчёт о закупках"])
    sheet.append(["Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС", "Сумма с НДС", "Контрагент"])
    sheet.append(["ITEM-1", "Шайба М8", "шт", 2, 5, 10, "Поставщик A"])
    sheet.append([None] * 7)
    sheet.append(["ITEM-2", "Клапан М-500", "шт", 3, 7, 21, "Поставщик B"])
    sheet.append([None, "Строка без признаков закупки", None, None, None, None, None])
    sheet.append([None, "Итого", None, None, None, 31, None])
    workbook_path = tmp_path / "flat.xlsx"
    workbook.save(workbook_path)
    payload = workbook_path.read_bytes()

    _preview, result = asyncio.run(_import_preview(service, payload))

    assert result["status"] == "succeeded"
    ledger_rows, groups = _read_row_ledger(service.repository)
    by_row = {row["source_row"]: row for row in ledger_rows}
    assert {row: entry["role"] for row, entry in by_row.items()} == {
        1: "preamble", 2: "header", 3: "event", 5: "event", 6: "uncertain", 7: "total",
    }
    assert 4 not in by_row
    assert by_row[1]["status"] == "ignored"
    assert by_row[6]["status"] == "uncertain"
    assert by_row[7]["status"] == "ignored"
    assert [group["source_row"] for group in groups] == [3, 5]
    events = [event for item in service.repository.read_catalog_snapshot().items for event in item.events]
    assert [event.source_row for event in events] == [3, 5]


@pytest.mark.parametrize("layout", ["flat", "grouped"])
def test_unmapped_only_data_row_is_kept_as_uncertain_with_coordinates(tmp_path, layout):
    service = _make_service(tmp_path / layout)
    if layout == "grouped":
        payload = _xlsx_bytes(
            tmp_path / "grouped-unmapped.xlsx",
            headers=[*HIERARCHICAL_HEADERS, "Пользовательская отметка"],
            rows=[
                ["Клапан М-500, шт", None, None, None, None, None, None, None, None, None],
                [None, "12.50", 2, "25.00", datetime(2026, 6, 23), "Поступление №1", "Поставщик А", None, None, None],
                [None] * 9 + ["Неизвестный реквизит"],
            ],
        )
        source_row = 4
    else:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "TDSheet"
        sheet.append([
            "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
            "Цена с НДС", "Сумма с НДС", "Контрагент", None, None,
            "Пользовательская отметка",
        ])
        sheet.append(["ITEM-1", "Шайба М8", "шт", 2, 5, 10, "Поставщик А"])
        sheet.append([None] * 9 + ["Неизвестный реквизит"])
        path = tmp_path / "flat-unmapped.xlsx"
        workbook.save(path)
        payload = path.read_bytes()
        source_row = 3

    _preview, result = asyncio.run(_import_preview(service, payload))

    assert result["status"] == "succeeded"
    ledger_rows, _groups = _read_row_ledger(service.repository)
    row = next(entry for entry in ledger_rows if entry["source_row"] == source_row)
    assert row["role"] == "uncertain"
    assert row["status"] == "uncertain"
    basis = json.loads(row["classification_basis_json"])
    assert basis["unmapped_cell_coordinates"] == [f"J{source_row}"]


def test_grouped_total_clears_context_before_following_event(tmp_path):
    service = _make_service(tmp_path / "store")
    baseline_payload = _xlsx_bytes(
        tmp_path / "baseline.xlsx",
        rows=[["Существующая позиция, шт", None, None, None, None, None, None, None, None],
              [None, "2.00", 1, "2.00", datetime(2026, 6, 20), "Поступление №0", "Поставщик 0", None, None]],
    )
    _preview, baseline = asyncio.run(_import_preview(service, baseline_payload))
    old_snapshot = service.repository.database_path.read_bytes()

    invalid_payload = _xlsx_bytes(
        tmp_path / "grouped-event-after-total.xlsx",
        rows=[
            ["Клапан М-500, шт", None, None, None, None, None, None, None, None],
            [None, "12.50", 2, "25.00", datetime(2026, 6, 23), "Поступление №1", "Поставщик А", None, None],
            ["Итого", None, None, "25.00", None, None, None, None, None],
            [None, "13.00", 1, "13.00", datetime(2026, 6, 24), "Поступление №2", "Поставщик Б", None, None],
        ],
    )

    with pytest.raises(OneCImportError, match="Строка 5: найдено событие закупки без предшествующей группы"):
        asyncio.run(_import_preview(service, invalid_payload))

    assert service.repository.database_path.read_bytes() == old_snapshot
    active = service.repository.active_metadata()
    assert active["sha256"] == baseline["active_import"]["sha256"]


def test_flat_repeated_header_is_ledgered_as_header_not_purchase(tmp_path):
    service = _make_service(tmp_path / "store")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Контрагент",
    ]
    sheet.append(headers)
    sheet.append(["ITEM-1", "Шайба М8", "шт", 2, 5, 10, "Поставщик А"])
    sheet.append([None] * len(headers))
    sheet.append(headers)
    sheet.append(["ITEM-2", "Клапан М-500", "шт", 1, 7, 7, "Поставщик Б"])
    path = tmp_path / "repeated-flat-header.xlsx"
    workbook.save(path)

    _preview, result = asyncio.run(_import_preview(service, path.read_bytes()))

    assert result["status"] == "succeeded"
    ledger_rows, _groups = _read_row_ledger(service.repository)
    repeated_header = next(row for row in ledger_rows if row["source_row"] == 4)
    assert repeated_header["role"] == "header"
    assert json.loads(repeated_header["classification_basis_json"])["rule"] == "confirmed_section_header"
    events = [event for item in service.repository.read_catalog_snapshot().items for event in item.events]
    assert [event.source_row for event in events] == [2, 5]
    first_event_basis = json.loads(next(row for row in ledger_rows if row["source_row"] == 2)["classification_basis_json"])
    repeated_header_basis = json.loads(repeated_header["classification_basis_json"])
    second_event_basis = json.loads(next(row for row in ledger_rows if row["source_row"] == 5)["classification_basis_json"])
    assert first_event_basis["section_id"] != repeated_header_basis["section_id"]
    assert repeated_header_basis["section_id"] == second_event_basis["section_id"]


def test_two_level_repeated_header_pair_starts_a_new_group_section(tmp_path):
    service = _make_service(tmp_path / "store")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    group_headers = ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None]
    event_headers = ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор"]
    for row_number, values in (
        (1, group_headers),
        (2, event_headers),
        (3, ["Шайба М8", "ITEM-1", "шт", None, None, None, None]),
        (4, [5, 2, 10, datetime(2026, 6, 23), "Поступление №1", "Поставщик А", "Договор А"]),
        (5, group_headers),
        (6, event_headers),
        (7, ["Клапан М-500", "ITEM-2", "шт", None, None, None, None]),
        (8, [7, 1, 7, datetime(2026, 6, 24), "Поступление №2", "Поставщик Б", "Договор Б"]),
    ):
        sheet.append(values)
    path = tmp_path / "repeated-two-level-header.xlsx"
    workbook.save(path)

    _preview, result = asyncio.run(_import_preview(service, path.read_bytes()))

    assert result["status"] == "succeeded"
    ledger_rows, groups = _read_row_ledger(service.repository)
    by_row = {row["source_row"]: row for row in ledger_rows}
    assert by_row[5]["role"] == by_row[6]["role"] == "header"
    assert [group["source_row"] for group in groups] == [3, 7]
    snapshot = service.repository.read_catalog_snapshot()
    events = {event.source_row: event for item in snapshot.items for event in item.events}
    assert sorted(events) == [4, 8]
    display_names = {item.item_id: item.display_name for item in snapshot.items}
    assert display_names[events[4].item_id] == "Шайба М8"
    assert display_names[events[8].item_id] == "Клапан М-500"


def test_two_level_repeated_header_cannot_reuse_prior_group_context(tmp_path):
    service = _make_service(tmp_path / "store")
    baseline_payload = _two_level_xlsx_bytes(tmp_path / "baseline-two-level.xlsx")
    _preview, baseline = asyncio.run(_import_preview(service, baseline_payload))
    old_snapshot = service.repository.database_path.read_bytes()

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    group_headers = ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None]
    event_headers = ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор"]
    for values in (
        group_headers,
        event_headers,
        ["Шайба М8", "ITEM-1", "шт", None, None, None, None],
        [5, 2, 10, datetime(2026, 6, 23), "Поступление №1", "Поставщик А", "Договор А"],
        group_headers,
        event_headers,
        [None, 2, 10, datetime(2026, 6, 24), "Поступление №2", "Поставщик Б", "Договор Б"],
    ):
        sheet.append(values)
    path = tmp_path / "event-after-repeated-header-without-group.xlsx"
    workbook.save(path)

    with pytest.raises(OneCImportError, match="Строка 7: найдено событие закупки без предшествующей группы"):
        asyncio.run(_import_preview(service, path.read_bytes()))

    assert service.repository.database_path.read_bytes() == old_snapshot
    assert service.repository.active_metadata()["sha256"] == baseline["active_import"]["sha256"]


def test_unknown_row_closes_group_context_before_following_event(tmp_path):
    service = _make_service(tmp_path / "store")
    baseline_payload = _two_level_xlsx_bytes(tmp_path / "baseline-two-level.xlsx")
    _preview, baseline = asyncio.run(_import_preview(service, baseline_payload))
    old_snapshot = service.repository.database_path.read_bytes()
    invalid_payload = _xlsx_bytes(
        tmp_path / "event-after-unknown-row.xlsx",
        headers=[*HIERARCHICAL_HEADERS, "Пользовательская отметка"],
        rows=[
            ["Клапан М-500, шт", None, None, None, None, None, None, None, None, None],
            [None, "12.50", 2, "25.00", datetime(2026, 6, 23), "Поступление №1", "Поставщик А", None, None, None],
            [None] * 9 + ["Неизвестный реквизит"],
            [None, "13.00", 1, "13.00", datetime(2026, 6, 24), "Поступление №2", "Поставщик Б", None, None, None],
        ],
    )

    with pytest.raises(OneCImportError, match="Строка 5: найдено событие закупки без предшествующей группы"):
        asyncio.run(_import_preview(service, invalid_payload))

    assert service.repository.database_path.read_bytes() == old_snapshot
    assert service.repository.active_metadata()["sha256"] == baseline["active_import"]["sha256"]


def test_flat_purchase_without_identity_does_not_inherit_previous_purchase(tmp_path):
    service = _make_service(tmp_path / "store")
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент",
    ]
    baseline_payload = _xlsx_bytes(
        tmp_path / "baseline-flat.xlsx",
        headers=headers,
        rows=[["BASELINE", "Исходный товар", "шт", 1, 4, 4, datetime(2026, 6, 22), "Поступление №0", "Поставщик 0"]],
    )
    baseline_preview, baseline = asyncio.run(_import_preview(
        service, baseline_payload, save_profile=True, profile_name="Flat P2.1 F1",
    ))
    assert baseline_preview["layout_type"] == "flat"
    old_snapshot = service.repository.database_path.read_bytes()

    invalid_payload = _xlsx_bytes(
        tmp_path / "unidentified-flat-purchase.xlsx",
        headers=headers,
        rows=[
            ["ITEM-A", "Товар A", "шт", 2, 100, 200, datetime(2026, 6, 23), "Поступление №1", "Поставщик А"],
            [None, None, None, 5, 250, 1250, datetime(2026, 6, 24), "Поступление №2", "Поставщик Б"],
        ],
    )

    preview = asyncio.run(service.create_preview(_upload(invalid_payload)))
    assert preview["layout_type"] == "flat"
    with pytest.raises(OneCImportError, match="Строка 3"):
        request = ImportMappingRequest(
            preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
            header_row=preview["header_row"], layout_type=preview["layout_type"],
            field_mapping=preview["field_mapping"],
            item_name_parse_strategy=preview["item_name_parse_strategy"],
        )
        asyncio.run(service.import_confirmed(request))

    assert service.repository.database_path.read_bytes() == old_snapshot
    active = service.repository.active_metadata()
    assert active["sha256"] == baseline["active_import"]["sha256"]


def test_flat_sections_with_reordered_headers_use_confirmed_section_mapping(tmp_path):
    service = _make_service(tmp_path / "store")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент",
    ])
    sheet.append([
        "ITEM-A", "Клапан A", "шт", 2, 100, 200,
        datetime(2026, 7, 1), "Поступление №1", "Поставщик A",
    ])
    sheet.append([None] * 9)
    sheet.append([
        "Дата документа", "Документ прихода", "Контрагент", "Код номенклатуры",
        "Наименование", "Ед. изм.", "Количество", "Цена с НДС", "Сумма с НДС", "Склад", "Валюта",
    ])
    sheet.append([
        datetime(2026, 7, 2), "Поступление №2", "Поставщик B", "ITEM-B",
        "Клапан B", "шт", 1, 50, 50, "Склад B", "RUB",
    ])
    path = tmp_path / "flat-multiple-sections-reordered.xlsx"
    workbook.save(path)

    preview, result = asyncio.run(_import_preview(service, path.read_bytes()))

    assert result["status"] == "succeeded"
    assert preview["header_row"] == 1
    ledger_rows, _groups = _read_row_ledger(service.repository)
    by_row = {row["source_row"]: row for row in ledger_rows}
    assert by_row[4]["role"] == "header"
    snapshot = service.repository.read_catalog_snapshot()
    events = {event.source_row: event for item in snapshot.items for event in item.events}
    assert sorted(events) == [2, 5]
    display_names = {item.item_id: item.display_name for item in snapshot.items}
    assert display_names[events[2].item_id] == "Клапан A"
    assert display_names[events[5].item_id] == "Клапан B"
    assert str(events[2].amount_gross) == "200"
    assert str(events[5].amount_gross) == "50"
    section_a = json.loads(by_row[2]["classification_basis_json"]).get("section_id")
    section_b_header = json.loads(by_row[4]["classification_basis_json"]).get("section_id")
    section_b_event = json.loads(by_row[5]["classification_basis_json"]).get("section_id")
    assert section_a and section_b_header and section_b_header == section_b_event
    assert section_a != section_b_header


@pytest.mark.parametrize(
    ("currency", "expected_code"),
    [("RUB", "RUB"), ("USD", "USD"), ("EUR", "EUR"), (" USD ", "USD")],
)
def test_import_currency_is_normalized_with_source_and_ledger_provenance(
    tmp_path, currency, expected_code,
):
    service = _make_service(tmp_path / expected_code)
    headers = [*_operation_import_headers(), "Валюта"]
    payload = _xlsx_bytes(
        tmp_path / f"currency-{currency}.xlsx",
        headers=headers,
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1",
            currency,
        ]],
    )
    asyncio.run(_import_preview(service, payload))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert event.currency_source_value == currency
    assert event.currency_code == expected_code
    assert event.currency_status == "confirmed"
    assert event.currency_basis == "currency_column"
    ledger_rows, _groups = _read_row_ledger(service.repository)
    ledger = next(row for row in ledger_rows if row["source_row"] == event.source_row)
    basis = json.loads(ledger["classification_basis_json"])
    assert basis["currency_source_value"] == currency
    assert basis["currency_code"] == expected_code
    assert basis["currency_basis"] == "currency_column"

    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.SAFE_MATCH
    assert result.selected_offer.currency == expected_code


def test_currency_suffix_is_confirmed_without_a_currency_column(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "ruble-suffix.xlsx",
        headers=_operation_import_headers(),
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, "10 руб.", "20 руб.", datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1",
        ]],
    )
    asyncio.run(_import_preview(service, payload))

    event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert event.currency_status == "confirmed"
    assert event.currency_code == "RUB"
    assert event.currency_basis == "price_amount_suffix_agreement"
    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.SAFE_MATCH
    assert result.selected_offer.currency == "RUB"


def test_unknown_currency_is_retained_but_cannot_expose_a_safe_price(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "unknown-currency.xlsx",
        headers=[*_operation_import_headers(), "Валюта"],
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1",
            "USD/RUB?",
        ]],
    )
    asyncio.run(_import_preview(service, payload))

    event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert event.currency_source_value == "USD/RUB?"
    assert event.currency_status == "uncertain"
    assert event.currency_code == ""
    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None
    assert result.candidates[0].price is None


def test_group_currency_is_inherited_only_when_event_currency_is_absent(tmp_path):
    service = _make_service(tmp_path / "service")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Номенклатура, ед. изм.", "Ед. изм.", None, None, None, None, None, "Валюта"]),
        (10, ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Артикул", None]),
        (11, ["Клапан М-500, шт", "шт", None, None, None, None, None, "RUB"]),
        (12, [10, 2, 20, datetime(2026, 8, 1), "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1", None]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook_path = tmp_path / "group-inherited-currency.xlsx"
    workbook.save(workbook_path)
    asyncio.run(_import_preview(service, workbook_path.read_bytes()))

    event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert event.currency_source_value is None
    assert event.group_currency_source_value == "RUB"
    assert event.currency_status == "confirmed"
    assert event.currency_code == "RUB"
    assert event.currency_basis == "group_currency_inherited"


def test_reimport_keeps_currency_provenance_and_semantic_snapshot_version(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "currency-idempotency.xlsx",
        headers=[*_operation_import_headers(), "Валюта"],
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1", "EUR",
        ]],
    )
    _first_preview, first_result = asyncio.run(_import_preview(service, payload))
    first_version = service.repository.catalog_version()
    _second_preview, second_result = asyncio.run(_import_preview(service, payload))

    assert first_result["status"] == "succeeded"
    assert second_result["status"] in {"succeeded", "already_active"}
    assert service.repository.catalog_version() == first_version
    event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert event.currency_source_value == "EUR"
    assert event.currency_code == "EUR"
    assert event.currency_status == "confirmed"


def test_missing_currency_is_not_assumed_to_be_rub(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "missing-currency.xlsx",
        headers=[*_operation_import_headers(), "Валюта"],
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1",
            None,
        ]],
    )
    asyncio.run(_import_preview(service, payload))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert event.currency == ""
    assert event.currency_status == "missing"
    assert event.currency_code == ""
    assert event.currency_basis == "no_currency_evidence"
    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None
    assert result.candidates[0].currency == ""
    assert result.candidates[0].price is None


def test_currency_column_conflicting_with_price_suffix_is_review_only(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "currency-conflict.xlsx",
        headers=[*_operation_import_headers(), "Валюта"],
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, "10 руб.", "20 руб.", datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1",
            "USD",
        ]],
    )
    asyncio.run(_import_preview(service, payload))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert event.reported_unit_price_gross == Decimal("10")
    assert event.amount_gross == Decimal("20")
    assert event.currency_source_value == "USD"
    assert event.currency_status == "conflict"
    assert event.currency_code == ""
    assert event.currency_basis == "currency_column_price_suffix_conflict"
    assert event.currency_evidence == (
        ("currency", "USD", "USD"),
        ("reported_unit_price_gross", "10 руб.", "RUB"),
        ("amount_gross", "20 руб.", "RUB"),
    )
    ledger_rows, _groups = _read_row_ledger(service.repository)
    ledger = next(row for row in ledger_rows if row["source_row"] == event.source_row)
    basis = json.loads(ledger["classification_basis_json"])
    assert basis["currency_status"] == "conflict"
    assert basis["currency_source_value"] == "USD"
    assert basis["currency_basis"] == "currency_column_price_suffix_conflict"
    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None
    assert result.candidates[0].price is None


def test_group_and_event_currency_conflict_is_not_resolved_by_inheritance(tmp_path):
    service = _make_service(tmp_path / "service")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Номенклатура, ед. изм.", "Ед. изм.", None, None, None, None, None, "Валюта"]),
        (10, ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Артикул", "Валюта"]),
        (11, ["Клапан М-500, шт", "шт", None, None, None, None, None, "RUB"]),
        (12, [10, 2, 20, datetime(2026, 8, 1), "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1", "USD"]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook_path = tmp_path / "group-event-currency-conflict.xlsx"
    workbook.save(workbook_path)
    asyncio.run(_import_preview(service, workbook_path.read_bytes()))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert event.currency_source_value == "USD"
    assert event.group_currency_source_value == "RUB"
    assert event.currency_status == "conflict"
    assert event.currency_code == ""
    assert event.currency_basis == "group_event_currency_conflict"
    assert (event.quantity, event.amount_gross, event.reported_unit_price_gross) == (
        Decimal("2"), Decimal("20"), Decimal("10"),
    )
    ledger_rows, _groups = _read_row_ledger(service.repository)
    ledger = next(row for row in ledger_rows if row["source_row"] == event.source_row)
    basis = json.loads(ledger["classification_basis_json"])
    assert basis["currency_source_value"] == "USD"
    assert basis["group_currency_source_value"] == "RUB"
    assert basis["currency_status"] == "conflict"
    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None


@pytest.mark.parametrize(
    ("price_header", "amount_header", "vat_rate", "expected_status", "expected_basis"),
    [
        ("Цена с НДС", "Сумма с НДС", "20%", "confirmed", "gross_including_vat"),
        ("Цена без НДС", "Сумма без НДС", "20%", "confirmed", "net_excluding_vat"),
        ("Цена", "Сумма", "20%", "unknown", "unknown"),
        ("reported_unit_price_gross", "amount_gross", "20%", "unknown", "unknown"),
    ],
)
def test_tax_basis_comes_from_selected_price_header_and_preserves_rate(
    tmp_path, price_header, amount_header, vat_rate, expected_status, expected_basis,
):
    service = _make_service(tmp_path / expected_basis)
    headers = [*_operation_import_headers(), "Валюта", "Ставка НДС"]
    headers[4] = price_header
    headers[5] = amount_header
    payload = _xlsx_bytes(
        tmp_path / f"tax-basis-{expected_basis}.xlsx",
        headers=headers,
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1",
            "RUB", vat_rate,
        ]],
    )
    _preview, result = _import_tax_basis_workbook(service, payload, headers)
    assert result["status"] == "succeeded"

    event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert event.tax_basis_status == expected_status
    assert event.tax_basis == expected_basis
    assert event.reported_unit_price_header == price_header
    assert event.amount_header == amount_header
    assert event.vat_rate_source_value == vat_rate
    assert event.vat_rate_header == "Ставка НДС"
    assert (event.reported_unit_price_gross, event.amount_gross) == (Decimal("10"), Decimal("20"))

    ledger_rows, _groups = _read_row_ledger(service.repository)
    ledger = next(row for row in ledger_rows if row["source_row"] == event.source_row)
    basis = json.loads(ledger["classification_basis_json"])
    assert basis["reported_unit_price_header"] == price_header
    assert basis["amount_header"] == amount_header
    assert basis["vat_rate_source_value"] == vat_rate
    assert basis["tax_basis"] == expected_basis
    assert ledger["status"] == ("interpreted" if expected_status == "confirmed" else "uncertain")
    assert service.repository.active_metadata()["price_basis"] == expected_basis

    lookup = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    if expected_basis == "gross_including_vat":
        assert lookup.outcome == HistoryMatchOutcome.SAFE_MATCH
        assert lookup.selected_offer.price == Decimal("10")
    else:
        assert lookup.outcome == HistoryMatchOutcome.REVIEW
        assert lookup.selected_offer is None
        assert lookup.candidates[0].price is None
        assert lookup.candidates[0].data_provenance["tax_basis"] == expected_basis


@pytest.mark.parametrize(
    ("price_header", "amount_header", "vat_rate", "expected_basis"),
    [
        ("Цена с НДС", "Сумма без НДС", "20%", "price_amount_header_conflict"),
        ("Цена с НДС", "Сумма с НДС", "Без НДС", "price_header_vat_status_conflict"),
    ],
)
def test_conflicting_tax_signals_are_uncertain_and_not_safe(
    tmp_path, price_header, amount_header, vat_rate, expected_basis,
):
    service = _make_service(tmp_path / expected_basis)
    headers = [*_operation_import_headers(), "Валюта", "Ставка НДС"]
    headers[4] = price_header
    headers[5] = amount_header
    payload = _xlsx_bytes(
        tmp_path / f"tax-conflict-{expected_basis}.xlsx",
        headers=headers,
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1",
            "RUB", vat_rate,
        ]],
    )
    _preview, result = _import_tax_basis_workbook(service, payload, headers)
    assert result["status"] == "succeeded"

    event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert event.tax_basis_status == "conflict"
    assert event.tax_basis == "unknown"
    assert event.tax_basis_basis == expected_basis
    assert (event.reported_unit_price_gross, event.amount_gross) == (Decimal("10"), Decimal("20"))
    lookup = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert lookup.outcome == HistoryMatchOutcome.REVIEW
    assert lookup.selected_offer is None
    assert lookup.candidates[0].price is None


def test_tax_basis_provenance_survives_semantic_reimport(tmp_path):
    service = _make_service(tmp_path / "service")
    headers = [*_operation_import_headers(), "Валюта", "Ставка НДС"]
    payload = _xlsx_bytes(
        tmp_path / "tax-basis-idempotency.xlsx",
        headers=headers,
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1",
            "RUB", "20%",
        ]],
    )
    _first_preview, first_result = _import_tax_basis_workbook(service, payload, headers)
    first_version = service.repository.catalog_version()
    _second_preview, second_result = _import_tax_basis_workbook(service, payload, headers)

    assert first_result["status"] == "succeeded"
    assert second_result["status"] == "already_active"
    assert service.repository.catalog_version() == first_version
    event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert event.tax_basis_status == "confirmed"
    assert event.tax_basis == "gross_including_vat"
    assert event.vat_rate_source_value == "20%"


@pytest.mark.parametrize(
    ("group_vat_rate", "price_header", "amount_header", "expected_status", "expected_basis"),
    [
        ("Без НДС", "Цена с НДС", "Сумма с НДС", "conflict", "unknown"),
        ("С НДС", "Цена с НДС", "Сумма с НДС", "confirmed", "gross_including_vat"),
        ("20%", "Цена", "Сумма", "unknown", "unknown"),
    ],
)
def test_group_vat_status_is_compared_with_detail_tax_headers(
    tmp_path, group_vat_rate, price_header, amount_header, expected_status, expected_basis,
):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None, None, "Ставка НДС", "Артикул", None]),
        (10, [price_header, "Количество", amount_header, "Дата документа", "Документ прихода", "Контрагент", "Договор", "Тип документа", None, None, "Валюта"]),
        (11, ["Клапан М-500", "OP-1", "шт", None, None, None, None, None, group_vat_rate, "ART-OP-1", None]),
        (12, [10, 2, 20, datetime(2026, 8, 1), "Поступление товаров и услуг №1", "Поставщик", "Договор", "Поступление товаров и услуг", None, None, "RUB"]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    path = tmp_path / f"group-vat-{expected_status}.xlsx"
    workbook.save(path)
    service = _make_service(tmp_path / f"service-{expected_status}")

    _preview, result = asyncio.run(_import_preview(service, path.read_bytes()))

    assert result["status"] == "succeeded"
    event = service.repository.read_catalog_snapshot().items[0].events[0]
    assert event.tax_basis_status == expected_status
    assert event.tax_basis == expected_basis
    assert event.tax_basis_basis == (
        "group_event_vat_status_conflict" if expected_status == "conflict"
        else "explicit_matching_source_tax_evidence" if expected_status == "confirmed"
        else "tax_basis_not_explicit_or_incomplete"
    )
    tax_evidence = dict(event.tax_basis_evidence)
    assert tax_evidence["group_vat_rate_source_value"] == group_vat_rate
    assert (event.reported_unit_price_gross, event.amount_gross) == (Decimal("10"), Decimal("20"))

    ledger_rows, _groups = _read_row_ledger(service.repository)
    ledger = next(row for row in ledger_rows if row["source_row"] == event.source_row)
    basis = json.loads(ledger["classification_basis_json"])
    assert basis["tax_basis_status"] == expected_status
    assert basis["group_vat_rate_source_value"] == group_vat_rate
    assert ledger["status"] == ("interpreted" if expected_status == "confirmed" else "uncertain")

    lookup = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    if expected_status != "confirmed":
        assert lookup.outcome == HistoryMatchOutcome.REVIEW
        assert lookup.selected_offer is None
        assert lookup.candidates[0].price is None
    else:
        assert lookup.outcome == HistoryMatchOutcome.SAFE_MATCH
        assert lookup.selected_offer.price == Decimal("10")


def test_early_valid_section_is_not_hidden_by_later_complete_header(tmp_path):
    service = _make_service(tmp_path / "store")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Ставка НДС", "Валюта", "Склад",
        "Организация", "Комментарий",
    ])
    sheet.append([
        "ITEM-A", "Клапан A", "шт", 2, 100, 200, "20%", "RUB", "Склад A",
        "Организация A", "Первая секция",
    ])
    sheet.append([None] * 11)
    sheet.append([
        "Дата документа", "Документ прихода", "Контрагент", "Код номенклатуры",
        "Наименование", "Количество", "Цена с НДС", "Сумма с НДС",
    ])
    sheet.append([
        datetime(2026, 7, 2), "Поступление №2", "Поставщик B", "ITEM-B",
        "Клапан B", 1, 50, 50,
    ])
    path = tmp_path / "early-section-without-document-context.xlsx"
    workbook.save(path)

    preview, result = asyncio.run(_import_preview(service, path.read_bytes()))

    assert result["status"] == "succeeded"
    ledger_rows, _groups = _read_row_ledger(service.repository)
    by_row = {row["source_row"]: row for row in ledger_rows}
    snapshot = service.repository.read_catalog_snapshot()
    events = {event.source_row: event for item in snapshot.items for event in item.events}
    assert sorted(events) == [2, 5]
    assert preview["header_row"] == 1
    assert by_row[1]["role"] == by_row[4]["role"] == "header"
    display_names = {item.item_id: item.display_name for item in snapshot.items}
    assert display_names[events[2].item_id] == "Клапан A"
    assert display_names[events[5].item_id] == "Клапан B"
    assert str(events[2].amount_gross) == "200"
    assert str(events[5].amount_gross) == "50"
    first_section = json.loads(by_row[2]["classification_basis_json"])["section_id"]
    second_section = json.loads(by_row[4]["classification_basis_json"])["section_id"]
    assert first_section != second_section


def test_weak_early_header_before_complete_section_refuses_without_snapshot_loss(tmp_path):
    service = _make_service(tmp_path / "store")
    baseline_payload = _flat_xlsx_bytes(tmp_path / "baseline-flat.xlsx")
    _preview, baseline = asyncio.run(_import_preview(service, baseline_payload))
    old_snapshot = service.repository.database_path.read_bytes()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append(["Наименование", "Количество"])
    sheet.append(["Ранняя секция", 2])
    sheet.append([None] * 8)
    sheet.append([
        "Дата документа", "Документ прихода", "Контрагент", "Код номенклатуры",
        "Наименование", "Количество", "Цена с НДС", "Сумма с НДС",
    ])
    sheet.append([
        datetime(2026, 7, 2), "Поступление №2", "Поставщик B", "ITEM-B",
        "Клапан B", 1, 50, 50,
    ])
    path = tmp_path / "weak-early-header-before-complete-section.xlsx"
    workbook.save(path)

    preview = asyncio.run(service.create_preview(_upload(path.read_bytes())))
    assert preview["mapping_required"] is True
    request = ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
        header_row=preview["header_row"], layout_type=preview["layout_type"],
        field_mapping=preview["field_mapping"],
        item_name_parse_strategy=preview["item_name_parse_strategy"],
    )
    with pytest.raises(OneCImportError):
        asyncio.run(service.import_confirmed(request))

    assert service.repository.database_path.read_bytes() == old_snapshot
    assert service.repository.active_metadata()["sha256"] == baseline["active_import"]["sha256"]


def test_two_level_sections_with_reordered_headers_keep_section_mappings(tmp_path):
    service = _make_service(tmp_path / "store")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    group_headers_a = ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None]
    event_headers_a = ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор"]
    group_headers_b = ["Код номенклатуры", "Ед. изм.", "Номенклатура, ед. изм.", None, None, None, None]
    event_headers_b = ["Документ прихода", "Контрагент", "Дата документа", "Сумма с НДС", "Количество", "Цена с НДС", "Договор", "Склад"]
    for values in (
        group_headers_a,
        event_headers_a,
        ["Шайба A", "ITEM-A", "шт", None, None, None, None],
        [100, 2, 200, datetime(2026, 7, 1), "Поступление №1", "Поставщик A", "Договор A"],
        [None] * 8,
        group_headers_b,
        event_headers_b,
        ["ITEM-B", "шт", "Клапан B", None, None, None, None, None],
        ["Поступление №2", "Поставщик B", datetime(2026, 7, 2), 50, 1, 50, "Договор B", "Склад B"],
    ):
        sheet.append(values)
    path = tmp_path / "two-level-multiple-sections-reordered.xlsx"
    workbook.save(path)

    preview, result = asyncio.run(_import_preview(service, path.read_bytes()))

    assert result["status"] == "succeeded"
    assert preview["group_header_row"] == 1
    assert preview["event_header_row"] == 2
    ledger_rows, groups = _read_row_ledger(service.repository)
    by_row = {row["source_row"]: row for row in ledger_rows}
    assert by_row[6]["role"] == by_row[7]["role"] == "header"
    assert [group["source_row"] for group in groups] == [3, 8]
    snapshot = service.repository.read_catalog_snapshot()
    events = {event.source_row: event for item in snapshot.items for event in item.events}
    assert sorted(events) == [4, 9]
    display_names = {item.item_id: item.display_name for item in snapshot.items}
    assert display_names[events[4].item_id] == "Шайба A"
    assert display_names[events[9].item_id] == "Клапан B"
    assert str(events[4].amount_gross) == "200"
    assert str(events[9].amount_gross) == "50"
    section_a = json.loads(by_row[4]["classification_basis_json"]).get("section_id")
    section_b_group = json.loads(by_row[6]["classification_basis_json"]).get("section_id")
    section_b_event_header = json.loads(by_row[7]["classification_basis_json"]).get("section_id")
    section_b_purchase = json.loads(by_row[9]["classification_basis_json"]).get("section_id")
    assert section_a != section_b_group
    assert section_b_group == section_b_event_header == section_b_purchase


def test_ambiguous_new_section_headers_refuse_without_replacing_snapshot(tmp_path):
    service = _make_service(tmp_path / "store")
    baseline_payload = _flat_xlsx_bytes(tmp_path / "baseline-flat.xlsx")
    _preview, baseline = asyncio.run(_import_preview(service, baseline_payload))
    old_snapshot = service.repository.database_path.read_bytes()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент",
    ])
    sheet.append(["ITEM-A", "Клапан A", "шт", 2, 100, 200, datetime(2026, 7, 1), "Поступление №1", "Поставщик A"])
    sheet.append([None] * 10)
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Кол-во",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент",
    ])
    sheet.append(["ITEM-B", "Клапан B", "шт", 1, 1, 50, 50, datetime(2026, 7, 2), "Поступление №2", "Поставщик B"])
    path = tmp_path / "ambiguous-new-section.xlsx"
    workbook.save(path)

    with pytest.raises(OneCImportError, match="Строка 4: заголовки секции неоднозначны"):
        asyncio.run(_import_preview(service, path.read_bytes()))

    assert service.repository.database_path.read_bytes() == old_snapshot
    assert service.repository.active_metadata()["sha256"] == baseline["active_import"]["sha256"]


def test_unknown_new_section_headers_refuse_without_replacing_snapshot(tmp_path):
    service = _make_service(tmp_path / "store")
    baseline_payload = _flat_xlsx_bytes(tmp_path / "baseline-flat.xlsx")
    _preview, baseline = asyncio.run(_import_preview(service, baseline_payload))
    old_snapshot = service.repository.database_path.read_bytes()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент",
    ])
    sheet.append(["ITEM-A", "Клапан A", "шт", 2, 100, 200, datetime(2026, 7, 1), "Поступление №1", "Поставщик A"])
    sheet.append([None] * 8)
    sheet.append([
        "Дата документа", "Документ прихода", "Контрагент", "Номер изделия",
        "Ед. изм.", "Количество", "Цена с НДС", "Сумма с НДС",
    ])
    sheet.append([datetime(2026, 7, 2), "Поступление №2", "Поставщик B", "ITEM-B", "шт", 1, 50, 50])
    path = tmp_path / "unknown-new-section.xlsx"
    workbook.save(path)

    with pytest.raises(OneCImportError, match="Строка 4: заголовки секции неизвестны"):
        asyncio.run(_import_preview(service, path.read_bytes()))

    assert service.repository.database_path.read_bytes() == old_snapshot
    assert service.repository.active_metadata()["sha256"] == baseline["active_import"]["sha256"]


def test_changed_two_level_section_clears_group_context_before_events(tmp_path):
    service = _make_service(tmp_path / "store")
    baseline_payload = _two_level_xlsx_bytes(tmp_path / "baseline-two-level.xlsx")
    _preview, baseline = asyncio.run(_import_preview(service, baseline_payload))
    old_snapshot = service.repository.database_path.read_bytes()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    group_headers_a = ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None]
    event_headers_a = ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор"]
    group_headers_b = ["Код номенклатуры", "Ед. изм.", "Номенклатура, ед. изм.", None, None, None, None]
    event_headers_b = ["Документ прихода", "Контрагент", "Дата документа", "Сумма с НДС", "Количество", "Цена с НДС", "Договор"]
    for values in (
        group_headers_a,
        event_headers_a,
        ["Шайба A", "ITEM-A", "шт", None, None, None, None],
        [100, 2, 200, datetime(2026, 7, 1), "Поступление №1", "Поставщик A", "Договор A"],
        [None] * 7,
        group_headers_b,
        event_headers_b,
        ["Поступление №2", "Поставщик B", datetime(2026, 7, 2), 50, 1, 50, "Договор B"],
    ):
        sheet.append(values)
    path = tmp_path / "changed-section-without-new-group.xlsx"
    workbook.save(path)

    with pytest.raises(OneCImportError, match="Строка 8: найдено событие закупки без предшествующей группы"):
        asyncio.run(_import_preview(service, path.read_bytes()))

    assert service.repository.database_path.read_bytes() == old_snapshot
    assert service.repository.active_metadata()["sha256"] == baseline["active_import"]["sha256"]


def test_nested_groups_keep_parent_path_and_subtotals_in_row_ledger(tmp_path):
    service = _make_service(tmp_path / "store")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    group_headers = ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None]
    event_headers = ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор"]
    for values in (
        group_headers,
        event_headers,
        ["Раздел: Крепёж", None, None, None, None, None, None],
        ["Подгруппа: Шайбы", None, None, None, None, None, None],
        ["Шайба М8", "SKU-8", "шт", None, None, None, None],
        [10, 2, 20, datetime(2026, 8, 1), "Поступление №1", "Поставщик A", "Договор A"],
        ["Итого по подгруппе", None, None, None, None, None, None],
        ["Подгруппа: Шайбы оцинкованные", None, None, None, None, None, None],
        ["Шайба М8", "SKU-8", "шт", None, None, None, None],
        [12, 1, 12, datetime(2026, 8, 2), "Поступление №2", "Поставщик B", "Договор B"],
    ):
        sheet.append(values)
    path = tmp_path / "nested-groups.xlsx"
    workbook.save(path)

    _preview, result = asyncio.run(_import_preview(service, path.read_bytes()))

    assert result["status"] == "succeeded"
    ledger_rows, groups = _read_row_ledger(service.repository)
    by_row = {row["source_row"]: row for row in ledger_rows}
    snapshot = service.repository.read_catalog_snapshot()
    events = {event.source_row: event for item in snapshot.items for event in item.events}
    assert sorted(events) == [6, 10]
    assert [groups[index]["source_row"] for index in range(5)] == [3, 4, 5, 8, 9]
    section_id = by_row[3]["group_id"]
    first_subgroup_id = by_row[4]["group_id"]
    first_item_id = by_row[5]["group_id"]
    second_subgroup_id = by_row[8]["group_id"]
    second_item_id = by_row[9]["group_id"]
    first_path = json.loads(by_row[6]["classification_basis_json"]).get("group_path")
    second_path = json.loads(by_row[10]["classification_basis_json"]).get("group_path")
    assert [node["group_id"] for node in first_path] == [section_id, first_subgroup_id, first_item_id]
    assert [node["group_id"] for node in second_path] == [section_id, second_subgroup_id, second_item_id]
    assert by_row[6]["group_id"] == first_item_id
    assert by_row[10]["group_id"] == second_item_id
    assert by_row[7]["role"] == "total"
    assert by_row[7]["group_id"] is None
    item_names = {item.item_id: item.display_name for item in snapshot.items}
    assert item_names[events[6].item_id] == item_names[events[10].item_id] == "Шайба М8"
    assert str(events[6].amount_gross) == "20"
    assert str(events[10].amount_gross) == "12"
    assert service.repository.has_valid_row_ledger(service.repository.active_metadata())


def test_unmarked_text_heading_cannot_become_purchase_identity(tmp_path):
    service = _make_service(tmp_path / "store")
    baseline_payload = _two_level_xlsx_bytes(tmp_path / "baseline-two-level.xlsx")
    _preview, baseline = asyncio.run(_import_preview(service, baseline_payload))
    old_snapshot = service.repository.database_path.read_bytes()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    group_headers = ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None]
    event_headers = ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор"]
    for values in (
        group_headers,
        event_headers,
        ["Раздел: Крепёж", None, None, None, None, None, None],
        ["Произвольный текстовый заголовок", None, None, None, None, None, None],
        [10, 2, 20, datetime(2026, 8, 1), "Поступление №1", "Поставщик A", "Договор A"],
    ):
        sheet.append(values)
    path = tmp_path / "unmarked-text-heading.xlsx"
    workbook.save(path)

    with pytest.raises(OneCImportError, match="Строка 5: найдено событие закупки без предшествующей группы номенклатуры"):
        asyncio.run(_import_preview(service, path.read_bytes()))

    assert service.repository.database_path.read_bytes() == old_snapshot
    assert service.repository.active_metadata()["sha256"] == baseline["active_import"]["sha256"]


def test_two_level_section_and_explicit_nomenclature_are_ledgered(tmp_path):
    service = _make_service(tmp_path / "store")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    group_headers = ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None]
    event_headers = ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор"]
    for values in (
        group_headers,
        event_headers,
        ["Раздел: Крепёж", None, None, None, None, None, None],
        ["Номенклатура: Заклёпка", None, None, None, None, None, None],
        [8, 3, 24, datetime(2026, 8, 3), "Поступление №3", "Поставщик C", "Договор C"],
        ["Загадочная строка", None, None, None, None, None, None],
    ):
        sheet.append(values)
    path = tmp_path / "two-level-explicit-nomenclature.xlsx"
    workbook.save(path)

    _preview, result = asyncio.run(_import_preview(service, path.read_bytes()))

    assert result["status"] == "succeeded"
    ledger_rows, _groups = _read_row_ledger(service.repository)
    by_row = {row["source_row"]: row for row in ledger_rows}
    assert by_row[3]["role"] == by_row[4]["role"] == "group"
    assert by_row[5]["role"] == "event"
    section_path = json.loads(by_row[5]["classification_basis_json"])["group_path"]
    assert [node["role"] for node in section_path] == ["section", "nomenclature"]
    assert [node["source_row"] for node in section_path] == [3, 4]
    assert by_row[6]["role"] == "uncertain"
    assert by_row[6]["status"] == "uncertain"


def test_repeated_headers_clear_nested_group_context_and_preserve_snapshot(tmp_path):
    service = _make_service(tmp_path / "store")
    baseline_payload = _two_level_xlsx_bytes(tmp_path / "baseline-two-level.xlsx")
    _preview, baseline = asyncio.run(_import_preview(service, baseline_payload))
    old_snapshot = service.repository.database_path.read_bytes()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    group_headers = ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None]
    event_headers = ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор"]
    for values in (
        group_headers,
        event_headers,
        ["Раздел: Крепёж", None, None, None, None, None, None],
        ["Подгруппа: Шайбы", None, None, None, None, None, None],
        ["Шайба М8", "SKU-8", "шт", None, None, None, None],
        [10, 2, 20, datetime(2026, 8, 1), "Поступление №1", "Поставщик A", "Договор A"],
        group_headers,
        event_headers,
        [12, 1, 12, datetime(2026, 8, 2), "Поступление №2", "Поставщик B", "Договор B"],
    ):
        sheet.append(values)
    path = tmp_path / "repeated-headers-clear-nested-context.xlsx"
    workbook.save(path)

    with pytest.raises(OneCImportError, match="Строка 9: найдено событие закупки без предшествующей группы номенклатуры"):
        asyncio.run(_import_preview(service, path.read_bytes()))

    assert service.repository.database_path.read_bytes() == old_snapshot
    assert service.repository.active_metadata()["sha256"] == baseline["active_import"]["sha256"]


def test_subtotal_closes_item_context_before_next_event(tmp_path):
    service = _make_service(tmp_path / "store")
    baseline_payload = _two_level_xlsx_bytes(tmp_path / "baseline-two-level.xlsx")
    _preview, baseline = asyncio.run(_import_preview(service, baseline_payload))
    old_snapshot = service.repository.database_path.read_bytes()
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    group_headers = ["Номенклатура, ед. изм.", "Код номенклатуры", "Ед. изм.", None, None, None, None]
    event_headers = ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент", "Договор"]
    for values in (
        group_headers,
        event_headers,
        ["Раздел: Крепёж", None, None, None, None, None, None],
        ["Подгруппа: Шайбы", None, None, None, None, None, None],
        ["Шайба М8", "SKU-8", "шт", None, None, None, None],
        [10, 2, 20, datetime(2026, 8, 1), "Поступление №1", "Поставщик A", "Договор A"],
        ["Итого по подгруппе", None, None, None, None, None, None],
        [12, 1, 12, datetime(2026, 8, 2), "Поступление №2", "Поставщик B", "Договор B"],
    ):
        sheet.append(values)
    path = tmp_path / "subtotal-without-next-nomenclature.xlsx"
    workbook.save(path)

    with pytest.raises(OneCImportError, match="Строка 8: найдено событие закупки без предшествующей группы номенклатуры"):
        asyncio.run(_import_preview(service, path.read_bytes()))

    assert service.repository.database_path.read_bytes() == old_snapshot
    assert service.repository.active_metadata()["sha256"] == baseline["active_import"]["sha256"]


def test_mixed_flat_and_group_detail_rows_preserve_structural_groups(tmp_path):
    service = _make_service(tmp_path / "store")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент",
    ])
    sheet.append(["GROUP-1", "Клапан сгруппированный", "шт"])
    sheet.append([None, None, None, 2, 5, 10, datetime(2026, 6, 23), "Поступление №1", "Поставщик А"])
    sheet.append([None, None, None, 1, 6, 6, datetime(2026, 6, 24), "Поступление №2", "Поставщик Б"])
    for index in range(4):
        sheet.append([
            f"FLAT-{index}", f"Плоская позиция {index}", "шт", 1, 7, 7,
            datetime(2026, 6, 25 + index), f"Поступление №{index + 3}", f"Поставщик {index + 3}",
        ])
    path = tmp_path / "mixed-flat-grouped.xlsx"
    workbook.save(path)

    preview, result = asyncio.run(_import_preview(service, path.read_bytes()))

    assert preview["layout_type"] == "flat"
    assert result["status"] == "succeeded"
    ledger_rows, groups = _read_row_ledger(service.repository)
    by_row = {row["source_row"]: row for row in ledger_rows}
    assert by_row[2]["role"] == "group"
    assert by_row[3]["role"] == by_row[4]["role"] == "event"
    assert by_row[3]["group_id"] == by_row[4]["group_id"] == by_row[2]["group_id"]
    assert [group["source_row"] for group in groups] == [2, 5, 6, 7, 8]
    snapshot = service.repository.read_catalog_snapshot()
    events = {event.source_row: event for item in snapshot.items for event in item.events}
    assert sorted(events) == [3, 4, 5, 6, 7, 8]
    display_names = {item.item_id: item.display_name for item in snapshot.items}
    assert display_names[events[3].item_id] == display_names[events[4].item_id] == "Клапан сгруппированный"


def test_row_with_only_additional_mapped_field_remains_uncertain(tmp_path):
    service = _make_service(tmp_path / "store")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append([
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Контрагент", "Склад",
    ])
    sheet.append(["ITEM-1", "Шайба М8", "шт", 2, 5, 10, "Поставщик А", "Склад А"])
    sheet.append([None, None, None, None, None, None, None, "Склад без строки закупки"])
    path = tmp_path / "additional-mapped-field.xlsx"
    workbook.save(path)

    _preview, result = asyncio.run(_import_preview(service, path.read_bytes()))

    assert result["status"] == "succeeded"
    ledger_rows, _groups = _read_row_ledger(service.repository)
    row = next(item for item in ledger_rows if item["source_row"] == 3)
    assert row["role"] == "uncertain"
    assert row["status"] == "uncertain"


def test_original_source_hash_mismatch_is_rejected_before_archive_write(tmp_path):
    repository = _make_service(tmp_path / "store").repository
    payload_path = tmp_path / "source.xlsx"
    payload_path.write_bytes(_xlsx_bytes(tmp_path / "workbook.xlsx", rows=_hierarchical_rows()))

    with pytest.raises(OneCImportError, match="Контрольная сумма оригинального XLSX изменилась"):
        repository.persist_original_source(
            payload_path, expected_sha256="f" * 64, expected_size_bytes=payload_path.stat().st_size,
        )

    assert not repository.original_sources_root.exists()


def test_corrupt_active_original_source_is_detected_and_repaired_on_reimport(tmp_path):
    service = _make_service(tmp_path / "store")
    payload = _xlsx_bytes(tmp_path / "source.xlsx", rows=_hierarchical_rows())
    _preview, first = asyncio.run(_import_preview(service, payload))
    source = first["active_import"]["original_source"]
    source_path = service.repository._original_source_path(source["sha256"])
    os.chmod(source_path, 0o600)
    source_path.write_bytes(b"corrupted original xlsx")

    assert service.repository.has_valid_original_source(service.repository.active_metadata()) is False
    with pytest.raises(OneCHistoryReadError, match="повреждён"):
        service.repository.read_original_source(source["sha256"])

    _preview, repaired = asyncio.run(_import_preview(service, payload))

    assert repaired["status"] == "succeeded"
    assert repaired["idempotent"] is False
    assert service.repository.read_original_source(source["sha256"]) == payload
    assert service.repository.has_valid_original_source(service.repository.active_metadata())


def test_original_source_retention_cleanup_keeps_active_source(tmp_path):
    service = _make_service(tmp_path / "store")
    first_payload = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    _preview, first = asyncio.run(_import_preview(service, first_payload))
    first_sha = first["active_import"]["original_source"]["sha256"]
    first_path = service.repository._original_source_path(first_sha)
    second_rows = _hierarchical_rows()
    second_rows[1][1] = "26.00"
    second_payload = _xlsx_bytes(tmp_path / "second.xlsx", rows=second_rows)
    _preview, second = asyncio.run(_import_preview(service, second_payload))
    second_sha = second["active_import"]["original_source"]["sha256"]
    second_path = service.repository._original_source_path(second_sha)

    now = time.time()
    expired_time = now - one_c_history_repository.ORIGINAL_SOURCE_RETENTION_SECONDS - 10
    os.utime(first_path, (expired_time, expired_time))
    stale_temp = second_path.parent / ".source-crashed.tmp"
    stale_temp.write_bytes(b"incomplete")
    stale_temp_time = now - one_c_history_repository.ORIGINAL_SOURCE_TEMP_RETENTION_SECONDS - 10
    os.utime(stale_temp, (stale_temp_time, stale_temp_time))
    cleanup = service.repository.cleanup_original_sources(now=now)

    assert cleanup["removed_sources"] == 1
    assert cleanup["removed_bytes"] == len(first_payload)
    assert cleanup["removed_temps"] == 1
    assert not stale_temp.exists()
    assert not first_path.exists()
    assert service.repository.read_original_source(second_sha) == second_payload

    os.utime(second_path, (expired_time, expired_time))
    service.repository.cleanup_original_sources(now=now + one_c_history_repository.ORIGINAL_SOURCE_RETENTION_SECONDS * 2)
    assert second_path.exists()
    assert service.repository.read_original_source(second_sha) == second_payload


def test_original_source_cleanup_preserves_archives_when_active_metadata_is_unavailable(tmp_path, monkeypatch):
    service = _make_service(tmp_path / "store")
    first_payload = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    _preview, first = asyncio.run(_import_preview(service, first_payload))
    first_sha = first["active_import"]["original_source"]["sha256"]
    first_path = service.repository._original_source_path(first_sha)
    second_rows = _hierarchical_rows()
    second_rows[1][1] = "26.00"
    second_payload = _xlsx_bytes(tmp_path / "second.xlsx", rows=second_rows)
    _preview, second = asyncio.run(_import_preview(service, second_payload))
    second_sha = second["active_import"]["original_source"]["sha256"]
    second_path = service.repository._original_source_path(second_sha)

    now = time.time() + one_c_history_repository.ORIGINAL_SOURCE_RETENTION_SECONDS + 100
    old_time = now - one_c_history_repository.ORIGINAL_SOURCE_RETENTION_SECONDS - 10
    os.utime(first_path, (old_time, old_time))
    os.utime(second_path, (old_time, old_time))

    def unavailable_database(*_args, **_kwargs):
        raise sqlite3.OperationalError("injected temporary database failure")

    with monkeypatch.context() as patcher:
        patcher.setattr(service.repository, "_connect", unavailable_database)
        cleanup = service.repository.cleanup_original_sources(now=now)
        assert cleanup["removed_sources"] == 0
        assert first_path.exists()
        assert second_path.exists()

    cleanup = service.repository.cleanup_original_sources(now=now)
    assert cleanup["removed_sources"] == 1
    assert not first_path.exists()
    assert second_path.exists()
    assert service.repository.read_original_source(second_sha) == second_payload


def test_original_source_quota_rejects_new_import_without_replacing_active_snapshot(tmp_path, monkeypatch):
    service = _make_service(tmp_path / "store")
    first_payload = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    _preview, first = asyncio.run(_import_preview(service, first_payload))
    active_bytes = service.repository.database_path.read_bytes()
    source_size = first["active_import"]["original_source"]["size_bytes"]
    monkeypatch.setattr(one_c_history_repository, "MAX_ORIGINAL_SOURCE_STORAGE_BYTES", source_size)
    second_rows = _hierarchical_rows()
    second_rows[1][1] = "27.00"
    second_payload = _xlsx_bytes(tmp_path / "second.xlsx", rows=second_rows)

    with pytest.raises(OneCImportError, match="лимита хранения"):
        asyncio.run(_import_preview(service, second_payload))

    assert service.repository.database_path.read_bytes() == active_bytes
    assert service.repository.active_metadata()["sha256"] == first["active_import"]["sha256"]
    assert service.repository.read_original_source(first["active_import"]["sha256"]) == first_payload


def test_hierarchical_report_preserves_duplicate_groups_events_and_prices(tmp_path):
    path = tmp_path / "hierarchical.xlsx"
    payload = _xlsx_bytes(path, rows=_hierarchical_rows())
    detected = detect_workbook(path)
    parsed = parse_workbook(
        path,
        filename="history.xlsx",
        file_sha256="a" * 64,
        sheet_name=detected["sheet_name"],
        header_row=detected["header_row"],
        headers=detected["headers"],
        layout_type=detected["layout_type"],
        field_mapping=detected["field_mapping"],
        item_name_parse_strategy=detected["item_name_parse_strategy"],
    )

    assert payload
    assert detected["sheet_name"] == "TDSheet"
    assert detected["layout_type"] == "hierarchical_grouped"
    assert parsed.group_count == 3
    assert parsed.item_count == 3
    assert parsed.repeated_display_label_count == 1
    assert parsed.period_start == "2026-06-23"
    assert parsed.period_end == "2026-09-22"
    assert parsed.physical_row_count == 7
    assert parsed.distinct_counterparty_count == 1
    assert parsed.unit_vocabulary_count == 2
    assert parsed.document_type_counts == {
        "Поступление товаров и услуг": 1,
        "Авансовый отчет": 1,
        "Корректировка поступления": 1,
    }
    assert parsed.events[0].reported_unit_price_gross == "12.34"
    assert parsed.events[0].effective_unit_price_gross == "12.5"
    assert parsed.events[0].raw_unit == "кг"
    assert parsed.events[0].source_facts["raw_item_label"] == "Прокладка, кг"
    assert parsed.events[0].unit_family == "kilogram"
    assert parsed.events[0].counterparty == "Поставщик А"
    assert parsed.events[0].document_type == "Поступление товаров и услуг"
    assert parsed.events[1].document_type == "Авансовый отчет"
    assert parsed.events[1].counterparty == ""
    assert parsed.events[1].contract == ""
    assert parsed.events[2].document_type == "Корректировка поступления"
    assert parsed.events[2].price_usable is False
    assert parsed.events[2].effective_unit_price_gross is None
    assert parsed.events[0].identity_quality == "missing_stable_code"
    repeated_warning = next(warning for warning in parsed.warnings if warning["code"] == "repeated_display_label_groups")
    assert "каноническая идентичность неизвестна" in repeated_warning["message"]
    assert "без объединения" in repeated_warning["message"]
    missing_code_warning = next(warning for warning in parsed.warnings if warning["code"] == "missing_stable_code")
    assert missing_code_warning["message"] == "В отчёте не выгружен код номенклатуры. История будет импортирована, но идентификация одинаковых позиций будет менее надёжной."


def test_flat_report_uses_stable_codes_and_keeps_same_named_codes_distinct(tmp_path):
    headers = ["Код номенклатуры", "Наименование", "Ед. изм.", "Кол-во", "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ", "Контрагент", "Договор", "Артикул"]
    rows = [
        ["C-1", "Одинаковое имя", "шт", 1, "10,25", 10.25, datetime(2026, 7, 1), "Поступление 1", "", "", "A-1"],
        ["C-1", "Новое отображаемое имя", "шт", 2, 20, 40, datetime(2026, 8, 1), "Поступление 2", "", "", "A-1"],
        ["C-1", "Новое отображаемое имя", "кг", 1, 20, 20, datetime(2026, 8, 2), "Поступление 2а", "", "", "A-1"],
        ["C-2", "Одинаковое имя", "шт", 1, 10, 10, datetime(2026, 9, 1), "Поступление 3", "", "", "A-2"],
    ]
    path = tmp_path / "flat.xlsx"
    _xlsx_bytes(path, headers=headers, rows=rows)
    detected = detect_workbook(path)
    parsed = parse_workbook(
        path, filename="flat.xlsx", file_sha256="b" * 64,
        sheet_name=detected["sheet_name"], header_row=detected["header_row"], headers=detected["headers"],
        layout_type=detected["layout_type"], field_mapping=detected["field_mapping"],
        item_name_parse_strategy=detected["item_name_parse_strategy"],
    )
    assert detected["layout_type"] == "flat"
    assert parsed.item_count == 2
    assert parsed.events[0].item_key == parsed.events[1].item_key
    assert parsed.events[0].item_key != parsed.events[3].item_key
    assert parsed.events[0].identity_quality == "stable_1c_code"
    assert parsed.events[1].item_name == "Новое отображаемое имя"
    assert parsed.events[0].effective_unit_price_gross == "10.25"
    assert parsed.events[0].reported_unit_price_gross == "10.25"
    assert parsed.supplier_missing_count == 4
    assert parsed.code_conflict_count == 1
    service = _make_service(tmp_path / "store")
    asyncio.run(_import_preview(service, path.read_bytes()))
    with sqlite3.connect(service.repository.database_path) as connection:
        variants = connection.execute(
            "SELECT item_name, raw_unit FROM nomenclature_descriptive_variants WHERE item_id = (SELECT item_id FROM nomenclature_items WHERE source_item_code = 'C-1') ORDER BY first_source_row"
        ).fetchall()
    assert variants == [("Одинаковое имя", "шт"), ("Новое отображаемое имя", "шт"), ("Новое отображаемое имя", "кг")]


@pytest.mark.parametrize(
    ("source", "expected"),
    [("1 234,56", "1234.56"), ("1,234.56", "1234.56"), ("12.34", "12.34"), (12.5, "12.5"), (Decimal("9.125"), "9.125")],
)
def test_decimal_parser_handles_comma_dot_and_numeric_cells(source, expected):
    # Text such as "12.375" is ambiguous between decimal notation and a
    # thousands separator; numeric XLSX cells remain unambiguous by type.
    assert format(_parse_decimal(source), "f") == expected


def test_decimal_parser_rejects_unbounded_exponents():
    assert _parse_decimal("1e999999") is None


@pytest.mark.parametrize(
    "source",
    ["10/20", "12abc34", "не более 100", "1,234", "12.375", "1e3 руб.xx", "1e+"],
)
def test_decimal_parser_rejects_ambiguous_or_contaminated_text(source):
    assert _parse_decimal(source) is None


@pytest.mark.parametrize(
    ("source", "expected_status"),
    [
        (None, "missing"),
        ("", "missing"),
        ("1,234", "ambiguous"),
        ("12.375", "ambiguous"),
        ("10/20", "invalid"),
        ("12abc34", "invalid"),
        ("не более 100", "invalid"),
        ("1e3 руб.xx", "invalid"),
        ("1" * 129, "invalid"),
    ],
)
def test_decimal_parser_distinguishes_missing_invalid_and_ambiguous(source, expected_status):
    _parsed, status = xlsx_import._parse_decimal_result(source)
    assert status == expected_status


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("1234", "1234"),
        ("12,34", "12.34"),
        ("12.34", "12.34"),
        (".125", "0.125"),
        ("0.125", "0.125"),
        ("1234.567", "1234.567"),
        ("1 234,56", "1234.56"),
        ("1 234,56 ₽", "1234.56"),
        ("1.234,56", "1234.56"),
        ("1,234.56", "1234.56"),
        ("1.234.567", "1234567"),
        ("999999999999999999999999999999", "999999999999999999999999999999"),
        ("-20", "-20"),
        ("1e3 руб.", "1000"),
        ("1,25e3", "1250"),
        ("1e3", "1000"),
        ("-1 234,50 руб.", "-1234.50"),
    ],
)
def test_decimal_parser_accepts_only_unambiguous_supported_formats(source, expected):
    parsed = _parse_decimal(source)
    assert parsed is not None
    assert format(parsed, "f") == expected


def test_decimal_parser_preserves_numeric_cell_and_decimal_inputs():
    assert _parse_decimal(12.5) == Decimal("12.5")
    assert _parse_decimal(Decimal("9.125")) == Decimal("9.125")
    assert _parse_decimal(True) is None


def test_document_identity_parser_version_keeps_existing_mapping_profiles_supported():
    assert xlsx_import.PARSER_VERSION == 13
    assert xlsx_import.SUPPORTED_PROFILE_PARSER_VERSIONS == frozenset(range(1, 14))


def test_import_preserves_negative_correction_facts_without_a_purchase_price(tmp_path):
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода",
        "Контрагент", "Артикул",
    ]
    path = tmp_path / "negative-correction.xlsx"
    _xlsx_bytes(
        path,
        headers=headers,
        rows=[[
            "NUM-NEG", "Клапан М-500", "шт", "2", "-10", "-20",
            datetime(2026, 7, 1), "Корректировка поступления №2", "Поставщик", "ART-NEG",
        ]],
    )

    _detected, parsed = _parse_detected_workbook(path)

    event = parsed.events[0]
    assert event.quantity == "2"
    assert event.reported_unit_price_gross == "-10"
    assert event.amount_gross == "-20"
    assert event.effective_unit_price_gross is None
    assert event.price_usable is False
    assert event.source_facts["amount_gross"] == "-20"
    assert event.source_facts["amount_gross_parse_status"] == "valid"
    assert event.operation_kind == "adjustment"
    assert event.operation_status == "review_required"
    assert event.operation_basis == "recognized_correction_price_impact_unresolved"


def _operation_import_headers():
    return [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Тип документа",
        "Документ", "Контрагент", "Артикул",
    ]


def _import_tax_basis_workbook(service, payload: bytes, headers: list[str]):
    async def import_with_mapping():
        preview = await service.create_preview(_upload(payload))
        mapping = dict(preview["event_field_mapping"])
        for field, heading in (
            ("reported_unit_price_gross", headers[4]),
            ("amount_gross", headers[5]),
            ("currency", "Валюта"),
            ("vat_rate", "Ставка НДС"),
        ):
            if heading in headers:
                mapping[field] = headers.index(heading)
        analyzed = await service.analyze_preview(
            preview["preview_id"],
            PreviewMappingRequest(
                sheet_name=preview["sheet_name"],
                header_row=preview["header_row"],
                layout_type=preview["layout_type"],
                field_mapping=mapping,
                event_field_mapping=mapping,
                item_name_parse_strategy=preview["item_name_parse_strategy"],
            ),
        )
        result = await service.import_confirmed(ImportMappingRequest(
            preview_id=preview["preview_id"],
            sheet_name=analyzed["sheet_name"],
            header_row=analyzed["header_row"],
            layout_type=analyzed["layout_type"],
            field_mapping=analyzed["field_mapping"],
            event_field_mapping=analyzed["event_field_mapping"],
            item_name_parse_strategy=analyzed["item_name_parse_strategy"],
        ))
        return preview, result

    return asyncio.run(import_with_mapping())


def _operation_intent():
    return ProductIntent(
        source_row_id="operation-classification-regression",
        source_text="Клапан М-500",
        normalized_name="Клапан М-500",
        article="ART-OP-1",
        unit="шт",
        model="",
        required_attributes={},
        search_queries=[],
    )


def test_confirmed_receipt_retains_operation_evidence_and_can_be_safe(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "receipt.xlsx",
        headers=[*_operation_import_headers(), "Валюта"],
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 9, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1", "RUB",
        ]],
    )

    _preview, activation = asyncio.run(_import_preview(service, payload))

    assert activation["status"] == "succeeded"
    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert (event.quantity, event.reported_unit_price_gross, event.amount_gross) == (
        Decimal("2"), Decimal("9"), Decimal("20"),
    )
    assert event.effective_unit_price_gross == Decimal("10")
    assert event.document_reference == "Поступление товаров и услуг №1"
    assert (event.operation_kind, event.operation_status, event.operation_basis) == (
        "receipt", "confirmed", "document_type_and_reference_agree",
    )
    ledger_rows, _groups = _read_row_ledger(service.repository)
    event_ledger = next(row for row in ledger_rows if row["source_row"] == event.source_row)
    basis = json.loads(event_ledger["classification_basis_json"])
    assert basis["operation_kind"] == "receipt"
    assert basis["operation_status"] == "confirmed"
    assert basis["operation_basis"] == "document_type_and_reference_agree"

    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.SAFE_MATCH
    assert result.selected_offer is not None
    assert result.selected_offer.price == Decimal("10")


@pytest.mark.parametrize(
    "stored_parser_version",
    [9, 10],
)
def test_legacy_operation_and_tax_metadata_are_not_price_proof(tmp_path, stored_parser_version):
    service = _make_service(tmp_path / str(stored_parser_version))
    payload = _xlsx_bytes(
        tmp_path / f"operation-metadata-{stored_parser_version}.xlsx",
        headers=[*_operation_import_headers(), "Валюта"],
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1", "RUB",
        ]],
    )
    asyncio.run(_import_preview(service, payload))
    with sqlite3.connect(service.repository.database_path) as connection:
        row = connection.execute(
            "SELECT event_id, source_facts_json FROM purchase_events LIMIT 1"
        ).fetchone()
        source_facts = json.loads(row[1])
        for key in ("operation_kind", "operation_status", "operation_basis"):
            source_facts.pop(key, None)
        connection.execute(
            "UPDATE purchase_events SET parser_version=?,source_facts_json=? WHERE event_id=?",
            (stored_parser_version, json.dumps(source_facts, separators=(",", ":")), row[0]),
        )

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None
    assert result.candidates[0].price is None
    assert event.tax_basis_status == "unknown"
    assert event.tax_basis_basis == "legacy_tax_basis_unverified"
    if stored_parser_version == 9:
        assert event.provenance_valid is True
        assert event.operation_status == ""
    else:
        assert event.provenance_valid is False
        assert event.operation_status == "uncertain"


@pytest.mark.parametrize(
    ("currency", "expected_status", "expected_code", "expected_outcome"),
    [
        ("USD", "confirmed", "USD", HistoryMatchOutcome.REVIEW),
        (None, "missing", "", HistoryMatchOutcome.REVIEW),
    ],
)
def test_pre_p32_snapshot_currency_is_derived_without_rub_default(
    tmp_path, currency, expected_status, expected_code, expected_outcome,
):
    service = _make_service(tmp_path / str(currency))
    payload = _xlsx_bytes(
        tmp_path / f"legacy-currency-{currency}.xlsx",
        headers=[*_operation_import_headers(), "Валюта"],
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1", currency,
        ]],
    )
    asyncio.run(_import_preview(service, payload))
    with sqlite3.connect(service.repository.database_path) as connection:
        event_id, source_facts_json = connection.execute(
            "SELECT event_id,source_facts_json FROM purchase_events LIMIT 1"
        ).fetchone()
        source_facts = json.loads(source_facts_json)
        for key in (
            "currency_status", "currency_code", "currency_basis", "currency_source_value",
            "group_currency_source_value", "currency_evidence",
        ):
            source_facts.pop(key, None)
        connection.execute(
            "UPDATE purchase_events SET parser_version=10,source_facts_json=? WHERE event_id=?",
            (json.dumps(source_facts, ensure_ascii=False, separators=(",", ":")), event_id),
        )
        metadata = {
            key: json.loads(value)
            for key, value in connection.execute("SELECT key,value FROM import_metadata").fetchall()
        }
        metadata["parser_version"] = 10
        metadata["original_source"]["parser_version"] = 10
        metadata["row_ledger"]["parser_version"] = 10
        rows = []
        for raw in connection.execute(
            "SELECT source_row,role,status,classification_basis_json,group_number,group_id,event_id,evidence_sha256,evidence_cell_count "
            "FROM source_row_ledger ORDER BY source_row"
        ).fetchall():
            basis = json.loads(raw[3])
            for key in (
                "currency_status", "currency_code", "currency_basis", "currency_source_value",
                "group_currency_source_value", "currency_evidence",
            ):
                basis.pop(key, None)
            uncertainty_codes = basis.get("uncertainty_codes", [])
            if isinstance(uncertainty_codes, list):
                basis["uncertainty_codes"] = [code for code in uncertainty_codes if code != "currency_missing"]
                if raw[1] == "event" and not basis["uncertainty_codes"]:
                    raw_status = "interpreted"
                else:
                    raw_status = raw[2]
            else:
                raw_status = raw[2]
            encoded_basis = json.dumps(basis, ensure_ascii=False, separators=(",", ":"))
            connection.execute(
                "UPDATE source_row_ledger SET status=?,classification_basis_json=? WHERE source_row=?",
                (raw_status, encoded_basis, raw[0]),
            )
            rows.append(xlsx_import.ParsedSourceRow(
                source_row=raw[0], role=raw[1], status=raw_status, classification_basis=basis,
                group_number=raw[4], group_id=raw[5], event_id=raw[6],
                evidence_sha256=raw[7], evidence_cell_count=raw[8],
            ))
        ledger_sha = xlsx_import.compute_row_ledger_sha256(
            rows,
            source_sha256=metadata["sha256"],
            sheet_name=metadata["sheet_name"],
            parser_version=10,
            interpretation_sha256=metadata["row_ledger"]["interpretation_sha256"],
        )
        metadata["row_ledger"]["row_ledger_sha256"] = ledger_sha
        for key in ("parser_version", "original_source", "row_ledger"):
            connection.execute(
                "UPDATE import_metadata SET value=? WHERE key=?",
                (json.dumps(metadata[key], ensure_ascii=False, separators=(",", ":")), key),
            )

    legacy_metadata = service.repository.active_metadata()
    assert legacy_metadata["parser_version"] == 10
    assert service.repository.has_valid_row_ledger(legacy_metadata)
    assert service.repository.has_valid_original_source(legacy_metadata)
    event = service.repository.read_catalog_snapshot().items[0].events[0]
    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert event.currency_status == expected_status
    assert event.currency_code == expected_code
    assert event.tax_basis_status == "unknown"
    assert result.outcome == expected_outcome
    assert result.selected_offer is None
    assert result.candidates[0].price is None


def test_confirmed_negative_return_is_preserved_and_blocks_older_price(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "return.xlsx",
        headers=_operation_import_headers(),
        rows=[
            ["OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 7, 1), "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1"],
            ["OP-1", "Клапан М-500", "шт", -2, 10, -20, datetime(2026, 9, 1), "Возврат товаров поставщику", "Возврат товаров поставщику №2", "Поставщик", "ART-OP-1"],
        ],
    )
    asyncio.run(_import_preview(service, payload))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    item = snapshot.items[0]
    returned = next(event for event in item.events if event.source_row == 3)
    assert returned.quantity == Decimal("-2")
    assert returned.reported_unit_price_gross == Decimal("10")
    assert returned.amount_gross == Decimal("-20")
    assert returned.effective_unit_price_gross is None
    assert returned.price_usable is False
    assert (returned.operation_kind, returned.operation_status) == ("return", "confirmed")
    ledger_rows, _groups = _read_row_ledger(service.repository)
    return_ledger = next(row for row in ledger_rows if row["source_row"] == 3)
    assert return_ledger["event_id"] == returned.event_id
    assert json.loads(return_ledger["classification_basis_json"])["operation_kind"] == "return"

    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None
    assert result.candidates[0].price is None
    assert result.candidates[0].data_provenance["latest_operation_kind"] == "return"
    assert result.candidates[0].data_provenance["price_suppressed_by_later_event"] is True


def test_later_unpriced_correction_is_explicit_and_suppresses_older_price(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "unpriced-correction.xlsx",
        headers=_operation_import_headers(),
        rows=[
            ["OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 7, 1), "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1"],
            ["OP-1", "Клапан М-500", "шт", 2, None, -20, datetime(2026, 9, 1), "Корректировка поступления", "Корректировка поступления №2", "Поставщик", "ART-OP-1"],
        ],
    )
    asyncio.run(_import_preview(service, payload))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    item = snapshot.items[0]
    correction = next(event for event in item.events if event.source_row == 3)
    assert correction.quantity == Decimal("2")
    assert correction.reported_unit_price_gross is None
    assert correction.amount_gross == Decimal("-20")
    assert correction.effective_unit_price_gross is None
    assert (correction.operation_kind, correction.operation_status) == ("adjustment", "review_required")
    assert correction.operation_basis == "recognized_correction_price_impact_unresolved"

    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None
    assert result.candidates[0].price is None
    assert result.candidates[0].data_provenance["later_event_requires_review"] is True
    assert result.candidates[0].data_provenance["latest_operation_kind"] == "adjustment"


def test_conflicting_document_type_and_reference_remain_uncertain(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "conflicting-operation.xlsx",
        headers=_operation_import_headers(),
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Поступление товаров и услуг", "Возврат товаров поставщику №2", "Поставщик", "ART-OP-1",
        ]],
    )
    asyncio.run(_import_preview(service, payload))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert event.quantity == Decimal("2")
    assert event.reported_unit_price_gross == Decimal("10")
    assert event.amount_gross == Decimal("20")
    assert event.effective_unit_price_gross is None
    assert (event.operation_kind, event.operation_status, event.operation_basis) == (
        "unknown", "uncertain", "document_type_reference_conflict",
    )
    ledger_rows, _groups = _read_row_ledger(service.repository)
    ledger = next(row for row in ledger_rows if row["source_row"] == event.source_row)
    assert ledger["status"] == "uncertain"
    assert "operation_type_uncertain" in json.loads(ledger["classification_basis_json"])["uncertainty_codes"]

    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome != HistoryMatchOutcome.SAFE_MATCH
    assert result.selected_offer is None
    assert result.candidates[0].price is None


def test_unrecognized_explicit_document_type_cannot_be_overridden_by_reference(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "unknown-explicit-operation.xlsx",
        headers=_operation_import_headers(),
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Внутреннее перемещение", "Поступление товаров и услуг №7", "Поставщик", "ART-OP-1",
        ]],
    )
    asyncio.run(_import_preview(service, payload))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert event.document_type == "Внутреннее перемещение"
    assert event.document_reference == "Поступление товаров и услуг №7"
    assert (event.operation_kind, event.operation_status, event.operation_basis) == (
        "unknown", "uncertain", "unrecognized_explicit_document_type",
    )
    assert event.effective_unit_price_gross is None
    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None
    assert result.candidates[0].price is None


def test_cancellation_is_kept_as_source_history_but_not_as_purchase_price(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "cancelled-receipt.xlsx",
        headers=_operation_import_headers(),
        rows=[[
            "OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1),
            "Отмена поступления", "Отмена поступления №3", "Поставщик", "ART-OP-1",
        ]],
    )
    asyncio.run(_import_preview(service, payload))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert (event.quantity, event.reported_unit_price_gross, event.amount_gross) == (
        Decimal("2"), Decimal("10"), Decimal("20"),
    )
    assert (event.operation_kind, event.operation_status) == ("cancellation", "confirmed")
    assert event.effective_unit_price_gross is None
    assert event.price_usable is False
    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None
    assert result.candidates[0].price is None


@pytest.mark.parametrize(
    ("storno_title", "quantity", "amount", "expected_operation"),
    [
        (
            "Поступление товаров и услуг (сторно) №77", 2, 20,
            ("cancellation", "confirmed", "document_type_and_reference_agree"),
        ),
        (
            "Поступление товаров и услуг (отмена) №77", 2, 20,
            ("cancellation", "confirmed", "document_type_and_reference_agree"),
        ),
        (
            "Поступление товаров и услуг (возврат) №77", -2, -20,
            ("return", "confirmed", "return_document_and_negative_source_value"),
        ),
    ],
)
def test_receipt_title_with_embedded_nonreceipt_marker_is_not_purchase(
    tmp_path, storno_title, quantity, amount, expected_operation,
):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "embedded-storno.xlsx",
        headers=_operation_import_headers(),
        rows=[[
            "OP-1", "Клапан М-500", "шт", quantity, 10, amount, datetime(2026, 8, 1),
            storno_title, storno_title, "Поставщик", "ART-OP-1",
        ]],
    )
    asyncio.run(_import_preview(service, payload))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert event.document_type == storno_title
    assert event.document_reference == storno_title
    assert (event.quantity, event.reported_unit_price_gross, event.amount_gross) == (
        Decimal(quantity), Decimal("10"), Decimal(amount),
    )
    assert (event.operation_kind, event.operation_status, event.operation_basis) == expected_operation
    assert event.operation_kind != "receipt"
    assert event.effective_unit_price_gross is None
    assert event.price_usable is False
    ledger_rows, _groups = _read_row_ledger(service.repository)
    ledger = next(row for row in ledger_rows if row["source_row"] == event.source_row)
    ledger_basis = json.loads(ledger["classification_basis_json"])
    assert ledger_basis["operation_kind"] == event.operation_kind
    assert ledger_basis["operation_basis"] == event.operation_basis

    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None
    assert result.candidates[0].price is None


def test_later_embedded_storno_blocks_earlier_receipt_without_losing_source_rows(tmp_path):
    service = _make_service(tmp_path / "service")
    storno_title = "Поступление товаров и услуг (сторно) №77"
    payload = _xlsx_bytes(
        tmp_path / "receipt-then-embedded-storno.xlsx",
        headers=_operation_import_headers(),
        rows=[
            ["OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 7, 1), "Поступление товаров и услуг", "Поступление товаров и услуг №77", "Поставщик", "ART-OP-1"],
            ["OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 9, 1), storno_title, storno_title, "Поставщик", "ART-OP-1"],
        ],
    )
    asyncio.run(_import_preview(service, payload))

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    item = snapshot.items[0]
    assert len(item.events) == 2
    receipt = next(event for event in item.events if event.source_row == 2)
    storno = next(event for event in item.events if event.source_row == 3)
    assert receipt.operation_kind == "receipt"
    assert storno.document_type == storno_title
    assert storno.document_reference == storno_title
    assert (storno.quantity, storno.reported_unit_price_gross, storno.amount_gross) == (
        Decimal("2"), Decimal("10"), Decimal("20"),
    )
    assert storno.operation_kind != "receipt"
    assert storno.effective_unit_price_gross is None
    ledger_rows, _groups = _read_row_ledger(service.repository)
    storno_ledger = next(row for row in ledger_rows if row["source_row"] == 3)
    ledger_basis = json.loads(storno_ledger["classification_basis_json"])
    assert storno_ledger["event_id"] == storno.event_id
    assert ledger_basis["operation_kind"] == storno.operation_kind
    assert ledger_basis["operation_basis"] == storno.operation_basis

    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.selected_offer is None
    assert result.candidates[0].price is None
    assert result.candidates[0].data_provenance["latest_event_id"] == storno.event_id
    assert result.candidates[0].data_provenance["price_suppressed_by_later_event"] is True


def test_repeated_source_operation_rows_are_preserved_and_reimport_is_idempotent(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "repeated-operation.xlsx",
        headers=_operation_import_headers(),
        rows=[
            ["OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1), "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1"],
            ["OP-1", "Клапан М-500", "шт", 2, 10, 20, datetime(2026, 8, 1), "Поступление товаров и услуг", "Поступление товаров и услуг №1", "Поставщик", "ART-OP-1"],
        ],
    )
    _preview, first = asyncio.run(_import_preview(service, payload))
    initial_version = service.repository.catalog_version()
    first_snapshot = service.repository.read_catalog_snapshot()
    assert first["status"] == "succeeded"
    assert first_snapshot is not None
    item = first_snapshot.items[0]
    assert [event.source_row for event in item.events] == [3, 2]
    assert len({event.event_id for event in item.events}) == 2
    ledger_rows, _groups = _read_row_ledger(service.repository)
    assert [row["source_row"] for row in ledger_rows if row["role"] == "event"] == [2, 3]

    _preview_repeat, repeated = asyncio.run(_import_preview(service, payload))
    snapshot_after_repeat = service.repository.read_catalog_snapshot()
    assert repeated["idempotent"] is True
    assert service.repository.catalog_version() == initial_version
    assert snapshot_after_repeat is not None
    assert len(snapshot_after_repeat.items[0].events) == 2


def _document_identity_headers():
    return [*_operation_import_headers(), "Валюта", "Идентификатор документа", "Номер позиции"]


def _document_identity_row(
    *, amount="20", stable_reference="DOC-STABLE-1", line_number="1",
    document_reference="Поступление товаров и услуг №1",
):
    quantity = 2
    price = Decimal(str(amount)) / quantity
    return [
        "OP-1", "Клапан М-500", "шт", quantity, float(price), float(amount),
        datetime(2026, 8, 1), "Поступление товаров и услуг",
        document_reference, "Поставщик", "ART-OP-1", "RUB",
        stable_reference, line_number,
    ]


def test_proven_repeated_document_line_is_audited_but_rows_are_preserved_and_reimport_is_idempotent(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "proven-document-repeat.xlsx",
        headers=_document_identity_headers(),
        rows=[_document_identity_row(), _document_identity_row()],
    )

    _preview, first = asyncio.run(_import_preview(service, payload))
    snapshot = service.repository.read_catalog_snapshot()

    assert first["status"] == "succeeded"
    assert snapshot is not None
    assert len(snapshot.items[0].events) == 2
    result = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert result.outcome == HistoryMatchOutcome.SAFE_MATCH
    with sqlite3.connect(service.repository.database_path) as connection:
        source_facts = [json.loads(row[0]) for row in connection.execute(
            "SELECT source_facts_json FROM purchase_events ORDER BY source_row"
        )]
    assert [facts["document_identity_status"] for facts in source_facts] == [
        "duplicate_proven", "duplicate_proven",
    ]
    assert all(facts["document_stable_reference"] == "DOC-STABLE-1" for facts in source_facts)
    assert all(facts["document_line_number"] == "1" for facts in source_facts)
    ledger_rows, _groups = _read_row_ledger(service.repository)
    event_rows = [row for row in ledger_rows if row["role"] == "event"]
    assert len(event_rows) == 2
    assert all(
        json.loads(row["classification_basis_json"])["document_identity_status"] == "duplicate_proven"
        for row in event_rows
    )
    assert all(
        json.loads(row["classification_basis_json"])["document_identity_related_source_rows"] == [2, 3]
        for row in event_rows
    )

    _preview_repeat, repeated = asyncio.run(_import_preview(service, payload))
    assert repeated["idempotent"] is True
    assert len(service.repository.read_catalog_snapshot().items[0].events) == 2


@pytest.mark.parametrize(
    ("document_keys", "expected_identity_status"),
    [
        ([("", ""), ("", "")], "unverified"),
        ([("DOC-STABLE-1", "1"), ("DOC-STABLE-2", "1")], "unique"),
    ],
)
def test_similar_purchases_without_same_stable_document_line_are_not_merged(
    tmp_path, document_keys, expected_identity_status,
):
    service = _make_service(tmp_path / "service")
    rows = [
        _document_identity_row(stable_reference=stable_reference, line_number=line_number)
        for stable_reference, line_number in document_keys
    ]
    payload = _xlsx_bytes(
        tmp_path / "independent-document-events.xlsx",
        headers=_document_identity_headers(), rows=rows,
    )

    _preview, result = asyncio.run(_import_preview(service, payload))
    snapshot = service.repository.read_catalog_snapshot()

    assert result["status"] == "succeeded"
    assert snapshot is not None
    assert len(snapshot.items[0].events) == 2
    assert len({event.event_id for event in snapshot.items[0].events}) == 2
    with sqlite3.connect(service.repository.database_path) as connection:
        source_facts = [json.loads(row[0]) for row in connection.execute(
            "SELECT source_facts_json FROM purchase_events ORDER BY source_row"
        )]
    assert [facts["document_identity_status"] for facts in source_facts] == [
        expected_identity_status, expected_identity_status,
    ]


def test_conflicting_financial_values_for_same_stable_document_line_block_safe_match(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "conflicting-document-line.xlsx",
        headers=_document_identity_headers(),
        rows=[
            _document_identity_row(amount="20"),
            _document_identity_row(amount="30"),
        ],
    )

    _preview, result = asyncio.run(_import_preview(service, payload))
    snapshot = service.repository.read_catalog_snapshot()

    assert result["status"] == "succeeded"
    assert snapshot is not None
    assert len(snapshot.items[0].events) == 2
    assert {event.amount_gross for event in snapshot.items[0].events} == {Decimal("20"), Decimal("30")}
    assert {event.effective_unit_price_gross for event in snapshot.items[0].events} == {
        Decimal("10"), Decimal("15"),
    }
    lookup = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert lookup.outcome == HistoryMatchOutcome.REVIEW
    assert lookup.selected_offer is None
    assert lookup.candidates[0].price is None
    assert lookup.candidates[0].data_provenance["document_identity_status"] == "conflict"
    assert lookup.candidates[0].data_provenance["document_stable_reference"] == "DOC-STABLE-1"
    assert lookup.candidates[0].data_provenance["document_line_number"] == "1"
    with sqlite3.connect(service.repository.database_path) as connection:
        source_facts = [json.loads(row[0]) for row in connection.execute(
            "SELECT source_facts_json FROM purchase_events ORDER BY source_row"
        )]
    assert [facts["document_identity_status"] for facts in source_facts] == ["conflict", "conflict"]
    assert all("amount_gross" in facts["document_identity_conflict_fields"] for facts in source_facts)
    ledger_rows, _groups = _read_row_ledger(service.repository)
    event_rows = [row for row in ledger_rows if row["role"] == "event"]
    assert all(row["status"] == "uncertain" for row in event_rows)
    assert all(
        json.loads(row["classification_basis_json"])["document_identity_status"] == "conflict"
        for row in event_rows
    )


def test_conflicting_document_references_for_same_stable_line_block_safe_match(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "conflicting-document-reference.xlsx",
        headers=_document_identity_headers(),
        rows=[
            _document_identity_row(),
            _document_identity_row(document_reference="Поступление товаров и услуг №2"),
        ],
    )

    _preview, result = asyncio.run(_import_preview(service, payload))

    assert result["status"] == "succeeded"
    lookup = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert lookup.outcome == HistoryMatchOutcome.REVIEW
    assert lookup.selected_offer is None
    assert lookup.candidates[0].price is None
    assert lookup.candidates[0].data_provenance["document_identity_conflict_fields"] == (
        "document_reference",
    )


def test_legacy_event_with_document_identity_evidence_requires_reimport_before_safe_match(tmp_path):
    service = _make_service(tmp_path / "service")
    payload = _xlsx_bytes(
        tmp_path / "legacy-document-identity.xlsx",
        headers=_document_identity_headers(),
        rows=[_document_identity_row()],
    )
    _preview, imported = asyncio.run(_import_preview(service, payload))
    assert imported["status"] == "succeeded"

    with sqlite3.connect(service.repository.database_path) as connection:
        connection.execute("UPDATE purchase_events SET parser_version=12 WHERE source_row=2")
        connection.commit()

    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert event.document_identity_status == "legacy_document_identity_unverified"
    assert event.document_stable_reference == "DOC-STABLE-1"
    assert event.document_line_number == "1"
    assert event.price_usable is False
    assert event.amount_gross == Decimal("20")
    assert event.effective_unit_price_gross == Decimal("10")

    lookup = OneCHistoryProvider(service.repository).lookup(_operation_intent())
    assert lookup.outcome == HistoryMatchOutcome.REVIEW
    assert lookup.selected_offer is None
    assert lookup.candidates[0].price is None
    assert lookup.candidates[0].data_provenance["document_identity_status"] == (
        "legacy_document_identity_unverified"
    )


def test_group_document_reference_is_not_inherited_by_detail_events(tmp_path):
    path = tmp_path / "group-document-reference.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    rows = (
        (9, ["Код номенклатуры", "Наименование", "Ед. изм.", None, None, None, None, None, None, None,
             "Идентификатор документа", "Номер позиции"]),
        (10, [None, None, "Ед. изм.", "Цена с НДС", "Количество", "Сумма с НДС", "Дата документа",
              "Тип документа", "Документ прихода", "Контрагент", "Валюта", None]),
        (11, ["GROUP-1", "Клапан М-500", "шт", None, None, None, None, None, None, None, "DOC-GROUP", "1"]),
        (12, [None, None, "шт", 10, 2, 20, datetime(2026, 8, 1), "Поступление товаров и услуг",
              "Поступление товаров и услуг №1", "Поставщик", "RUB", None]),
    )
    for row_number, values in rows:
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)

    detected, parsed = _parse_detected_workbook(path)

    assert detected["layout_type"] == "hierarchical_grouped"
    assert (detected["group_header_row"], detected["event_header_row"]) == (9, 10)
    event = parsed.events[0]
    assert event.source_facts["document_stable_reference"] is None
    assert event.source_facts["document_line_number"] is None
    assert event.optional_facts["document_stable_reference"] is None
    assert event.optional_facts["document_line_number"] is None
    assert event.source_facts["document_identity_status"] == "unverified"
    event_row = next(row for row in parsed.row_ledger if row.role == "event")
    assert event_row.source_row == 12
    assert event_row.classification_basis["document_identity_status"] == "unverified"



@pytest.mark.parametrize(
    ("amount", "quantity", "reported", "expected"),
    [
        (Decimal("1"), Decimal("8"), None, Decimal("0.125")),
        (Decimal("-20"), Decimal("2"), Decimal("-10"), Decimal("-10")),
        (Decimal("1"), Decimal("0"), Decimal("9"), Decimal("9")),
        (Decimal("NaN"), Decimal("2"), Decimal("9"), None),
        (Decimal("Infinity"), Decimal("2"), Decimal("9"), None),
        (Decimal("1"), Decimal("Infinity"), Decimal("9"), None),
        (Decimal("1e999999"), Decimal("1e-18"), None, None),
    ],
)
def test_effective_unit_price_rejects_nonfinite_values_and_keeps_isolated_division(
    amount, quantity, reported, expected,
):
    assert _effective_unit_price(amount, quantity, reported) == expected


@pytest.mark.parametrize(
    ("field", "raw_value"),
    [
        ("quantity", "12abc34"),
        ("reported_unit_price_gross", "1,234"),
        ("amount_gross", "10/20"),
    ],
)
def test_invalid_event_number_is_preserved_and_blocks_derived_price(tmp_path, field, raw_value):
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода",
        "Контрагент", "Артикул",
    ]
    values = {
        "item_code": "NUM-1", "item_name": "Клапан М-500", "unit": "шт",
        "quantity": "2", "reported_unit_price_gross": "10", "amount_gross": "20",
        "document_date": datetime(2026, 6, 1), "document_reference": "Поступление №1",
        "counterparty": "Поставщик", "article": "ART-NUM-1",
    }
    field_columns = {
        "quantity": "quantity", "reported_unit_price_gross": "reported_unit_price_gross",
        "amount_gross": "amount_gross",
    }
    values[field_columns[field]] = raw_value
    row = [
        values["item_code"], values["item_name"], values["unit"], values["quantity"],
        values["reported_unit_price_gross"], values["amount_gross"], values["document_date"],
        values["document_reference"], values["counterparty"], values["article"],
    ]
    path = tmp_path / f"invalid-{field}.xlsx"
    _xlsx_bytes(path, headers=headers, rows=[row])

    _detected, parsed = _parse_detected_workbook(path)

    event = parsed.events[0]
    assert event.price_usable is False
    assert event.effective_unit_price_gross is None
    assert event.source_facts[field] == raw_value
    expected_status = "ambiguous" if raw_value == "1,234" else "invalid"
    assert event.source_facts[f"{field}_parse_status"] == expected_status
    if field == "quantity":
        assert event.quantity is None
    if field == "reported_unit_price_gross":
        assert event.reported_unit_price_gross is None
    if field == "amount_gross":
        assert event.amount_gross is None


def test_invalid_numeric_provenance_survives_activation_and_blocks_safe_match(tmp_path):
    service = _make_service(tmp_path / "service")
    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество",
        "Цена с НДС", "Сумма с НДС", "Дата документа", "Документ прихода",
        "Контрагент", "Артикул",
    ]
    path = tmp_path / "invalid-amount-provenance.xlsx"
    _xlsx_bytes(
        path,
        headers=headers,
        rows=[[
            "NUM-1", "Клапан М-500", "шт", 2, 10, "10/20",
            datetime(2026, 6, 1), "Поступление №1", "Поставщик", "ART-NUM-1",
        ]],
    )
    _preview, activation = asyncio.run(_import_preview(service, path.read_bytes()))
    assert activation["status"] == "succeeded"
    with sqlite3.connect(service.repository.database_path) as connection:
        source_facts = json.loads(connection.execute(
            "SELECT source_facts_json FROM purchase_events ORDER BY source_row LIMIT 1"
        ).fetchone()[0])
    assert source_facts["amount_gross"] == "10/20"
    assert source_facts["amount_gross_parse_status"] == "invalid"
    snapshot = service.repository.read_catalog_snapshot()
    assert snapshot is not None
    event = snapshot.items[0].events[0]
    assert event.numeric_values_valid is False
    intent = ProductIntent(
        source_row_id="numeric-regression",
        source_text="Клапан М-500",
        normalized_name="Клапан М-500",
        article="ART-NUM-1",
        unit="шт",
        model="",
        required_attributes={},
        search_queries=[],
    )
    result = OneCHistoryProvider(service.repository).lookup(intent)
    assert result.outcome == HistoryMatchOutcome.REVIEW
    assert result.outcome != HistoryMatchOutcome.SAFE_MATCH


def test_effective_unit_price_is_context_independent_and_preserves_source_values(tmp_path):
    path = tmp_path / "decimal-context.xlsx"
    _xlsx_bytes(
        path,
        rows=[
            ["Расходный материал, кг", None, None, None, None, None, None, None, None],
            [None, "10.12", 3, "30.35", datetime(2026, 7, 1), "Поступление №1", "Контрагент", None, None],
        ],
    )
    detected = detect_workbook(path)
    original_context = getcontext().copy()
    serialized_results = []
    try:
        for context in (Context(prec=4, rounding=ROUND_DOWN), Context(prec=80, rounding=ROUND_UP)):
            setcontext(context)
            parsed = parse_workbook(
                path, filename="decimal-context.xlsx", file_sha256="1" * 64,
                sheet_name=detected["sheet_name"], header_row=detected["header_row"],
                headers=detected["headers"], layout_type=detected["layout_type"],
                field_mapping=detected["field_mapping"],
                item_name_parse_strategy=detected["item_name_parse_strategy"],
            )
            event = parsed.events[0]
            serialized_results.append(event.effective_unit_price_gross)
            assert event.quantity == "3"
            assert event.amount_gross == "30.35"
            assert event.reported_unit_price_gross == "10.12"
            with localcontext(Context(prec=EFFECTIVE_UNIT_PRICE_PRECISION)):
                expected = Decimal("30.35") / Decimal("3")
            assert Decimal(event.effective_unit_price_gross) == expected
            with localcontext(Context(prec=60)):
                assert Decimal(event.effective_unit_price_gross).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                ) == Decimal("10.12")
        assert serialized_results[0] == serialized_results[1]
        assert len(Decimal(serialized_results[0]).as_tuple().digits) == EFFECTIVE_UNIT_PRICE_PRECISION
    finally:
        setcontext(original_context)


def test_effective_unit_price_handles_terminating_quotient(tmp_path):
    path = tmp_path / "terminating-price.xlsx"
    _xlsx_bytes(
        path,
        rows=[
            ["Кабель, м", None, None, None, None, None, None, None, None],
            [None, "0.13", 8, "1", datetime(2026, 7, 1), "Поступление №1", "Контрагент", None, None],
        ],
    )
    detected = detect_workbook(path)
    parsed = parse_workbook(
        path, filename="terminating-price.xlsx", file_sha256="2" * 64,
        sheet_name=detected["sheet_name"], header_row=detected["header_row"],
        headers=detected["headers"], layout_type=detected["layout_type"],
        field_mapping=detected["field_mapping"],
        item_name_parse_strategy=detected["item_name_parse_strategy"],
    )
    assert parsed.events[0].effective_unit_price_gross == "0.125"


def test_display_repeat_metric_preserves_punctuation_and_normalizes_case_whitespace(tmp_path):
    path = tmp_path / "display-repeat-keys.xlsx"
    _xlsx_bytes(
        path,
        rows=[
            ["Датчик-А, шт", None, None, None, None, None, None, None, None],
            [None, 1, 1, 1, datetime(2026, 7, 1), "Поступление №1", None, None, None],
            ["Датчик А, шт", None, None, None, None, None, None, None, None],
            [None, 1, 1, 1, datetime(2026, 7, 2), "Поступление №2", None, None, None],
            ["  Крепёж B, шт", None, None, None, None, None, None, None, None],
            [None, 1, 1, 1, datetime(2026, 7, 3), "Поступление №3", None, None, None],
            ["крепёж   b, шт", None, None, None, None, None, None, None, None],
            [None, 1, 1, 1, datetime(2026, 7, 4), "Поступление №4", None, None, None],
        ],
    )
    detected = detect_workbook(path)
    parsed = parse_workbook(
        path, filename="display-repeat-keys.xlsx", file_sha256="3" * 64,
        sheet_name=detected["sheet_name"], header_row=detected["header_row"],
        headers=detected["headers"], layout_type=detected["layout_type"],
        field_mapping=detected["field_mapping"],
        item_name_parse_strategy=detected["item_name_parse_strategy"],
    )
    assert parsed.repeated_display_label_count == 1
    assert parsed.normalized_display_collision_count == 2
    assert parsed.group_count == parsed.item_count == 4


def test_current_unit_vocabulary_has_conservative_normalization():
    expected = {"шт": "piece", "кг": "kilogram", "м": "meter", "м2": "square_meter", "л": "litre", "Пар": "pair", "м3": "cubic_meter", "компл": "set", "пог. м": "meter", "упак": "pack", "г": "gram", "боб": "bobbin", "т": "tonne", "мл": "millilitre"}
    assert {unit: normalize_unit_family(unit) for unit in expected} == expected
    assert normalize_unit_family("неизвестная ед.") is None


def test_synthetic_tdsheet_acceptance_profile_and_price_rounding(tmp_path):
    units = ["шт", "кг", "м", "м2", "л", "Пар", "м3", "компл", "пог. м", "упак", "г", "боб", "т", "мл"]
    path = tmp_path / "accepted-profile.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for index in range(1, 9):
        sheet.append([f"Параметр отчёта {index}"])
    sheet.append(["Номенклатура, ед. изм."])
    sheet.merge_cells("A9:K9")
    sheet.append(["Цена с НДС", None, None, "Количество", "Сумма с НДС", "Дата", "Документ прихода", None, None, "Контрагент", "Договор"])
    sheet.merge_cells("A10:C10")
    sheet.merge_cells("G10:I10")
    event_index = 0

    for group_index in range(3066):
        if group_index < 52:
            label_key = group_index % 26
            item_label = f"Повторяющаяся группа {label_key}"
            unit = units[label_key % len(units)]
        else:
            item_label = f"Номенклатура {group_index}"
            unit = units[group_index % len(units)]
        group_row = sheet.max_row + 1
        sheet.append([f"{item_label}, {unit}"] + [None] * 10)
        if group_index < 3:
            sheet.merge_cells(start_row=group_row, start_column=1, end_row=group_row, end_column=11)
        event_count_for_group = 1458 if group_index == 3065 else 1
        for _ in range(event_count_for_group):
            if event_index < 4081:
                reference = f"Поступление товаров и услуг №{event_index + 1}"
                counterparty = f"Контрагент {event_index % 264 + 1}"
            elif event_index < 4521:
                reference = f"Авансовый отчет №{event_index - 4080}"
                counterparty = None
            else:
                reference = f"Корректировка поступления №{event_index - 4520}"
                counterparty = None
            event_date = datetime(2026, 6, 23) if event_index == 0 else (
                datetime(2026, 9, 22) if event_index == 4522 else datetime(2026, 7, 1)
            )
            is_correction = event_index >= 4521
            if is_correction:
                price = amount = None
                quantity = 1
            elif event_index < 1190:
                price, quantity, amount = "10.12", 3, "30.35"
            else:
                price, quantity, amount = "10.12", 1, "10.12"
            detail_row = sheet.max_row + 1
            sheet.append([
                price, None, None, quantity, amount, event_date, reference,
                None, None, counterparty, None,
            ])
            if event_index < 5:
                sheet.merge_cells(start_row=detail_row, start_column=1, end_row=detail_row, end_column=3)
                sheet.merge_cells(start_row=detail_row, start_column=7, end_row=detail_row, end_column=9)
            event_index += 1
    workbook.save(path)

    detected = detect_workbook(path)
    parsed = parse_workbook(
        path, filename="accepted-profile.xlsx", file_sha256="e" * 64,
        sheet_name=detected["sheet_name"], header_row=detected["header_row"], headers=detected["headers"],
        layout_type=detected["layout_type"], field_mapping=detected["field_mapping"],
        item_name_parse_strategy=detected["item_name_parse_strategy"],
        group_header_row=detected["group_header_row"], event_header_row=detected["event_header_row"],
        group_headers=detected["group_headers"], group_field_mapping=detected["group_field_mapping"],
        event_field_mapping=detected["event_field_mapping"],
        group_header_signature=detected["group_header_signature"],
        event_header_signature=detected["event_header_signature"],
    )

    assert parsed.physical_row_count == 7599
    assert detected["group_header_row"] == 9 and detected["event_header_row"] == 10
    assert detected["group_field_mapping"]["item_name"] == 0
    assert detected["event_field_mapping"]["reported_unit_price_gross"] == 0
    assert detected["event_field_mapping"]["quantity"] == 3
    assert parsed.group_count == 3066
    assert len(parsed.events) == 4523
    assert parsed.document_type_counts == {
        "Поступление товаров и услуг": 4081,
        "Авансовый отчет": 440,
        "Корректировка поступления": 2,
    }
    assert parsed.distinct_counterparty_count == 264
    assert parsed.unit_vocabulary_count == 14
    assert parsed.period_start == "2026-06-23"
    assert parsed.period_end == "2026-09-22"
    assert parsed.repeated_display_label_count == 26
    assert parsed.normalized_display_collision_count == 26
    assert parsed.events[0].item_name.startswith("Повторяющаяся группа")
    assert parsed.events[0].reported_unit_price_gross == "10.12"

    advances = [event for event in parsed.events if event.document_type == "Авансовый отчет"]
    corrections = [event for event in parsed.events if event.document_type == "Корректировка поступления"]
    assert len(advances) == 440 and all(not event.counterparty for event in advances)
    assert len(corrections) == 2
    assert all(event.quantity and event.document_date and event.document_reference for event in corrections)
    assert all(event.reported_unit_price_gross is None and event.amount_gross is None for event in corrections)

    rounded_price_mismatches = [
        event for event in parsed.events
        if event.reported_unit_price_gross and event.amount_gross
        and Decimal(event.reported_unit_price_gross) * Decimal(event.quantity) != Decimal(event.amount_gross)
    ]
    assert len(rounded_price_mismatches) == 1190
    for event in rounded_price_mismatches:
        reported = Decimal(event.reported_unit_price_gross)
        effective = Decimal(event.effective_unit_price_gross)
        amount = Decimal(event.amount_gross)
        quantity = Decimal(event.quantity)
        with localcontext(Context(prec=EFFECTIVE_UNIT_PRICE_PRECISION)):
            assert effective == amount / quantity
        with localcontext(Context(prec=60)):
            assert effective.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == reported
            assert abs(effective - reported) <= Decimal("0.005")


def test_group_level_identity_and_descriptive_facts_are_inherited_by_detail_events(tmp_path):
    path = tmp_path / "group-facts.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append(["Номенклатура", "Код номенклатуры", "Артикул", "Цена", "Количество", "Сумма", "Дата", "Документ"])
    sheet.append(["Цена с НДС", "Код номенклатуры", "Артикул", "Количество", "Сумма с НДС", "Дата", "Документ прихода"])
    sheet.append(["Позиция, м", "00123", "ART-9", None, None, None, None, None])
    sheet.append(["4.5", None, None, 2, "9", datetime(2026, 6, 1), "Поступление товаров и услуг №1"])
    workbook.save(path)

    detected = detect_workbook(path)
    parsed = parse_workbook(
        path, filename="group-facts.xlsx", file_sha256="f" * 64,
        sheet_name=detected["sheet_name"], header_row=detected["header_row"],
        headers=detected["headers"], layout_type=detected["layout_type"],
        field_mapping=detected["field_mapping"],
        item_name_parse_strategy=detected["item_name_parse_strategy"],
        group_header_row=detected["group_header_row"], event_header_row=detected["event_header_row"],
        group_headers=detected["group_headers"], group_field_mapping=detected["group_field_mapping"],
        event_field_mapping=detected["event_field_mapping"],
    )

    event = parsed.events[0]
    assert event.item_name == "Позиция"
    assert event.item_code == "00123"
    assert event.optional_facts["article"] == "ART-9"
    assert event.source_facts["group_item_code"] == "00123"
    assert event.source_facts["group_article"] == "ART-9"
    assert event.reported_unit_price_gross == "4.5"

    service = _make_service(tmp_path / "service")
    preview = asyncio.run(service.create_preview(_upload(path.read_bytes())))
    assert preview["mapping_required"] is False
    request = ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
        header_row=preview["header_row"], group_header_row=preview["group_header_row"],
        event_header_row=preview["event_header_row"], layout_type=preview["layout_type"],
        field_mapping=preview["field_mapping"],
        group_field_mapping=preview["group_field_mapping"],
        event_field_mapping=preview["event_field_mapping"],
        item_name_parse_strategy=preview["item_name_parse_strategy"],
    )
    result = asyncio.run(service.import_confirmed(request))
    assert result["status"] == "succeeded"
    with sqlite3.connect(service.repository.database_path) as connection:
        stored = connection.execute(
            "SELECT item_code,item_name,reported_unit_price_gross_decimal,optional_facts_json,source_facts_json FROM purchase_events"
        ).fetchone()
    assert stored[0] == "00123" and stored[1] == "Позиция"
    assert stored[2] == "4.5"
    assert json.loads(stored[3])["article"] == "ART-9"
    assert json.loads(stored[4])["group_item_code"] == "00123"


def test_hierarchical_event_without_group_fails_closed(tmp_path):
    path = tmp_path / "orphan-event.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    sheet.append(["Номенклатура, ед. изм."])
    sheet.merge_cells("A1:K1")
    sheet.append(["Цена с НДС", None, None, "Количество", "Сумма с НДС", "Дата", "Документ прихода", None, None, "Контрагент", "Договор"])
    sheet.merge_cells("A2:C2")
    sheet.merge_cells("G2:I2")
    sheet.append(["12", None, None, 1, "12", datetime(2026, 6, 1), "Поступление №1", None, None, "Поставщик", None])
    sheet.merge_cells("A3:C3")
    sheet.merge_cells("G3:I3")
    workbook.save(path)
    detected = detect_workbook(path)

    with pytest.raises(OneCImportError, match="без предшествующей группы"):
        parse_workbook(
            path, filename="orphan-event.xlsx", file_sha256="0" * 64,
            sheet_name=detected["sheet_name"], header_row=detected["header_row"],
            headers=detected["headers"], layout_type=detected["layout_type"],
            field_mapping=detected["field_mapping"],
            item_name_parse_strategy=detected["item_name_parse_strategy"],
            group_header_row=detected["group_header_row"], event_header_row=detected["event_header_row"],
            group_headers=detected["group_headers"], group_field_mapping=detected["group_field_mapping"],
            event_field_mapping=detected["event_field_mapping"],
        )


def test_active_snapshot_keeps_immutable_mapping_profile_revision(tmp_path):
    service = _make_service(tmp_path)
    payload = _xlsx_bytes(tmp_path / "profiled.xlsx", rows=_hierarchical_rows())
    _preview, result = asyncio.run(_import_preview(service, payload, save_profile=True, profile_name="Исходный профиль"))
    profile = service.repository.profile(result["profile_id"])
    active = service.repository.active_metadata()
    provenance = active["mapping_provenance"]

    assert profile.revision == 1
    assert provenance["profile_id"] == profile.profile_id
    assert provenance["profile_revision"] == 1
    assert provenance["fingerprint"]
    assert provenance["layout_type"] == "hierarchical_grouped"
    assert provenance["group_field_mapping"]
    assert provenance["event_field_mapping"]

    updated = service.repository.save_profile(profile.model_copy(update={"name": "Переименованный профиль"}))
    assert updated.revision == 2
    assert service.repository.delete_profile(profile.profile_id) is True
    assert service.repository.active_metadata()["mapping_provenance"] == provenance


def test_sourcing_status_is_an_allowlisted_aggregate_projection(tmp_path):
    service = _make_service(tmp_path)
    payload = _xlsx_bytes(tmp_path / "private-source-name.xlsx", rows=_hierarchical_rows())
    asyncio.run(_import_preview(service, payload, filename="private-source-name.xlsx"))

    status = service.repository.sourcing_status()

    assert set(status) == {
        "available", "catalog_version", "period_start", "period_end", "imported_at",
        "item_count", "event_count", "usable_price_event_count",
    }
    assert status["available"] is True
    assert status["period_start"] == "2026-06-23"
    assert status["period_end"] == "2026-09-22"
    assert status["event_count"] == 3
    assert status["item_count"] == 3
    assert status["catalog_version"]
    assert status["imported_at"]
    assert all("private-source-name" not in str(value) for value in status.values())


def test_sourcing_status_without_snapshot_has_stable_unavailable_shape(tmp_path):
    repository = _make_service(tmp_path).repository
    status = repository.sourcing_status()

    assert status == {
        "available": False,
        "catalog_version": None,
        "period_start": None,
        "period_end": None,
        "imported_at": None,
        "item_count": 0,
        "event_count": 0,
        "usable_price_event_count": 0,
    }

    repository.database_path.write_bytes(b"not a valid sqlite snapshot")
    assert repository.sourcing_status() == status


def test_manually_changed_mapping_does_not_claim_an_unmodified_saved_profile(tmp_path):
    service = _make_service(tmp_path)
    payload = _xlsx_bytes(tmp_path / "profiled.xlsx", rows=_hierarchical_rows())
    asyncio.run(_import_preview(service, payload, save_profile=True, profile_name="Профиль"))
    changed_rows = _hierarchical_rows()
    changed_rows[1][1] = "11.00"
    changed_payload = _xlsx_bytes(tmp_path / "profiled-updated.xlsx", rows=changed_rows)
    preview = asyncio.run(service.create_preview(_upload(changed_payload)))
    changed_mapping = dict(preview["field_mapping"])
    changed_mapping["counterparty"] = None
    analyzed = asyncio.run(service.analyze_preview(preview["preview_id"], PreviewMappingRequest(
        sheet_name=preview["sheet_name"], header_row=preview["header_row"],
        layout_type=preview["layout_type"], field_mapping=changed_mapping,
        item_name_parse_strategy=preview["item_name_parse_strategy"],
    )))
    result = asyncio.run(service.import_confirmed(ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=analyzed["sheet_name"],
        header_row=analyzed["header_row"], layout_type=analyzed["layout_type"],
        field_mapping=analyzed["field_mapping"],
        item_name_parse_strategy=analyzed["item_name_parse_strategy"],
    )))

    provenance = result["active_import"]["mapping_provenance"]
    assert provenance["profile_id"] is None
    assert provenance["profile_revision"] is None
    assert provenance["event_field_mapping"]["counterparty"] is None


def test_activation_replace_failure_keeps_previous_snapshot(tmp_path, monkeypatch):
    service = _make_service(tmp_path)
    first_payload = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    _first_preview, first = asyncio.run(_import_preview(service, first_payload))
    old_bytes = service.repository.database_path.read_bytes()
    old_ledger_rows, old_groups = _read_row_ledger(service.repository)
    old_ledger_sha256 = first["active_import"]["row_ledger"]["row_ledger_sha256"]
    second_rows = _hierarchical_rows()
    second_rows[1][1] = "99.00"
    second_payload = _xlsx_bytes(tmp_path / "second.xlsx", rows=second_rows)
    second_sha = hashlib.sha256(second_payload).hexdigest()
    original_replace = __import__("os").replace

    def fail_snapshot_replace(source, destination):
        if Path(destination) == service.repository.database_path:
            raise OSError("injected replace failure")
        return original_replace(source, destination)

    monkeypatch.setattr("averon_import.services.one_c_history.repository.os.replace", fail_snapshot_replace)
    with pytest.raises(OneCImportError, match="Текущий снимок не изменён"):
        asyncio.run(_import_preview(service, second_payload))

    assert service.repository.database_path.read_bytes() == old_bytes
    active = service.repository.active_metadata()
    assert active["sha256"] == first["active_import"]["sha256"]
    assert active["original_source"]["sha256"] == first["active_import"]["sha256"]
    assert service.repository.has_valid_original_source(active)
    assert service.repository.read_original_source(active["sha256"]) == first_payload
    assert _read_row_ledger(service.repository) == (old_ledger_rows, old_groups)
    assert active["row_ledger"]["row_ledger_sha256"] == old_ledger_sha256
    # A crash before snapshot replacement may leave a harmless unreferenced archive.
    assert service.repository.read_original_source(second_sha) == second_payload


def test_incomplete_staging_row_ledger_cannot_replace_active_snapshot(tmp_path, monkeypatch):
    service = _make_service(tmp_path)
    first_payload = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    _preview, first = asyncio.run(_import_preview(service, first_payload))
    old_bytes = service.repository.database_path.read_bytes()
    old_ledger = _read_row_ledger(service.repository)
    second_rows = _hierarchical_rows()
    second_rows[1][1] = "99.00"
    second_payload = _xlsx_bytes(tmp_path / "second.xlsx", rows=second_rows)
    original_build = service.repository.build_staging_snapshot

    def remove_staging_ledger_row(*args, **kwargs):
        staging = original_build(*args, **kwargs)
        connection = service.repository._connect(staging)
        try:
            connection.execute(
                "DELETE FROM source_row_ledger WHERE source_row=("
                "SELECT MIN(source_row) FROM source_row_ledger WHERE role='event')"
            )
            connection.commit()
        finally:
            connection.close()
        return staging

    monkeypatch.setattr(service.repository, "build_staging_snapshot", remove_staging_ledger_row)
    with pytest.raises(OneCImportError, match="Реестр строк"):
        asyncio.run(_import_preview(service, second_payload))

    active = service.repository.active_metadata()
    assert service.repository.database_path.read_bytes() == old_bytes
    assert active["sha256"] == first["active_import"]["sha256"]
    assert _read_row_ledger(service.repository) == old_ledger
    assert service.repository.has_valid_row_ledger(active)


def test_original_source_write_failure_keeps_previous_snapshot_and_archive(tmp_path, monkeypatch):
    service = _make_service(tmp_path)
    first_payload = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    _first_preview, first = asyncio.run(_import_preview(service, first_payload))
    old_bytes = service.repository.database_path.read_bytes()
    second_rows = _hierarchical_rows()
    second_rows[1][1] = "98.00"
    second_payload = _xlsx_bytes(tmp_path / "second.xlsx", rows=second_rows)
    second_sha = hashlib.sha256(second_payload).hexdigest()
    second_path = service.repository.original_sources_root / second_sha[:2] / f"{second_sha}.xlsx"
    original_replace = os.replace

    def fail_source_replace(source, destination):
        if Path(destination) == second_path:
            raise OSError("injected original source write failure")
        return original_replace(source, destination)

    monkeypatch.setattr("averon_import.services.one_c_history.repository.os.replace", fail_source_replace)
    with pytest.raises(OneCImportError, match="Не удалось активировать историю"):
        asyncio.run(_import_preview(service, second_payload))

    active = service.repository.active_metadata()
    assert service.repository.database_path.read_bytes() == old_bytes
    assert active["sha256"] == first["active_import"]["sha256"]
    assert service.repository.read_original_source(active["sha256"]) == first_payload
    assert not second_path.exists()
    assert not list(second_path.parent.glob(".source-*.tmp"))


def test_activation_rechecks_original_source_hash_before_snapshot_replace(tmp_path, monkeypatch):
    service = _make_service(tmp_path)
    first_payload = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    _first_preview, first = asyncio.run(_import_preview(service, first_payload))
    old_bytes = service.repository.database_path.read_bytes()
    second_rows = _hierarchical_rows()
    second_rows[1][1] = "97.00"
    second_payload = _xlsx_bytes(tmp_path / "second.xlsx", rows=second_rows)
    original_build = service.repository.build_staging_snapshot
    second_sha = hashlib.sha256(second_payload).hexdigest()
    second_path = service.repository.original_sources_root / second_sha[:2] / f"{second_sha}.xlsx"

    def corrupt_source_after_staging(*args, **kwargs):
        staging = original_build(*args, **kwargs)
        os.chmod(second_path, 0o600)
        second_path.write_bytes(b"tampered between staging and activation")
        return staging

    monkeypatch.setattr(service.repository, "build_staging_snapshot", corrupt_source_after_staging)
    with pytest.raises(OneCImportError, match="Исходный XLSX не подтверждён"):
        asyncio.run(_import_preview(service, second_payload))

    active = service.repository.active_metadata()
    assert service.repository.database_path.read_bytes() == old_bytes
    assert active["sha256"] == first["active_import"]["sha256"]
    assert service.repository.has_valid_original_source(active)
    assert service.repository.read_original_source(active["sha256"]) == first_payload


def test_post_replace_directory_sync_failure_reports_committed_snapshot(tmp_path, monkeypatch):
    service = _make_service(tmp_path)
    first_payload = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    _first_preview, first = asyncio.run(_import_preview(service, first_payload))
    second_rows = _hierarchical_rows()
    second_rows[1][1] = "77.00"
    second_payload = _xlsx_bytes(tmp_path / "second.xlsx", rows=second_rows)

    def fail_directory_sync():
        raise OSError("injected directory fsync failure")

    monkeypatch.setattr(service.repository, "_fsync_directory", fail_directory_sync)
    _preview, result = asyncio.run(_import_preview(service, second_payload))

    assert result["status"] == "succeeded"
    assert result["active_import"]["sha256"] != first["active_import"]["sha256"]
    assert result["warnings"]
    assert service.repository.active_metadata()["sha256"] == result["active_import"]["sha256"]


def test_status_bookkeeping_failure_after_replace_does_not_claim_old_snapshot(tmp_path, monkeypatch):
    service = _make_service(tmp_path)
    first_payload = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    _first_preview, first = asyncio.run(_import_preview(service, first_payload))
    second_rows = _hierarchical_rows()
    second_rows[1][1] = "88.00"
    second_payload = _xlsx_bytes(tmp_path / "second.xlsx", rows=second_rows)
    original_record = service.repository.record_attempt

    def fail_success_status(status, **kwargs):
        if status == "succeeded":
            raise OSError("injected status bookkeeping failure")
        return original_record(status, **kwargs)

    monkeypatch.setattr(service.repository, "record_attempt", fail_success_status)
    _preview, result = asyncio.run(_import_preview(service, second_payload))

    assert result["status"] == "succeeded"
    assert result["active_import"]["sha256"] != first["active_import"]["sha256"]
    assert result["active_import"]["sha256"] == service.repository.active_metadata()["sha256"]
    assert result["warnings"]


def test_preview_is_bounded_path_free_and_deletes_temp_after_success(tmp_path):
    service = _make_service(tmp_path)
    payload = _xlsx_bytes(tmp_path / "source.xlsx", rows=_hierarchical_rows())
    preview, result = asyncio.run(_import_preview(service, payload, "C:\\private\\report.xlsx"))
    assert result["status"] == "succeeded"
    assert len(preview["sample"]) <= 12
    assert str(service.temp_root) not in json.dumps(preview)
    assert "C:\\private" not in json.dumps(preview)
    assert not list(service.temp_root.glob("pending-*.xlsx"))
    active = service.repository.active_metadata()
    assert active["price_basis"] == "gross_including_vat"
    assert active["event_count"] == 3
    assert active["physical_row_count"] == 7
    assert active["distinct_counterparty_count"] == 1
    assert active["identity_quality"] == "degraded_missing_stable_code"
    with sqlite3.connect(service.repository.database_path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT COUNT(*) FROM purchase_events").fetchone()[0] == 3


def test_preview_ownership_busy_retry_profile_permission_and_actor_audit(tmp_path):
    service = _make_service(tmp_path)
    payload = _xlsx_bytes(tmp_path / "owned.xlsx", rows=_hierarchical_rows())
    registry = OneCHistoryActivityRegistry()
    service.activity_registry = registry

    async def exercise():
        preview = await service.create_preview(_upload(payload), owner_key="user:a")
        other_mapping = PreviewMappingRequest(
            sheet_name=preview["sheet_name"],
            header_row=preview["header_row"],
            layout_type=preview["layout_type"],
            field_mapping=preview["field_mapping"],
            group_header_row=preview.get("group_header_row"),
            event_header_row=preview.get("event_header_row"),
            group_field_mapping=preview.get("group_field_mapping") or {},
            event_field_mapping=preview.get("event_field_mapping") or {},
            item_name_parse_strategy=preview["item_name_parse_strategy"],
        )
        with pytest.raises(OneCImportError):
            await service.inspect_preview_sheet(preview["preview_id"], preview["sheet_name"], owner_key="user:b")
        with pytest.raises(OneCImportError):
            await service.analyze_preview(preview["preview_id"], other_mapping, owner_key="user:b")

        inspected = await service.inspect_preview_sheet(
            preview["preview_id"], preview["sheet_name"], owner_key="user:a",
        )
        assert inspected["sheet_name"] == preview["sheet_name"]
        analyzed = await service.analyze_preview(preview["preview_id"], other_mapping, owner_key="user:a")
        request = ImportMappingRequest(
            preview_id=preview["preview_id"],
            sheet_name=analyzed["sheet_name"],
            header_row=analyzed["header_row"],
            group_header_row=analyzed.get("group_header_row"),
            event_header_row=analyzed.get("event_header_row"),
            layout_type=analyzed["layout_type"],
            field_mapping=analyzed["field_mapping"],
            group_field_mapping=analyzed.get("group_field_mapping") or {},
            event_field_mapping=analyzed.get("event_field_mapping") or {},
            item_name_parse_strategy=analyzed["item_name_parse_strategy"],
        )
        with pytest.raises(OneCImportError):
            await service.import_confirmed(request, owner_key="user:b")
        assert preview["preview_id"] in service._pending

        with pytest.raises(PermissionError):
            await service.import_confirmed(
                request.model_copy(update={"save_profile": True, "profile_name": "Глобальный"}),
                owner_key="user:a", can_manage_profiles=False,
            )
        assert preview["preview_id"] in service._pending

        reader = registry.acquire_sourcing()
        with pytest.raises(OneCHistoryActivityConflict) as busy:
            await service.import_confirmed(request, owner_key="user:a")
        assert busy.value.code == "ONE_C_HISTORY_IN_USE"
        record = service._pending[preview["preview_id"]]
        assert record.path.is_file()
        assert record.analysis_key == service._analysis_key(record.detected)
        reader.release()

        actor = {"user_id": "user-a-id", "username": "colleague", "role": "user"}
        result = await service.import_confirmed(request, owner_key="user:a", actor=actor, can_manage_profiles=False)
        second_preview = await service.create_preview(_upload(payload), owner_key="user:b")
        second_result = await service.import_confirmed(
            request.model_copy(update={"preview_id": second_preview["preview_id"]}),
            owner_key="user:b",
            actor={"user_id": "user-b-id", "username": "another-user", "role": "user"},
            can_manage_profiles=False,
        )
        return preview, result, second_result

    preview, result, second_result = asyncio.run(exercise())
    assert result["status"] == "succeeded"
    assert second_result["status"] == "already_active" and second_result["idempotent"] is True
    assert result["active_import"]["semantic_import_fingerprint"] == second_result["active_import"]["semantic_import_fingerprint"]
    assert preview["preview_id"] not in service._pending
    audit = service.repository.public_status()["recent_audit"]
    assert audit[-2]["user_id"] == "user-a-id"
    assert audit[-2]["username"] == "colleague"
    assert audit[-2]["role"] == "user"
    assert audit[-2]["outcome"] == "succeeded"
    assert audit[-2]["catalog_version"] == service.repository.catalog_version()
    assert audit[-1]["user_id"] == "user-b-id"
    assert audit[-1]["outcome"] == "already_active"
    active = service.repository.active_metadata()
    assert "user_id" not in active and "username" not in active


def test_two_concurrent_final_imports_fail_fast_and_second_preview_retries_safely(tmp_path):
    service = _make_service(tmp_path)
    registry = OneCHistoryActivityRegistry()
    service.activity_registry = registry
    payload = _flat_xlsx_bytes(tmp_path / "shared-import.xlsx")

    async def prepare():
        await _import_preview(
            service,
            _flat_xlsx_bytes(tmp_path / "previous-active.xlsx", name="Предыдущая история"),
        )
        previous_active = service.repository.active_metadata()
        first = await service.create_preview(_upload(payload), owner_key="user:first")
        second = await service.create_preview(_upload(payload), owner_key="user:second")

        def request_for(preview):
            return ImportMappingRequest(
                preview_id=preview["preview_id"],
                sheet_name=preview["sheet_name"],
                header_row=preview["header_row"],
                group_header_row=preview.get("group_header_row"),
                event_header_row=preview.get("event_header_row"),
                layout_type=preview["layout_type"],
                field_mapping=preview["field_mapping"],
                group_field_mapping=preview.get("group_field_mapping") or {},
                event_field_mapping=preview.get("event_field_mapping") or {},
                item_name_parse_strategy=preview["item_name_parse_strategy"],
            )

        return previous_active, first, second, request_for(first), request_for(second)

    previous_active, first_preview, second_preview, first_request, second_request = asyncio.run(prepare())
    build_entered = Event()
    allow_build = Event()
    original_build = service.repository.build_staging_snapshot

    def blocked_build(*args, **kwargs):
        build_entered.set()
        if not allow_build.wait(timeout=10):
            raise TimeoutError("test did not release the staged import")
        return original_build(*args, **kwargs)

    service.repository.build_staging_snapshot = blocked_build
    with ThreadPoolExecutor(max_workers=1) as pool:
        first_future = pool.submit(
            lambda: asyncio.run(service.import_confirmed(first_request, owner_key="user:first"))
        )
        try:
            assert build_entered.wait(timeout=10), "first import did not enter staging while holding its writer lease"
            assert registry.status()["update_in_progress"] is True
            still_active = service.repository.active_metadata()
            assert still_active["sha256"] == previous_active["sha256"]
            with pytest.raises(OneCHistoryActivityConflict) as competing:
                asyncio.run(service.import_confirmed(second_request, owner_key="user:second"))
            assert competing.value.code == "ONE_C_HISTORY_UPDATE_IN_PROGRESS"
            assert second_preview["preview_id"] in service._pending
            second_pending = service._pending[second_preview["preview_id"]]
            assert second_pending.path.is_file()
            assert second_pending.analysis_key == service._analysis_key(second_pending.detected)
        finally:
            allow_build.set()
        first_result = first_future.result(timeout=20)

    assert first_result["status"] == "succeeded"
    assert registry.status()["replacement_allowed"] is True
    assert service.repository.active_metadata()["sha256"] != previous_active["sha256"]
    active_version = service.repository.catalog_version()
    retry_result = asyncio.run(service.import_confirmed(second_request, owner_key="user:second"))
    assert retry_result["status"] == "already_active"
    assert retry_result["idempotent"] is True
    assert second_preview["preview_id"] not in service._pending
    assert service.repository.catalog_version() == active_version
    assert first_preview["preview_id"] not in service._pending
    with sqlite3.connect(service.repository.database_path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT COUNT(*) FROM purchase_events").fetchone()[0] == 1


def test_preview_bounds_are_per_owner_and_global_without_cross_user_eviction(tmp_path):
    service = _make_service(tmp_path)
    payload = _xlsx_bytes(tmp_path / "bounded.xlsx", rows=_hierarchical_rows())

    async def exercise():
        first_user = [await service.create_preview(_upload(payload), owner_key="user:a") for _ in range(3)]
        other_user = await service.create_preview(_upload(payload), owner_key="user:b")
        await service.create_preview(_upload(payload), owner_key="user:a")
        assert other_user["preview_id"] in service._pending
        assert first_user[0]["preview_id"] not in service._pending
        assert sum(item.owner_key == "user:a" for item in service._pending.values()) == 3

        for index in range(2, 18):
            await service.create_preview(_upload(payload), owner_key=f"user:{index}")
        assert len(service._pending) == 20
        with pytest.raises(OneCImportError, match="Слишком много подготовленных отчётов"):
            await service.create_preview(_upload(payload), owner_key="user:20")
        assert len(service._pending) == 20
        assert other_user["preview_id"] in service._pending

    asyncio.run(exercise())


def test_expired_preview_is_removed_on_next_capacity_check(tmp_path):
    service = _make_service(tmp_path)
    payload = _xlsx_bytes(tmp_path / "expiry.xlsx", rows=_hierarchical_rows())

    async def exercise():
        expired = await service.create_preview(_upload(payload), owner_key="user:a")
        record = service._pending[expired["preview_id"]]
        path = record.path
        record.expires_at = 0
        await service.create_preview(_upload(payload), owner_key="user:b")
        assert expired["preview_id"] not in service._pending
        assert not path.exists()

    asyncio.run(exercise())


def test_p43_legacy_fingerprint_remains_idempotent_after_p44_reimport(tmp_path):
    service = _make_service(tmp_path / "legacy-fingerprint")
    payload = _flat_xlsx_bytes(tmp_path / "legacy.xlsx")

    async def exercise():
        preview = await service.create_preview(_upload(payload))
        pending = service._pending[preview["preview_id"]]
        detected = pending.detected
        parsed = parse_workbook(
            pending.path,
            filename=pending.filename,
            file_sha256=pending.file_sha256,
            sheet_name=detected["sheet_name"],
            header_row=detected["header_row"],
            headers=detected["headers"],
            layout_type=detected["layout_type"],
            field_mapping=detected["field_mapping"],
            item_name_parse_strategy=detected["item_name_parse_strategy"],
            group_header_row=detected.get("group_header_row"),
            event_header_row=detected.get("event_header_row"),
            group_headers=detected.get("group_headers"),
            group_field_mapping=detected.get("group_field_mapping"),
            event_field_mapping=detected.get("event_field_mapping"),
            group_header_signature=detected.get("group_header_signature"),
            event_header_signature=detected.get("event_header_signature"),
        )
        p43_fingerprint = _p43_semantic_import_fingerprint(detected, parsed.events)
        request = ImportMappingRequest(
            preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
            header_row=preview["header_row"], layout_type=preview["layout_type"],
            field_mapping=preview["field_mapping"],
            item_name_parse_strategy=preview["item_name_parse_strategy"],
        )
        first = await service.import_confirmed(request)
        assert first["status"] == "succeeded"
        assert first["active_import"]["semantic_import_fingerprint"] == p43_fingerprint

        # Seed the exact metadata representation written by the accepted P4.3 importer.
        with sqlite3.connect(service.repository.database_path) as connection:
            connection.execute(
                "UPDATE import_metadata SET value=? WHERE key='semantic_import_fingerprint'",
                (json.dumps(p43_fingerprint),),
            )
        legacy_version = service.repository.catalog_version()
        legacy_imported_at = service.repository.active_metadata()["imported_at"]

        repeated_preview = await service.create_preview(_upload(payload))
        repeated_request = request.model_copy(update={"preview_id": repeated_preview["preview_id"]})
        repeated = await service.import_confirmed(repeated_request)
        return first, repeated, legacy_version, legacy_imported_at

    first, repeated, legacy_version, legacy_imported_at = asyncio.run(exercise())
    assert repeated["status"] == "already_active"
    assert repeated["idempotent"] is True
    assert service.repository.catalog_version() == legacy_version
    assert service.repository.active_metadata()["imported_at"] == legacy_imported_at


def test_same_sha_is_idempotent_and_profiles_survive_snapshot_replacement(tmp_path):
    service = _make_service(tmp_path)
    payload = _xlsx_bytes(tmp_path / "source.xlsx", rows=_hierarchical_rows())
    first_preview, first = asyncio.run(_import_preview(service, payload, save_profile=True, profile_name="Основной отчёт"))
    profile_id = first["profile_id"]
    assert profile_id and len(service.repository.profiles()) == 1
    first_ledger_rows = _read_row_ledger(service.repository)
    first_ledger_sha256 = first["active_import"]["row_ledger"]["row_ledger_sha256"]
    second_preview = asyncio.run(service.create_preview(_upload(payload)))
    assert second_preview["mapping_profile_id"] == profile_id
    assert second_preview["mapping_required"] is False
    second_request = ImportMappingRequest(
        preview_id=second_preview["preview_id"], sheet_name=second_preview["sheet_name"],
        header_row=second_preview["header_row"], layout_type=second_preview["layout_type"],
        field_mapping=second_preview["field_mapping"], item_name_parse_strategy=second_preview["item_name_parse_strategy"],
    )
    second = asyncio.run(service.import_confirmed(second_request))
    assert second["idempotent"] is True
    assert first["active_import"]["semantic_import_fingerprint"] == second["active_import"]["semantic_import_fingerprint"]
    source_sha = first["active_import"]["original_source"]["sha256"]
    assert second["active_import"]["original_source"]["sha256"] == source_sha
    assert service.repository.read_original_source(source_sha) == payload
    assert second["active_import"]["row_ledger"]["row_ledger_sha256"] == first_ledger_sha256
    assert _read_row_ledger(service.repository) == first_ledger_rows
    assert service.repository.has_valid_row_ledger(second["active_import"])
    service.repository.database_path.unlink()
    assert service.repository.profile(profile_id).name == "Основной отчёт"
    assert first_preview["sha256"] == second_preview["sha256"]


def test_reimport_rebuilds_legacy_snapshot_without_row_ledger(tmp_path):
    service = _make_service(tmp_path)
    payload = _xlsx_bytes(tmp_path / "source.xlsx", rows=_hierarchical_rows())
    _preview, first = asyncio.run(_import_preview(service, payload))
    old_sha = first["active_import"]["sha256"]
    connection = service.repository._connect()
    try:
        connection.execute("DROP TABLE source_row_ledger")
        connection.execute("DROP TABLE source_groups")
        connection.execute("DELETE FROM import_metadata WHERE key='row_ledger'")
        connection.commit()
    finally:
        connection.close()

    _preview, rebuilt = asyncio.run(_import_preview(service, payload))

    assert rebuilt["status"] == "succeeded"
    assert rebuilt["idempotent"] is False
    assert rebuilt["active_import"]["sha256"] == old_sha
    assert rebuilt["active_import"]["row_ledger"]["row_count"] > 0
    assert service.repository.has_valid_row_ledger(rebuilt["active_import"])


def test_same_sha_with_changed_event_mapping_rebuilds_snapshot(tmp_path):
    service = _make_service(tmp_path)
    payload = _flat_xlsx_bytes(tmp_path / "flat.xlsx")
    _first_preview, first = asyncio.run(_import_preview(service, payload))
    first_fingerprint = first["active_import"]["semantic_import_fingerprint"]
    first_ledger_interpretation = first["active_import"]["row_ledger"]["interpretation_sha256"]

    preview = asyncio.run(service.create_preview(_upload(payload)))
    changed_mapping = dict(preview["event_field_mapping"])
    changed_mapping["counterparty"] = None
    analyzed = asyncio.run(service.analyze_preview(preview["preview_id"], PreviewMappingRequest(
        sheet_name=preview["sheet_name"], header_row=preview["header_row"],
        layout_type="flat", field_mapping=changed_mapping,
        item_name_parse_strategy=preview["item_name_parse_strategy"],
    )))
    second = asyncio.run(service.import_confirmed(ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=analyzed["sheet_name"],
        header_row=analyzed["header_row"], layout_type=analyzed["layout_type"],
        field_mapping=analyzed["field_mapping"],
        item_name_parse_strategy=analyzed["item_name_parse_strategy"],
    )))

    assert second["status"] == "succeeded" and second["idempotent"] is False
    assert second["active_import"]["sha256"] == first["active_import"]["sha256"]
    assert second["active_import"]["semantic_import_fingerprint"] != first_fingerprint
    assert second["active_import"]["row_ledger"]["interpretation_sha256"] != first_ledger_interpretation
    assert second["active_import"]["mapping_provenance"]["event_field_mapping"]["counterparty"] is None


def test_same_sha_with_changed_group_mapping_rebuilds_snapshot(tmp_path):
    service = _make_service(tmp_path)
    payload = _two_level_xlsx_bytes(tmp_path / "grouped.xlsx")
    _first_preview, first = asyncio.run(_import_preview(service, payload))
    first_fingerprint = first["active_import"]["semantic_import_fingerprint"]
    first_ledger_interpretation = first["active_import"]["row_ledger"]["interpretation_sha256"]

    preview = asyncio.run(service.create_preview(_upload(payload)))
    changed_group_mapping = dict(preview["group_field_mapping"])
    changed_group_mapping["characteristic"] = 0
    analyzed = asyncio.run(service.analyze_preview(preview["preview_id"], PreviewMappingRequest(
        sheet_name=preview["sheet_name"], header_row=preview["header_row"],
        group_header_row=preview["group_header_row"], event_header_row=preview["event_header_row"],
        layout_type="hierarchical_grouped", field_mapping=preview["event_field_mapping"],
        group_field_mapping=changed_group_mapping, event_field_mapping=preview["event_field_mapping"],
        item_name_parse_strategy=preview["item_name_parse_strategy"],
    )))
    second = asyncio.run(service.import_confirmed(ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=analyzed["sheet_name"],
        header_row=analyzed["header_row"], group_header_row=analyzed["group_header_row"],
        event_header_row=analyzed["event_header_row"], layout_type=analyzed["layout_type"],
        field_mapping=analyzed["field_mapping"], group_field_mapping=analyzed["group_field_mapping"],
        event_field_mapping=analyzed["event_field_mapping"],
        item_name_parse_strategy=analyzed["item_name_parse_strategy"],
    )))

    assert second["status"] == "succeeded" and second["idempotent"] is False
    assert second["active_import"]["sha256"] == first["active_import"]["sha256"]
    assert second["active_import"]["semantic_import_fingerprint"] != first_fingerprint
    assert second["active_import"]["row_ledger"]["interpretation_sha256"] != first_ledger_interpretation
    assert second["active_import"]["mapping_provenance"]["group_field_mapping"]["characteristic"] == 0


def test_same_sha_with_another_selected_sheet_rebuilds_snapshot(tmp_path):
    path = tmp_path / "two-flat-sheets.xlsx"
    workbook = Workbook()
    first_sheet = workbook.active
    first_sheet.title = "TDSheet"
    headers = ["Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС", "Сумма с НДС", "Контрагент"]
    first_sheet.append(headers)
    first_sheet.append(["001", "Шайба", "шт", 2, 3, 6, "Поставщик"])
    second_sheet = workbook.create_sheet("Другой лист")
    second_sheet.append(headers)
    second_sheet.append(["002", "Гайка", "шт", 4, 5, 20, "Поставщик 2"])
    workbook.save(path)
    payload = path.read_bytes()
    service = _make_service(tmp_path / "store")
    _first_preview, first = asyncio.run(_import_preview(service, payload))
    first_fingerprint = first["active_import"]["semantic_import_fingerprint"]

    preview = asyncio.run(service.create_preview(_upload(payload)))
    inspected = asyncio.run(service.inspect_preview_sheet(preview["preview_id"], "Другой лист"))
    analyzed = asyncio.run(service.analyze_preview(preview["preview_id"], PreviewMappingRequest(
        sheet_name=inspected["sheet_name"], header_row=inspected["header_row"],
        layout_type="flat", field_mapping=inspected["field_mapping"],
        item_name_parse_strategy=inspected["item_name_parse_strategy"],
    )))
    second = asyncio.run(service.import_confirmed(ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=analyzed["sheet_name"],
        header_row=analyzed["header_row"], layout_type=analyzed["layout_type"],
        field_mapping=analyzed["field_mapping"],
        item_name_parse_strategy=analyzed["item_name_parse_strategy"],
    )))

    assert second["status"] == "succeeded" and second["idempotent"] is False
    assert second["active_import"]["sha256"] == first["active_import"]["sha256"]
    assert second["active_import"]["sheet_name"] == "Другой лист"
    assert second["active_import"]["semantic_import_fingerprint"] != first_fingerprint


def test_profile_rename_does_not_change_semantic_idempotency(tmp_path):
    service = _make_service(tmp_path)
    payload = _flat_xlsx_bytes(tmp_path / "profiled.xlsx")
    _preview, first = asyncio.run(_import_preview(service, payload, save_profile=True, profile_name="Профиль"))
    profile = service.repository.profile(first["profile_id"])
    renamed = service.repository.save_profile(profile.model_copy(update={"name": "Новое имя"}))
    assert renamed.revision == profile.revision + 1

    preview = asyncio.run(service.create_preview(_upload(payload)))
    second = asyncio.run(service.import_confirmed(ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
        header_row=preview["header_row"], layout_type=preview["layout_type"],
        field_mapping=preview["field_mapping"], item_name_parse_strategy=preview["item_name_parse_strategy"],
    )))

    assert preview["mapping_profile_id"] == profile.profile_id
    assert second["idempotent"] is True
    assert second["active_import"]["semantic_import_fingerprint"] == first["active_import"]["semantic_import_fingerprint"]


def test_saved_two_level_profile_uses_shifted_current_header_rows(tmp_path):
    service = _make_service(tmp_path)
    original = _two_level_xlsx_bytes(tmp_path / "original.xlsx")
    original_preview, first = asyncio.run(_import_preview(service, original, save_profile=True, profile_name="Двухуровневый"))
    assert original_preview["group_header_row"] == 9
    assert original_preview["event_header_row"] == 10

    shifted = _two_level_xlsx_bytes(tmp_path / "shifted.xlsx", shift=1)
    preview = asyncio.run(service.create_preview(_upload(shifted)))

    assert preview["mapping_profile_id"] == first["profile_id"]
    assert preview["mapping_required"] is False
    assert preview["group_header_row"] == 10
    assert preview["event_header_row"] == 11
    assert preview["summary"]["group_count"] == 1
    assert preview["summary"]["event_count"] == 2
    assert preview["sample"][0]["source_row"] == 13
    assert preview["sample"][0]["item_name"] == "Шайба"
    assert preview["sample"][0]["item_code_present"] is True


def test_saved_flat_profile_uses_shifted_current_header_row(tmp_path):
    service = _make_service(tmp_path)
    original = _flat_xlsx_bytes(tmp_path / "flat-original.xlsx")
    _preview, first = asyncio.run(_import_preview(service, original, save_profile=True, profile_name="Плоский"))
    shifted = _flat_xlsx_bytes(tmp_path / "flat-shifted.xlsx", shift=1)

    preview = asyncio.run(service.create_preview(_upload(shifted)))

    assert preview["mapping_profile_id"] == first["profile_id"]
    assert preview["mapping_required"] is False
    assert preview["header_row"] == 2
    assert preview["summary"]["event_count"] == 1
    assert preview["sample"][0]["source_row"] == 3


def test_conflicting_compatible_profiles_require_explicit_selection(tmp_path):
    service = _make_service(tmp_path)
    payload = _flat_xlsx_bytes(tmp_path / "flat.xlsx")
    _preview, imported = asyncio.run(_import_preview(service, payload, save_profile=True, profile_name="Первый"))
    original_profile = service.repository.profile(imported["profile_id"])
    changed_mapping = {key: value for key, value in original_profile.field_mapping.items() if key != "counterparty"}
    conflicting_profile = original_profile.model_copy(update={
        "profile_id": "a" * 32,
        "name": "Другой вариант",
        "field_mapping": changed_mapping,
        "event_field_mapping": changed_mapping,
        "revision": 1,
    })
    service.repository.save_profile(conflicting_profile)

    preview = asyncio.run(service.create_preview(_upload(payload)))

    assert preview["mapping_required"] is True
    assert preview["mapping_profile_id"] is None
    assert preview["summary"]["warnings"][0]["code"] == "multiple_compatible_profiles"
    assert preview["summary"]["warnings"][0]["message"] == "Найдено несколько совместимых профилей. Выберите профиль импорта."

    explicitly_selected = asyncio.run(service.create_preview(_upload(payload), profile_id=conflicting_profile.profile_id))
    assert explicitly_selected["mapping_required"] is False
    assert explicitly_selected["mapping_profile_id"] == conflicting_profile.profile_id


def test_identical_compatible_profiles_do_not_invent_profile_provenance(tmp_path):
    service = _make_service(tmp_path)
    payload = _flat_xlsx_bytes(tmp_path / "flat.xlsx")
    _preview, imported = asyncio.run(_import_preview(service, payload, save_profile=True, profile_name="Первый"))
    original_profile = service.repository.profile(imported["profile_id"])
    duplicate = original_profile.model_copy(update={
        "profile_id": "b" * 32,
        "name": "Дубликат",
        "revision": 1,
    })
    service.repository.save_profile(duplicate)

    changed_payload = _flat_xlsx_bytes(tmp_path / "flat-updated.xlsx", name="Гайка")
    preview = asyncio.run(service.create_preview(_upload(changed_payload)))
    result = asyncio.run(service.import_confirmed(ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=preview["sheet_name"],
        header_row=preview["header_row"], layout_type=preview["layout_type"],
        field_mapping=preview["field_mapping"], item_name_parse_strategy=preview["item_name_parse_strategy"],
    )))

    assert preview["mapping_required"] is False
    assert preview["mapping_profile_id"] is None
    assert result["profile_id"] is None
    assert result["active_import"]["mapping_provenance"]["profile_id"] is None


def test_changed_headers_require_remapping_and_preview_can_analyze_new_mapping(tmp_path):
    service = _make_service(tmp_path)
    first = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    asyncio.run(_import_preview(service, first, save_profile=True, profile_name="Профиль"))
    changed_headers = ["Номенклатура / единица", "Цена брутто операции", "Объём поставки", "К оплате", "Момент операции", "Основание документа", "Организация-контрагент", "Условия договора", "Идентификатор позиции"]
    changed = _xlsx_bytes(tmp_path / "changed.xlsx", headers=changed_headers, rows=_hierarchical_rows())
    preview = asyncio.run(service.create_preview(_upload(changed)))
    assert preview["mapping_required"] is True
    analysis = PreviewMappingRequest(
        sheet_name=preview["sheet_name"], header_row=preview["header_row"], layout_type="hierarchical_grouped",
        field_mapping={
            "item_name": 0, "reported_unit_price_gross": 1, "quantity": 2, "amount_gross": 3,
            "document_date": 4, "document_reference": 5, "counterparty": 6, "contract": 7,
            "item_code": 8,
        }, item_name_parse_strategy="comma_suffix_unit",
    )
    analyzed = asyncio.run(service.analyze_preview(preview["preview_id"], analysis))
    assert analyzed["mapping_required"] is False
    assert analyzed["summary"]["event_count"] == 3
    request = ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=analyzed["sheet_name"], header_row=analyzed["header_row"],
        layout_type=analyzed["layout_type"], field_mapping=analyzed["field_mapping"],
        item_name_parse_strategy=analyzed["item_name_parse_strategy"],
    )
    assert asyncio.run(service.import_confirmed(request))["status"] == "succeeded"


def test_preview_can_select_another_sheet_and_rebuild_its_mapping(tmp_path):
    path = tmp_path / "two-sheets.xlsx"
    workbook = Workbook()
    first = workbook.active
    first.title = "TDSheet"
    first.append(HIERARCHICAL_HEADERS)
    for row in _hierarchical_rows():
        first.append(row)
    second = workbook.create_sheet("Purchase rows")
    headers = ["Код номенклатуры", "Наименование", "Ед. изм.", "Кол-во", "Цена с НДС", "Сумма с НДС", "Дата документа"]
    second.append(headers)
    second.append(["C-9", "Шайба", "шт", 2, 3, 6, datetime(2026, 9, 1)])
    workbook.save(path)
    service = _make_service(tmp_path / "store")
    preview = asyncio.run(service.create_preview(_upload(path.read_bytes())))
    assert preview["sheet_names"] == ["TDSheet", "Purchase rows"]
    inspected = asyncio.run(service.inspect_preview_sheet(preview["preview_id"], "Purchase rows"))
    assert inspected["header_row"] == 1
    assert inspected["field_mapping"]["item_code"] == 0
    analyzed = asyncio.run(service.analyze_preview(preview["preview_id"], PreviewMappingRequest(
        sheet_name="Purchase rows", header_row=inspected["header_row"], layout_type="flat",
        field_mapping=inspected["field_mapping"], item_name_parse_strategy="none",
    )))
    assert analyzed["summary"]["event_count"] == 1


def test_failed_staging_keeps_previous_active_snapshot_and_deletes_raw_file(tmp_path, monkeypatch):
    service = _make_service(tmp_path)
    first = _xlsx_bytes(tmp_path / "first.xlsx", rows=_hierarchical_rows())
    asyncio.run(_import_preview(service, first))
    old_sha = service.repository.active_metadata()["sha256"]
    second = _xlsx_bytes(tmp_path / "second.xlsx", rows=_hierarchical_rows(second_quantity=3))
    preview = asyncio.run(service.create_preview(_upload(second)))
    pending_path = service._pending[preview["preview_id"]].path
    monkeypatch.setattr(service.repository, "build_staging_snapshot", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("synthetic staging failure")))
    request = ImportMappingRequest(
        preview_id=preview["preview_id"], sheet_name=preview["sheet_name"], header_row=preview["header_row"],
        layout_type=preview["layout_type"], field_mapping=preview["field_mapping"],
        item_name_parse_strategy=preview["item_name_parse_strategy"],
    )
    with pytest.raises(OneCImportError):
        asyncio.run(service.import_confirmed(request))
    assert service.repository.active_metadata()["sha256"] == old_sha
    assert not pending_path.exists()


def test_preview_failure_deletes_raw_upload_and_unsafe_archive_is_rejected(tmp_path):
    service = _make_service(tmp_path)
    with pytest.raises(OneCImportError):
        asyncio.run(service.create_preview(_upload(b"not an xlsx")))
    assert not list(service.temp_root.glob("pending-*.xlsx"))
    archive_path = tmp_path / "zipbomb.xlsx"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/large.xml", b"0" * 300_000)
    with pytest.raises(OneCImportError, match="Коэффициент сжатия"):
        preflight_xlsx(archive_path)
    traversal_path = tmp_path / "traversal.xlsx"
    with zipfile.ZipFile(traversal_path, "w") as archive:
        archive.writestr("../outside.xml", b"not extracted")
    with pytest.raises(OneCImportError, match="небезопасные"):
        preflight_xlsx(traversal_path)


def test_shared_strings_case_fallback_is_narrow_and_does_not_mutate_source(tmp_path):
    source = tmp_path / "casing.xlsx"
    _xlsx_bytes(source, rows=_hierarchical_rows())
    original_detection = detect_workbook(source)
    original_parsed = parse_workbook(
        source, filename="original.xlsx", file_sha256="f" * 64,
        sheet_name=original_detection["sheet_name"], header_row=original_detection["header_row"],
        headers=original_detection["headers"], layout_type=original_detection["layout_type"],
        field_mapping=original_detection["field_mapping"],
        item_name_parse_strategy=original_detection["item_name_parse_strategy"],
    )
    original_logical_values = [
        (event.item_name, event.raw_unit, event.document_date, event.document_type, event.document_reference,
         event.quantity, event.reported_unit_price_gross, event.effective_unit_price_gross, event.amount_gross)
        for event in original_parsed.events
    ]
    replacements = {}
    main_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    office_rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    content_ns = "http://schemas.openxmlformats.org/package/2006/content-types"
    ET.register_namespace("", main_ns)
    ET.register_namespace("r", office_rel_ns)
    with zipfile.ZipFile(source) as original:
        members = {name: original.read(name) for name in original.namelist()}
    strings = []
    string_ids = {}
    sheet_root = ET.fromstring(members["xl/worksheets/sheet1.xml"])
    for cell in sheet_root.findall(f".//{{{main_ns}}}c"):
        inline = cell.find(f"{{{main_ns}}}is/{{{main_ns}}}t")
        if inline is None:
            continue
        value = inline.text or ""
        index = string_ids.setdefault(value, len(strings))
        if index == len(strings):
            strings.append(value)
        cell.attrib["t"] = "s"
        for child in list(cell):
            cell.remove(child)
        ET.SubElement(cell, f"{{{main_ns}}}v").text = str(index)
    members["xl/worksheets/sheet1.xml"] = ET.tostring(sheet_root, encoding="utf-8", xml_declaration=True)
    rel_root = ET.fromstring(members["xl/_rels/workbook.xml.rels"])
    ET.SubElement(rel_root, f"{{{rel_ns}}}Relationship", {
        "Id": "rIdSharedStrings", "Type": f"{office_rel_ns}/sharedStrings", "Target": "sharedStrings.xml",
    })
    members["xl/_rels/workbook.xml.rels"] = ET.tostring(rel_root, encoding="utf-8", xml_declaration=True)
    types_root = ET.fromstring(members["[Content_Types].xml"])
    ET.SubElement(types_root, f"{{{content_ns}}}Override", {
        "PartName": "/xl/sharedStrings.xml", "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml",
    })
    members["[Content_Types].xml"] = ET.tostring(types_root, encoding="utf-8", xml_declaration=True)
    shared_root = ET.Element(f"{{{main_ns}}}sst", {"count": str(len(strings)), "uniqueCount": str(len(strings))})
    for value in strings:
        item = ET.SubElement(shared_root, f"{{{main_ns}}}si")
        ET.SubElement(item, f"{{{main_ns}}}t").text = value
    members["xl/SharedStrings.xml"] = ET.tostring(shared_root, encoding="utf-8", xml_declaration=True)
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    source_before_preflight = source.read_bytes()
    normalized = preflight_xlsx(source)
    try:
        assert normalized is not None
        with zipfile.ZipFile(source) as original:
            assert "xl/SharedStrings.xml" in original.namelist()
            assert "xl/sharedStrings.xml" not in original.namelist()
            original_members = set(original.namelist())
            original_contents = {name: original.read(name) for name in original_members}
        with zipfile.ZipFile(normalized) as fixed:
            assert "xl/sharedStrings.xml" in fixed.namelist()
            assert "xl/SharedStrings.xml" not in fixed.namelist()
            assert set(fixed.namelist()) == (original_members - {"xl/SharedStrings.xml"}) | {"xl/sharedStrings.xml"}
            for name in original_members - {"xl/SharedStrings.xml"}:
                assert fixed.read(name) == original_contents[name]
            assert fixed.read("xl/sharedStrings.xml") == original_contents["xl/SharedStrings.xml"]
            assert fixed.read("[Content_Types].xml") == original_contents["[Content_Types].xml"]
        assert source.read_bytes() == source_before_preflight
        detected = detect_workbook(source)
        parsed = parse_workbook(
            source, filename="case.xlsx", file_sha256="d" * 64,
            sheet_name=detected["sheet_name"], header_row=detected["header_row"], headers=detected["headers"],
            layout_type=detected["layout_type"], field_mapping=detected["field_mapping"],
            item_name_parse_strategy=detected["item_name_parse_strategy"],
        )
        assert parsed.events[0].item_name == "Прокладка"
        assert parsed.events[0].document_reference == "Поступление товаров и услуг №1"
        fixed_logical_values = [
            (event.item_name, event.raw_unit, event.document_date, event.document_type, event.document_reference,
             event.quantity, event.reported_unit_price_gross, event.effective_unit_price_gross, event.amount_gross)
            for event in parsed.events
        ]
        assert fixed_logical_values == original_logical_values

        alternate = tmp_path / "alternate-case.xlsx"
        alternate_members = dict(members)
        alternate_members["xl/sharedstrings.xml"] = alternate_members.pop("xl/SharedStrings.xml")
        with zipfile.ZipFile(alternate, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, content in alternate_members.items():
                archive.writestr(name, content)
        with pytest.raises(OneCImportError, match="Несовпадение регистра"):
            preflight_xlsx(alternate)

        with zipfile.ZipFile(source, "a", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("xl/sharedStrings.xml", original_contents["xl/SharedStrings.xml"])
        with pytest.raises(OneCImportError, match="повторные компоненты без учёта регистра"):
            preflight_xlsx(source)
    finally:
        if normalized:
            normalized.unlink(missing_ok=True)
    assert not normalized.exists()


def test_formula_cells_are_rejected_without_execution(tmp_path):
    path = tmp_path / "formula.xlsx"
    _xlsx_bytes(path, rows=[["Заглушка, шт", None, None, None, None, None, None, None, None], [None, "=1+1", 1, 1, datetime(2026, 1, 1), "Документ", None, None, None]])
    detected = detect_workbook(path)
    with pytest.raises(OneCImportError, match="Формулы"):
        parse_workbook(
            path, filename="formula.xlsx", file_sha256="c" * 64, sheet_name=detected["sheet_name"],
            header_row=detected["header_row"], headers=detected["headers"], layout_type=detected["layout_type"],
            field_mapping=detected["field_mapping"], item_name_parse_strategy=detected["item_name_parse_strategy"],
        )


def test_unreadable_staging_snapshot_does_not_replace_active_history(tmp_path):
    service = _make_service(tmp_path)
    valid_payload = _flat_xlsx_bytes(tmp_path / "valid.xlsx")
    _preview, first = asyncio.run(_import_preview(service, valid_payload))
    original_bytes = service.repository.database_path.read_bytes()
    original_snapshot = service.repository.read_catalog_snapshot()
    assert original_snapshot is not None

    headers = [
        "Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС",
        "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент",
    ]
    invalid_payload = _xlsx_bytes(tmp_path / "missing-name.xlsx", headers=headers, rows=[
        ["001", "Шайба A", "шт", 2, 10, 20, datetime(2026, 6, 1), "Поступление A", "Поставщик"],
        ["002", "Шайба B", "шт", 1, 7, 7, datetime(2026, 6, 2), "Поступление B", "Поставщик"],
        ["003", None, "шт", 1, 5, 5, datetime(2026, 6, 3), "Поступление без имени", "Поставщик"],
    ])

    with pytest.raises(OneCImportError, match=r"(?i)строка 4") as error:
        asyncio.run(_import_preview(service, invalid_payload))

    assert "наименован" in str(error.value).casefold()
    assert service.repository.database_path.read_bytes() == original_bytes
    assert service.repository.active_metadata()["sha256"] == first["active_import"]["sha256"]
    assert service.repository.read_catalog_snapshot() == original_snapshot


def test_sourcing_projection_failure_does_not_replace_active_history(tmp_path, monkeypatch):
    service = _make_service(tmp_path)
    valid_payload = _flat_xlsx_bytes(tmp_path / "valid.xlsx")
    _preview, first = asyncio.run(_import_preview(service, valid_payload))
    original_bytes = service.repository.database_path.read_bytes()
    rows = [
        ["001", "Шайба", "шт", 2, 8, 16, "Поставщик"],
    ]
    payload = _xlsx_bytes(
        tmp_path / "projection-failure.xlsx",
        headers=["Код номенклатуры", "Наименование", "Ед. изм.", "Количество", "Цена с НДС", "Сумма с НДС", "Контрагент"],
        rows=rows,
    )

    def reject_projection(_snapshot):
        raise ValueError("injected projection failure")

    monkeypatch.setattr(OneCHistoryProvider, "_build_projection", staticmethod(reject_projection))
    with pytest.raises(OneCImportError, match="Текущий снимок не изменён"):
        asyncio.run(_import_preview(service, payload))

    assert service.repository.database_path.read_bytes() == original_bytes
    assert service.repository.active_metadata()["sha256"] == first["active_import"]["sha256"]


def test_text_group_with_numeric_event_fields_without_context_is_rejected(tmp_path):
    path = tmp_path / "ambiguous-hierarchy.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Номенклатура", None, None, None, None, None]),
        (10, ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент"]),
        (11, ["Группа A", None, None, None, None, None]),
        (12, [10, 1, 10, datetime(2026, 6, 1), "Поступление A", "Поставщик"]),
        (13, ["Группа B", 2, 40, None, None, None]),
        (14, [20, 1, 20, datetime(2026, 6, 2), "Поступление B", "Поставщик"]),
        (15, [30, 3, 90, None, None, None]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)

    with pytest.raises(OneCImportError, match=r"(?i)строка 13"):
        _parse_detected_workbook(path)


def test_ordinary_two_level_text_group_name_remains_supported(tmp_path):
    path = tmp_path / "ordinary-group-name.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Номенклатура, ед. изм.", None, None, None, None, None]),
        (10, ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент"]),
        (11, ["Группа обычная", None, None, None, None, None]),
        (12, [10, 1, 10, datetime(2026, 6, 1), "Поступление №1", "Поставщик"]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)

    _detected, parsed = _parse_detected_workbook(path)

    assert parsed.group_count == 1
    assert [(event.item_name, event.effective_unit_price_gross) for event in parsed.events] == [
        ("Группа обычная", "10"),
    ]
    assert not any(warning["code"] == "group_rows_with_event_values" for warning in parsed.warnings)


@pytest.mark.parametrize("raw_price", ["1.234,56", "1 234,56 ₽"])
def test_two_level_text_price_is_parsed_as_price_not_fake_group(tmp_path, raw_price):
    path = tmp_path / "localized-text-price.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Номенклатура, ед. изм.", None, None, None, None, None]),
        (10, ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент"]),
        (11, ["Шайба", None, None, None, None, None]),
        (12, [raw_price, 2, 2469.12, datetime(2026, 6, 1), "Поступление №1", "Поставщик"]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)

    _detected, parsed = _parse_detected_workbook(path)

    assert parsed.group_count == 1
    assert [(event.item_name, event.effective_unit_price_gross) for event in parsed.events] == [
        ("Шайба", "1234.56"),
    ]


def test_two_level_textual_group_with_numeric_event_fields_and_context_is_rejected(tmp_path):
    path = tmp_path / "conflicting-group-event-row.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Номенклатура, ед. изм.", None, None, None, None, None]),
        (10, ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент"]),
        (11, ["Группа A", None, None, None, None, None]),
        (12, [10, 1, 10, datetime(2026, 6, 1), "Поступление №1", "Поставщик"]),
        (13, ["Группа B", 2, 40, datetime(2026, 6, 2), "Поступление №2", "Поставщик"]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)

    with pytest.raises(OneCImportError, match=r"(?i)строка 13"):
        _parse_detected_workbook(path)


@pytest.mark.parametrize("group_name", ["Клапан М-500", "Шайба М8", "Штуцер 1/2"])
def test_product_name_digits_are_not_numeric_purchase_evidence(tmp_path, group_name):
    path = tmp_path / "numeric-product-name.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Номенклатура, ед. изм.", None, None, None, None, None]),
        (10, ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода", "Контрагент"]),
        (11, [group_name, None, None, None, None, None]),
        (12, [10, 1, 10, datetime(2026, 6, 1), "Поступление №1", "Поставщик"]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)

    _detected, parsed = _parse_detected_workbook(path)

    assert parsed.group_count == 1
    assert [(event.item_name, event.effective_unit_price_gross) for event in parsed.events] == [
        (group_name, "10"),
    ]
    assert not any(warning["code"] == "group_rows_with_event_values" for warning in parsed.warnings)


@pytest.mark.parametrize(
    "ambiguous_label",
    ["12abc34", "не более 100", "цена 100", "руб. 100", "up to 100", "1e3 руб.xx"],
)
def test_ambiguous_shared_price_text_is_not_silently_accepted_as_group(tmp_path, ambiguous_label):
    path = tmp_path / "ambiguous-shared-price.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Номенклатура, ед. изм.", None, None, None]),
        (10, ["Цена с НДС", "Количество", "Сумма с НДС", "Документ прихода"]),
        (11, [ambiguous_label, None, None, None]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)

    with pytest.raises(OneCImportError, match=r"(?i)строка 11"):
        _parse_detected_workbook(path)


def test_sparse_numeric_purchase_row_refuses_import_without_warning_preview_and_keeps_snapshot(tmp_path, monkeypatch):
    service = _make_service(tmp_path)
    _preview, first = asyncio.run(_import_preview(service, _flat_xlsx_bytes(tmp_path / "valid.xlsx")))
    original_bytes = service.repository.database_path.read_bytes()
    original_snapshot = service.repository.read_catalog_snapshot()
    monkeypatch.setattr(xlsx_import, "MAX_WARNING_EXAMPLES", 0)

    path = tmp_path / "sparse-purchase-event.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "TDSheet"
    for row_number, values in (
        (9, ["Номенклатура, ед. изм.", None, None, None, None]),
        (10, ["Цена с НДС", "Количество", "Сумма с НДС", "Дата документа", "Документ прихода"]),
        (11, ["Шайба", None, None, None, None]),
        (12, [10, 1, 10, datetime(2026, 6, 1), "Поступление №1"]),
        (13, [20, 2, 40, None, None]),
    ):
        for column, value in enumerate(values, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=value)
    workbook.save(path)

    with pytest.raises(OneCImportError, match=r"(?i)строка 13"):
        asyncio.run(_import_preview(service, path.read_bytes()))

    assert service.repository.database_path.read_bytes() == original_bytes
    assert service.repository.active_metadata()["sha256"] == first["active_import"]["sha256"]
    assert service.repository.read_catalog_snapshot() == original_snapshot


def test_saved_parser_v2_profile_remains_usable_after_parser_upgrade(tmp_path):
    service = _make_service(tmp_path / "service")
    path = tmp_path / "parser-v2-profile.xlsx"
    payload = _flat_xlsx_bytes(path)
    detected = detect_workbook(path)
    mapping = {key: index for key, index in detected["event_field_mapping"].items() if index is not None}
    profile = service.repository.save_profile(ImportProfile(
        name="Parser v2 mapping",
        layout_type=detected["layout_type"],
        sheet_name=detected["sheet_name"],
        header_row=detected["header_row"],
        field_mapping=mapping,
        event_field_mapping=mapping,
        header_signature=detected["header_signature"],
        parser_version=2,
    ))

    preview = asyncio.run(service.create_preview(_upload(payload), profile_id=profile.profile_id))
    assert preview["mapping_required"] is False
    request = ImportMappingRequest(
        preview_id=preview["preview_id"],
        sheet_name=preview["sheet_name"],
        header_row=preview["header_row"],
        layout_type=preview["layout_type"],
        field_mapping=preview["field_mapping"],
        event_field_mapping=preview["event_field_mapping"],
        item_name_parse_strategy=preview["item_name_parse_strategy"],
    )
    result = asyncio.run(service.import_confirmed(request))

    assert result["status"] == "succeeded"
    assert result["active_import"]["mapping_provenance"]["profile_id"] == profile.profile_id
    assert service.repository.profile(profile.profile_id).parser_version == 2
