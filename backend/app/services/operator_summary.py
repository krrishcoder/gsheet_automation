"""The operator summary: each operator's month, read from the sheet.

The month's operator tab ("Operator Attance Dec 2026") holds the sheet's own dashboard: a table
headed "Operator Name | Working Shifts | Total Trips | Loading Avg | Avg Speed | Salary", filled by
formulas from the attendance tables, with the salary basis above it ("Monthly Base Salary ₹20,000 ·
Month Days 31 · Per-Shift Rate ₹645"). The summary shows those figures as the sheet shows them, so
it always agrees with the sheet. A tab without that dashboard still gets the shifts counted from
the attendance tables ("Sohel: 3 shifts (L11 1, L12 2)").
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

from app.core.config import Settings
from app.database.database import Database
from app.database.repositories import LoaderRepository
from app.schemas.sheets import SheetGrid
from app.services.google_sheets_service import SheetsClient, SheetsError
from app.services.sheet_layout import (
    CellValueError,
    Col,
    SheetLayoutError,
    _region,
    cell_to_date,
    detect_block_layout,
    find_tables,
    normalize_label,
)
from app.services.worksheet_service import MONTH_NAMES, OPERATOR_TITLE_RE, month_operator_tabs

_NAME_HEADERS = frozenset({"operator name", "operator", "name", "operator s name"})


@dataclass
class OperatorLine:
    name: str
    values: list[tuple[str, str]] = field(default_factory=list)  # (header, value as the sheet shows it)
    numbers: dict[str, Decimal] = field(default_factory=dict)  # header -> number, for totals
    detail: str = ""  # "(L11 2, L12 3)" when the shifts were counted per loader


@dataclass
class OperatorSummary:
    year: int
    month: int
    tab: str | None = None
    basis: list[tuple[str, str]] = field(default_factory=list)  # ("Per-Shift Rate", "₹645") …
    headers: list[str] = field(default_factory=list)
    lines: list[OperatorLine] = field(default_factory=list)
    counted: bool = False  # shifts counted from the attendance tables (no dashboard in the tab)
    problems: list[str] = field(default_factory=list)


def _number(value) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def find_dashboard(grid: SheetGrid) -> tuple[int, int] | None:
    """(row, column) of the "Operator Name" header cell that has more headers to its right."""
    for row in range(grid.start_row, grid.last_row + 1):
        for col in range(grid.start_col, grid.last_col + 1):
            if normalize_label(grid.cell(row, col).text) in _NAME_HEADERS and grid.label(row, col + 1):
                return row, col
    return None


def read_dashboard(grid: SheetGrid, summary: OperatorSummary) -> bool:
    found = find_dashboard(grid)
    if found is None:
        return False
    row, col = found
    columns = []
    c = col + 1
    while c <= grid.last_col and grid.label(row, c):
        columns.append((c, grid.label(row, c).strip()))
        c += 1
    summary.headers = [label for _, label in columns]
    # the salary basis sits in the row above: label, value, label, value …
    above = [grid.cell(row - 1, c).text.strip() for c in range(col, col + 2 * len(columns) + 2)] if row > grid.start_row else []
    summary.basis = [(above[i], above[i + 1]) for i in range(0, len(above) - 1, 2) if above[i] and above[i + 1]]
    r = row + 1
    while r <= grid.last_row and grid.cell(r, col).text.strip():
        line = OperatorLine(grid.cell(r, col).text.strip())
        for c, label in columns:
            cell = grid.cell(r, c)
            line.values.append((label, cell.text.strip()))
            number = _number(cell.effective)
            if number is not None:
                line.numbers[label] = number
        summary.lines.append(line)
        r += 1
    return True


def count_shifts(grids: list[SheetGrid], year: int, month: int, summary: OperatorSummary) -> None:
    """Shifts per operator from the attendance tables, when the tab has no dashboard."""
    shifts: dict[str, dict[int, int]] = {}
    names: dict[str, str] = {}
    for grid in grids:
        for table in find_tables(grid):
            if table.loader_number is None or not OPERATOR_TITLE_RE.search(table.title or ""):
                continue
            sub = _region(grid, table)
            try:
                layout, columns = detect_block_layout(sub, "operator")
            except SheetLayoutError:
                continue
            date_col = layout.columns[Col.DATE]
            for row in range(layout.data_start_row, sub.last_row + 1):
                try:
                    day = cell_to_date(sub.cell(row, date_col))
                except CellValueError:
                    continue
                if day is None or (day.year, day.month) != (year, month):
                    continue
                for key, col in columns.items():
                    for name in sub.cell(row, col).text.split(","):
                        name = " ".join(name.split())
                        if not name:
                            continue
                        names.setdefault(name.casefold(), name if any(ch.isupper() for ch in name) else name.title())
                        per_loader = shifts.setdefault(name.casefold(), {})
                        per_loader[table.loader_number] = per_loader.get(table.loader_number, 0) + 1
    summary.counted = True
    summary.headers = ["Working Shifts"]
    for key, per_loader in sorted(shifts.items(), key=lambda kv: (-sum(kv[1].values()), kv[0])):
        total = sum(per_loader.values())
        by_loader = ", ".join(f"L{n:02d} {count}" for n, count in sorted(per_loader.items()))
        summary.lines.append(OperatorLine(names[key], [("Working Shifts", str(total))], {"Working Shifts": Decimal(total)}, f"({by_loader})"))


class OperatorSummaryService:
    def __init__(self, db: Database, sheets: SheetsClient, settings: Settings) -> None:
        self.db = db
        self.sheets = sheets
        self.settings = settings

    def build(self, year: int, month: int) -> OperatorSummary:
        summary = OperatorSummary(year, month)
        with self.db.session() as session:
            files = [f for f in dict.fromkeys(l.spreadsheet_id_for(year, month) for l in LoaderRepository(session).list_all() if l.is_active) if f]
        grids: list[SheetGrid] = []
        for spreadsheet_id in files:
            try:
                titles = self.sheets.get_spreadsheet_info(spreadsheet_id).worksheet_titles
                grids += [self.sheets.read_grid(spreadsheet_id, t) for t in month_operator_tabs(titles, year=year, month=month)]
            except SheetsError as exc:
                if exc.retryable:
                    raise
                summary.problems.append(exc.message)
        for grid in grids:
            if read_dashboard(grid, summary):
                summary.tab = grid.title
                return summary
        if grids:
            summary.tab = ", ".join(g.title for g in grids)
            count_shifts(grids, year, month, summary)
        else:
            summary.problems.append(f"No operator tab for {MONTH_NAMES[month]} {year} (e.g. 'Operator Attendance {MONTH_NAMES[month][:3]} {year}')")
        return summary


# --- Rendering ------------------------------------------------------------------------------------

_SHORT = (  # (header, how it reads, dropped when zero)
    (re.compile(r"shift", re.I), "{v} shift{s}", False),
    (re.compile(r"trip", re.I), "{v} trip{s}", True),
    (re.compile(r"speed", re.I), "speed {v}", True),
    (re.compile(r"avg|average", re.I), "avg {v}", True),
    (re.compile(r"salary|pay|amount", re.I), "{v}", False),
)


def _short(label: str, value: str, number: Decimal | None) -> str | None:
    """"Total Trips" 82 -> "82 trips"; a zero trips/avg/speed (no trips yet) is left out."""
    for pattern, form, drop_zero in _SHORT:
        if pattern.search(label):
            if drop_zero and number == 0:
                return None
            return form.format(v=value, s="" if number == 1 else "s")
    return f"{label} {value}"


def _rupees(amount: Decimal) -> str:
    """Indian grouping: 7096.77 -> ₹7,097, 123456.7 -> ₹1,23,457."""
    digits = str(int(amount.quantize(Decimal(1))))
    head, groups = digits[:-3], [digits[-3:]]
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return "₹" + ",".join(groups)


def render_operator_summary(summary: OperatorSummary) -> str:
    """Plain text (also what the WhatsApp button types)."""
    lines = [f"👷 Operator summary — {MONTH_NAMES[summary.month]} {summary.year}"]
    if summary.basis:
        lines.append(" · ".join(f"{label} {value}" for label, value in summary.basis))
    lines.append("")
    if not summary.lines:
        lines.append("No operator entries yet.")
    for line in summary.lines:
        parts = [_short(label, value, line.numbers.get(label)) for label, value in line.values if value != ""]
        lines.append(f"{line.name}: " + " · ".join(p for p in parts if p) + (f" {line.detail}" if line.detail else ""))
    totals = []
    shifts_label = next((h for h in summary.headers if re.search(r"shift", h, re.I)), None)
    salary_label = next((h for h in summary.headers if re.search(r"salary|pay|amount", h, re.I)), None)
    if shifts_label and summary.lines:
        totals.append(f"{sum((l.numbers.get(shifts_label, Decimal(0)) for l in summary.lines), Decimal(0)).normalize():f} shifts")
    if salary_label and summary.lines:
        totals.append(_rupees(sum((l.numbers.get(salary_label, Decimal(0)) for l in summary.lines), Decimal(0))))
    if totals:
        lines += ["", "Total: " + " · ".join(totals)]
    if summary.counted:
        lines += ["", "(shifts counted from the attendance tables; the tab has no Operator Name dashboard)"]
    for problem in summary.problems:
        lines.append(f"⚠️ {problem}")
    return "\n".join(lines)
