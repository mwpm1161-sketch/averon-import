import asyncio, hashlib, io, json, sys
from collections import Counter
from pathlib import Path
from fastapi import UploadFile
from openpyxl import load_workbook
from averon_import.services.one_c_history.activity import OneCHistoryActivityRegistry
from averon_import.services.one_c_history.models import ImportMappingRequest
from averon_import.services.one_c_history.repository import OneCHistoryRepository
from averon_import.services.one_c_history.service import OneCHistoryImportService
from averon_import.services.one_c_history.xlsx_import import _open_workbook

source = Path(r'C:\Users\Andriianov\Downloads\Отчет из 1с.xlsx')
data = source.read_bytes()
before = hashlib.sha256(data).hexdigest()
root = Path(sys.argv[1])
root.mkdir(parents=True, exist_ok=True)
source_copy = root / 'inspection.xlsx'
source_copy.write_bytes(data)
repository = OneCHistoryRepository(root / 'data')
service = OneCHistoryImportService(repository, OneCHistoryActivityRegistry())
service.temp_root = root / 'pending'
service.temp_root.mkdir(parents=True, exist_ok=True)

async def import_actual():
    preview = await service.create_preview(UploadFile(filename=source.name, file=io.BytesIO(data)))
    if preview['mapping_required']:
        raise RuntimeError('REAL_REPORT_MAPPING_REQUIRED')
    request = ImportMappingRequest(
        preview_id=preview['preview_id'], sheet_name=preview['sheet_name'],
        header_row=preview['header_row'], group_header_row=preview.get('group_header_row'),
        event_header_row=preview.get('event_header_row'), layout_type=preview['layout_type'],
        field_mapping=preview['field_mapping'], group_field_mapping=preview.get('group_field_mapping', {}),
        event_field_mapping=preview.get('event_field_mapping', preview['field_mapping']),
        item_name_parse_strategy=preview['item_name_parse_strategy'],
    )
    result = await service.import_confirmed(request)
    return preview, result

preview, result = asyncio.run(import_actual())
active = repository.active_metadata() or {}
snapshot = repository.read_catalog_snapshot()
items = list(snapshot.items)
events = [(item, event) for item in items for event in item.events]
source_sha_after = hashlib.sha256(source.read_bytes()).hexdigest()
workbook, normalized = _open_workbook(source_copy)
try:
    sheet = workbook['TDSheet']
    c6 = str(sheet['C6'].value or '').strip()
    check_book = load_workbook(normalized or source_copy, read_only=False, data_only=True, keep_links=False)
    try:
        check_sheet = check_book['TDSheet']
        formal_range = check_sheet.calculate_dimension()
    finally:
        check_book.close()
    pair_specs = (
        ('Бетон БСТ В15 (М200)', '2026-09-23', 'БЕТОНАР ООО'),
        ('Бетон БСТ В15 П3', '2026-09-15', 'СМС ООО'),
        ('Бетон В-15', '2026-09-24', 'ПРОМБЕТОН ООО'),
    )
    pair_passes = []
    for item_name, day, counterparty in pair_specs:
        matched = [event for item, event in events if item.display_name == item_name and event.document_date == day and event.counterparty == counterparty]
        pair_passes.append(len(matched) == 1 and bool(matched[0].warehouse)
            and matched[0].warehouse == str(sheet.cell(matched[0].source_row, 10).value or '').strip()
            and matched[0].warehouse != c6)
    source_row_warehouse_pairs = all(
        event.warehouse == str(sheet.cell(event.source_row, 10).value or '').strip()
        for _item, event in events
    )
finally:
    workbook.close()
    if normalized is not None:
        normalized.unlink(missing_ok=True)

unit_quantity = Counter()
for _item, event in events:
    if event.quantity is not None and event.raw_unit:
        unit_quantity[event.raw_unit] += event.quantity
unit_quantity_int = {key: int(value) if value == value.to_integral_value() else str(value) for key, value in sorted(unit_quantity.items())}
all_events = [event for _item, event in events]
metadata_provenance = active.get('mapping_provenance', {})
metadata_ok = (
    active.get('sha256') == before and active.get('semantic_import_fingerprint')
    and metadata_provenance.get('fingerprint')
    and metadata_provenance.get('event_field_mapping', {}).get('warehouse') == 9
)
samples = preview.get('sample', [])
price_texts = {str(value) for _item, event in events for value in (event.reported_unit_price_gross, event.amount_gross) if value is not None}
sample_names_are_names = bool(samples) and all(
    isinstance(sample.get('item_name'), str) and sample['item_name'].strip()
    and sample['item_name'].strip() not in price_texts
    and not sample['item_name'].strip().replace('.', '', 1).replace(',', '', 1).isdigit()
    for sample in samples
)
actual = {
    'basename': source.name,
    'source_sha_before': before,
    'source_sha_after': source_sha_after,
    'status': result.get('status'),
    'sheet': preview['sheet_name'],
    'header_row': preview['header_row'],
    'warehouse_column_index': preview['event_field_mapping'].get('warehouse'),
    'formal_range': formal_range,
    'items': active.get('item_count'),
    'groups': active.get('group_count'),
    'events': active.get('event_count'),
    'usable_events': active.get('usable_price_event_count'),
    'counterparties': active.get('distinct_counterparty_count'),
    'period': [active.get('period_start'), active.get('period_end')],
    'warehouse_events': sum(bool(event.warehouse) for event in all_events),
    'unit_vocabulary_count': active.get('unit_vocabulary_count'),
    'unit_quantity_counts': unit_quantity_int,
    'pairing_passes': pair_passes,
    'all_event_warehouse_same_source_row': source_row_warehouse_pairs,
    'sample_names_are_names': sample_names_are_names,
    'metadata_provenance': bool(metadata_ok),
    'semantic_fingerprint': bool(active.get('semantic_import_fingerprint')),
    'ooxml_case_normalization_used': normalized is not None,
    'pending_files_after_import': [path.name for path in service.temp_root.iterdir()],
    'absolute_source_path_in_public_payload': str(source) in json.dumps({'preview':preview, 'result':result}, ensure_ascii=False),
}
print(json.dumps(actual, ensure_ascii=False, sort_keys=True))
if before != source_sha_after:
    raise SystemExit('SOURCE_CHANGED')
if result.get('status') not in {'succeeded', 'already_active'}:
    raise SystemExit('IMPORT_DID_NOT_SUCCEED')
if preview['sheet_name'] != 'TDSheet' or preview['header_row'] != 11 or preview['event_field_mapping'].get('warehouse') != 9:
    raise SystemExit('DETECTED_STRUCTURE_MISMATCH')
if not sample_names_are_names:
    raise SystemExit('SAMPLE_NAMES_NOT_NOMENCLATURE')
if (active.get('item_count'), active.get('group_count'), active.get('event_count'), active.get('usable_price_event_count'), active.get('distinct_counterparty_count'), active.get('period_start'), active.get('period_end')) != (80,80,107,107,13,'2026-09-02','2026-10-05'):
    raise SystemExit('REAL_REPORT_AGGREGATE_MISMATCH')
if sum(bool(event.warehouse) for event in all_events) != 107 or not source_row_warehouse_pairs or not all(pair_passes):
    raise SystemExit('WAREHOUSE_EVENT_PAIRING_MISMATCH')
if not metadata_ok or not active.get('semantic_import_fingerprint'):
    raise SystemExit('MISSING_DURABLE_IMPORT_PROVENANCE')
if any(service.temp_root.iterdir()):
    raise SystemExit('TEMP_IMPORT_ARTIFACT_RETAINED')
if actual['absolute_source_path_in_public_payload']:
    raise SystemExit('ABSOLUTE_PATH_LEAK')


