"""Horizontal alternatives for automatic history and human-selected web offers."""

from openpyxl.comments import Comment
from openpyxl.styles import PatternFill
from openpyxl.utils import get_column_letter

from .parser import parse_unit_basis
from .price_export import TenderXlsxPriceExporter, _copy_style, _excel_quantity_expression
from .repository import TenderWorkspaceError


class TenderOptionsExporter(TenderXlsxPriceExporter):
    def __init__(self, *, count: int, web: bool = False):
        self.web = web
        self.count = count
        self.width = 1 + 4 * count

    def _write_columns(self, sheet, workspace, decisions, first):
        header = int(workspace["header_row"])
        edge = int(workspace["logical_right_edge"])
        columns = [("Выбор в интернете" if self.web else "Подбор 1С", 36)]
        for rank in range(1, self.count + 1):
            columns.extend([
                (f"Вариант {rank}", 42),
                ("Источник" if self.web else f"Контрагент {rank}", 31),
                (f"Цена {rank}, ₽/ед.", 20), (f"Сумма {rank}, ₽", 19),
            ])
        allowed, comments = set(), set()

        def write(row, offset, value, *, number_format=None):
            cell = sheet.cell(row, first + offset)
            _copy_style(sheet.cell(row, edge), cell)
            cell.value = value
            if isinstance(value, str) and number_format is None:
                # Titles and supplier names are untrusted Excel text.
                cell.data_type = "s"
            cell.number_format = number_format or "General"
            if row == header:
                cell.fill = PatternFill(fill_type="solid", fgColor="CEE6FA" if self.web else "FFE29C")
            elif number_format:
                cell.fill = PatternFill(fill_type="solid", fgColor="E6F3FF" if self.web else "FFF2CC")
            allowed.add(cell.coordinate)
            return cell

        for offset, (label, width) in enumerate(columns):
            cell = write(header, offset, label)
            dimension = sheet.column_dimensions[cell.column_letter]
            dimension.hidden = False
            dimension.width = width
        sources = {row["source_row_id"]: row for row in workspace["rows"]}
        seen = set()
        for decision in decisions:
            source = sources.get(decision.source_row_id)
            row = decision.excel_row
            if (not source or source["row_type"] != "item" or source["excel_row"] != row
                    or row in seen or len(decision.options) > self.count):
                raise TenderWorkspaceError("Нарушена привязка варианта к строке.", 409, "TENDER_RESULT_CORRELATION_FAILED")
            seen.add(row)
            if not decision.options:
                write(row, 0, decision.audit_summary["message"])
                continue
            unit = decision.options[0].unit
            label = (decision.audit_summary["message"] if self.web else
                     f"История 1С · {len(decision.options)} из {self.count} · ₽/{unit} с НДС")
            write(row, 0, label)
            for index, option in enumerate(decision.options):
                start = 1 + 4 * index
                title = option.title + (f" · {option.article}" if option.article else "")
                write(row, start, title)
                write(row, start + 1, option.supplier or "Не указан")
                if option.price is None:
                    continue
                price = write(row, start + 2, option.price, number_format="0.00####")
                qty = sheet.cell(row, workspace["mapping"]["quantity"])
                expression = _excel_quantity_expression(qty, qty.coordinate)
                source_scale = int(source["unit_basis"]["scale"])
                target_scale = int(parse_unit_basis(unit)["scale"])
                factor = "" if source_scale == target_scale else f"*{source_scale}/{target_scale}"
                write(row, start + 3, f"=ROUND({expression}*{price.coordinate}{factor},2)", number_format="0.00")
                note = (f"Проверено пользователем · ₽/{unit}. {option.supplier}" if self.web else
                        f"Историческая закупка 1С от {option.purchase_date} · ₽/{unit} с НДС. "
                        f"Склад {option.warehouse or 'не указан'}. Событие {option.event_id}. "
                        "Актуальность и наличие требуют проверки.")
                price.comment = Comment(note, "Averon Import")
                comments.add(price.coordinate)
        return allowed, comments, {title: get_column_letter(first + i) for i, (title, _) in enumerate(columns)}
