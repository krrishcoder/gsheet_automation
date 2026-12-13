"""Choosing the monthly worksheet (tab) inside a loader's spreadsheet.

1. An explicit mapping (loader, year, month) -> tab name always wins. If that tab does not exist
   the update fails; it is never redirected to another tab.
2. Without a mapping, and only when WORKSHEET_AUTO_DETECT is on, a tab is selected if exactly one
   tab title names this loader number, this month and this year (e.g. "Loader 11 nov 2026",
   "Oct loader 08 2026"). Zero or several candidates is an error. The chosen tab is shown in the
   confirmation summary before anything is written.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MONTH_ALIASES: dict[int, frozenset[str]] = {
    1: frozenset({"jan", "january"}),
    2: frozenset({"feb", "february"}),
    3: frozenset({"mar", "march"}),
    4: frozenset({"apr", "april"}),
    5: frozenset({"may"}),
    6: frozenset({"jun", "june"}),
    7: frozenset({"jul", "july"}),
    8: frozenset({"aug", "august"}),
    9: frozenset({"sep", "sept", "september"}),
    10: frozenset({"oct", "october"}),
    11: frozenset({"nov", "november"}),
    12: frozenset({"dec", "december"}),
}
MONTH_NAMES = {n: name.title() for n, name in {
    1: "january", 2: "february", 3: "march", 4: "april", 5: "may", 6: "june",
    7: "july", 8: "august", 9: "september", 10: "october", 11: "november", 12: "december",
}.items()}


class WorksheetResolutionError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class WorksheetResolution:
    worksheet_name: str
    auto_detected: bool
    shared: bool = False  # a month tab with no loader number: the loader's table must carry its title


def parse_month(token: str) -> int | None:
    token = token.strip().lower().rstrip(".")
    if token.isdigit():
        month = int(token)
        return month if 1 <= month <= 12 else None
    for month, aliases in MONTH_ALIASES.items():
        if token in aliases:
            return month
    return None


def _title_tokens(title: str) -> tuple[set[int], set[int], set[int]]:
    tokens = re.findall(r"[a-z]+|\d+", title.lower())
    numbers = {int(t) for t in tokens if t.isdigit() and len(t) <= 3}
    years = {int(t) for t in tokens if t.isdigit() and len(t) == 4}
    months = {m for t in tokens if t.isalpha() for m, aliases in MONTH_ALIASES.items() if t in aliases}
    return numbers, years, months


_LOADER_WORDS = frozenset({"loader", "loaders", "ldr"})


def loader_number_in_title(title: str) -> int | None:
    """Loader a tab belongs to: the title says "loader" and holds exactly one 1-3 digit number.
    "Loader 01 nov 2026" -> 1, "Oct loader 08 2026" -> 8, "Sept 2026" / "Loader 11 & 12" -> None."""
    tokens = re.findall(r"[a-z]+|\d+", title.lower())
    if not _LOADER_WORDS.intersection(tokens):
        return None
    numbers = {int(t) for t in tokens if t.isdigit() and len(t) <= 3}
    if len(numbers) != 1:
        return None
    number = numbers.pop()
    return number if 1 <= number <= 999 else None


def loader_tabs(titles: list[str]) -> dict[int, list[str]]:
    """{loader number: [tab titles]} for every tab that clearly belongs to one loader."""
    found: dict[int, list[str]] = {}
    for title in titles:
        number = loader_number_in_title(title)
        if number is not None:
            found.setdefault(number, []).append(title)
    return found


def title_matches(title: str, *, loader_number: int, year: int, month: int) -> bool:
    numbers, years, months = _title_tokens(title)
    return numbers == {loader_number} and years == {year} and months == {month}


# "Loader 11 Operator Attance" / "Operator Attendance": a table (or tab) of who ran each shift. Its
# headers may read "1st Shift Trips" (copied from the card block), so the title decides its kind.
OPERATOR_TITLE_RE = re.compile(r"operator|attend|attan", re.I)


def is_operator_tab(title: str) -> bool:
    """"Operator Attance Dec 2026": the month's operator attendance, never a loader's report tab."""
    return bool(OPERATOR_TITLE_RE.search(title))


def operator_tabs(titles: list[str], *, loader_number: int, year: int, month: int) -> list[str]:
    """Operator attendance tabs for the month: for all loaders, or named for this one."""
    found = []
    for title in titles:
        numbers, years, months = _title_tokens(title)
        if is_operator_tab(title) and years == {year} and months == {month} and numbers in (set(), {loader_number}):
            found.append(title)
    return found


def month_operator_tabs(titles: list[str], *, year: int, month: int) -> list[str]:
    """Every operator attendance tab for the month, whichever loader it is for."""
    found = []
    for title in titles:
        _, years, months = _title_tokens(title)
        if is_operator_tab(title) and years == {year} and months == {month}:
            found.append(title)
    return found


def tab_months(titles: list[str], loader_number: int) -> set[tuple[int, int]]:
    """(year, month) of every tab that could hold this loader: named for it, or a month tab for all."""
    found = set()
    for title in titles:
        numbers, years, months = _title_tokens(title)
        if is_operator_tab(title):
            continue
        if numbers in (set(), {loader_number}) and len(years) == 1 and len(months) == 1:
            found.add((next(iter(years)), next(iter(months))))
    return found


def month_label(year: int, month: int) -> str:
    return f"{MONTH_NAMES[month][:3]} {year}"


def is_shared_month_tab(title: str, *, year: int, month: int) -> bool:
    """A tab named only for the month (no loader number), e.g. "Nov 2026", "CHP November 2026"."""
    numbers, years, months = _title_tokens(title)
    return not numbers and years == {year} and months == {month}


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip().lower()


def resolve_worksheet(
    *,
    loader_number: int,
    year: int,
    month: int,
    configured_name: str | None,
    available_titles: list[str],
    auto_detect: bool,
) -> WorksheetResolution:
    period = f"{MONTH_NAMES[month]} {year}"
    if configured_name:
        if configured_name in available_titles:
            return WorksheetResolution(configured_name, auto_detected=False)
        near = [t for t in available_titles if _norm(t) == _norm(configured_name)]
        hint = f" A tab named '{near[0]}' exists — update the mapping with /set_worksheet." if near else ""
        raise WorksheetResolutionError(
            "WORKSHEET_NOT_FOUND",
            f"Configured worksheet '{configured_name}' for {period} does not exist in the spreadsheet.{hint}",
        )
    setup = f'/set_worksheet {loader_number} {year} {month} "<tab name>"'
    if not auto_detect:
        raise WorksheetResolutionError(
            "WORKSHEET_NOT_CONFIGURED", f"No worksheet configured for {period}. Admin: {setup}"
        )
    titles = [t for t in available_titles if not is_operator_tab(t)]  # "Operator Attance Dec 2026"
    candidates = [t for t in titles if title_matches(t, loader_number=loader_number, year=year, month=month)]
    shared = False
    if not candidates:
        # One tab for the month holding every loader's table, e.g. "Nov 2026" or "CHP nov 2026".
        candidates = [t for t in titles if is_shared_month_tab(t, year=year, month=month)]
        shared = True
    if len(candidates) == 1:
        return WorksheetResolution(candidates[0], auto_detected=True, shared=shared)
    if not candidates:
        raise WorksheetResolutionError(
            "WORKSHEET_NOT_CONFIGURED",
            f"No worksheet configured for {period} and no tab clearly named for it. Admin: {setup}",
        )
    raise WorksheetResolutionError(
        "WORKSHEET_AMBIGUOUS",
        f"Several tabs could be {period}: {', '.join(repr(c) for c in candidates)}. Admin: {setup}",
    )
