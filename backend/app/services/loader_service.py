"""Loader and worksheet configuration (spreadsheet URLs, monthly tab mappings)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.database.models import Loader, LoaderSpreadsheet, LoaderWorksheet
from app.database.repositories import LoaderRepository, audit
from app.services.worksheet_service import month_label

_SPREADSHEET_URL_RE = re.compile(
    r"^https://docs\.google\.com/spreadsheets/(?:u/\d+/)?d/(?P<id>[A-Za-z0-9_-]{20,})(?:[/?#].*)?$"
)
_LOADER_TOKEN_RE = re.compile(r"^(?:loader|ldr|l)?[\s\-_#]*0*(?P<num>\d{1,3})$", re.I)


class ConfigurationError(ValueError):
    pass


def extract_spreadsheet_id(url: str) -> str:
    match = _SPREADSHEET_URL_RE.match(url.strip())
    if not match:
        raise ConfigurationError(
            "Not a Google Sheets URL. Expected https://docs.google.com/spreadsheets/d/<id>/edit"
        )
    return match.group("id")


def parse_loader_number(token: str) -> int:
    match = _LOADER_TOKEN_RE.match(token.strip())
    if not match or not 1 <= int(match.group("num")) <= 999:
        raise ConfigurationError(f"Invalid loader number '{token}'")
    return int(match.group("num"))


# Start of the file a loader had before files were kept per month: it holds every month before the new one.
EARLIEST_MONTH = (2000, 1)


@dataclass(frozen=True)
class SetSheetResult:
    loader: Loader
    created: bool
    previous_url: str | None  # file the start month used before (None for a new loader)
    changed: bool = False  # the start month now uses another file
    start: tuple[int, int] | None = None


def previous_month(year: int, month: int) -> tuple[int, int]:
    return (year, month - 1) if month > 1 else (year - 1, 12)


def file_periods(loader: Loader) -> list[tuple[str, str, str]]:
    """[(months, spreadsheet id, url)] — which months each of the loader's files holds."""
    entries = loader.files()
    if not entries:
        return [("every month", loader.spreadsheet_id, loader.spreadsheet_url)]
    periods = []
    for i, entry in enumerate(entries):
        nxt = entries[i + 1].start if i + 1 < len(entries) else None
        end = previous_month(*nxt) if nxt else None
        if len(entries) == 1:
            months = "every month"
        elif i == 0:
            months = f"up to {month_label(*end)}"
        elif end is None:
            months = f"from {month_label(*entry.start)}"
        elif end == entry.start:
            months = month_label(*entry.start)
        else:
            months = f"{month_label(*entry.start)} – {month_label(*end)}"
        periods.append((months, entry.spreadsheet_id, entry.spreadsheet_url))
    return periods


class LoaderService:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.repo = LoaderRepository(session)

    def require(self, loader_number: int) -> Loader:
        loader = self.repo.get_by_number(loader_number)
        if loader is None:
            raise ConfigurationError(
                f"Loader {loader_number:02d} is not registered. Use /set_sheet {loader_number} <spreadsheet URL>"
            )
        return loader

    def set_sheet(self, loader_number: int, url: str, *, actor: int, start: tuple[int, int]) -> SetSheetResult:
        """Use this file from ``start`` (year, month) on, until a later month that has a file of its own.
        Earlier months keep the file they had."""
        spreadsheet_id = extract_spreadsheet_id(url)
        url = url.strip()
        year, month = start
        if not 2000 <= year <= 2100 or not 1 <= month <= 12:
            raise ConfigurationError("Month must be between Jan 2000 and Dec 2100")
        loader = self.repo.get_by_number(loader_number)
        if loader is None:
            loader = Loader(loader_number=loader_number, spreadsheet_url=url, spreadsheet_id=spreadsheet_id, is_active=True)
            loader.spreadsheets.append(self._entry(start, url, spreadsheet_id, actor))
            self.session.add(loader)
            self.session.flush()
            audit(
                self.session, "loader_created", actor=actor, entity_type="loader", entity_id=loader_number,
                url=url, from_month=month_label(year, month),
            )
            return SetSheetResult(loader, True, None, changed=True, start=start)
        previous_id, previous_url = loader.file_for(year, month)
        if previous_id == spreadsheet_id:
            return SetSheetResult(loader, False, previous_url, changed=False, start=start)
        if not loader.spreadsheets:
            # Set up before files were kept per month: its file so far holds every earlier month.
            loader.spreadsheets.append(
                self._entry(EARLIEST_MONTH, loader.spreadsheet_url, loader.spreadsheet_id, None)
            )
        entry = next((e for e in loader.spreadsheets if e.start == start), None)
        if entry is None:
            loader.spreadsheets.append(self._entry(start, url, spreadsheet_id, actor))
        else:
            entry.spreadsheet_url, entry.spreadsheet_id, entry.set_by = url, spreadsheet_id, actor
        self._drop_repeats(loader)
        newest = loader.files()[-1]
        loader.spreadsheet_url, loader.spreadsheet_id = newest.spreadsheet_url, newest.spreadsheet_id
        self.session.flush()
        audit(
            self.session,
            "loader_sheet_updated",
            actor=actor,
            entity_type="loader",
            entity_id=loader_number,
            from_month=month_label(year, month),
            old_url=previous_url,
            new_url=url,
        )
        return SetSheetResult(loader, False, previous_url, changed=True, start=start)

    @staticmethod
    def _entry(start: tuple[int, int], url: str, spreadsheet_id: str, actor: int | None) -> LoaderSpreadsheet:
        return LoaderSpreadsheet(
            start_year=start[0], start_month=start[1], spreadsheet_url=url, spreadsheet_id=spreadsheet_id, set_by=actor
        )

    @staticmethod
    def _drop_repeats(loader: Loader) -> None:
        """A month that starts the same file as the month before adds nothing."""
        previous = None
        for entry in loader.files():
            if previous is not None and entry.spreadsheet_id == previous.spreadsheet_id:
                loader.spreadsheets.remove(entry)
            else:
                previous = entry

    def set_active(self, loader_number: int, active: bool, *, actor: int) -> Loader:
        loader = self.require(loader_number)
        loader.is_active = active
        audit(
            self.session,
            "loader_enabled" if active else "loader_disabled",
            actor=actor,
            entity_type="loader",
            entity_id=loader_number,
        )
        return loader

    def set_worksheet(self, loader_number: int, year: int, month: int, name: str, *, actor: int) -> tuple[LoaderWorksheet, str | None]:
        if not 2000 <= year <= 2100:
            raise ConfigurationError("Year must be between 2000 and 2100")
        if not 1 <= month <= 12:
            raise ConfigurationError("Month must be between 1 and 12")
        name = name.strip()
        if not name or len(name) > 100:
            raise ConfigurationError("Worksheet name must be 1-100 characters")
        loader = self.require(loader_number)
        mapping = self.repo.get_worksheet(loader.id, year, month)
        previous = None
        if mapping is None:
            mapping = LoaderWorksheet(loader_id=loader.id, year=year, month=month, worksheet_name=name, is_active=True)
            self.session.add(mapping)
        else:
            previous = mapping.worksheet_name
            mapping.worksheet_name = name
            mapping.is_active = True
        self.session.flush()
        audit(
            self.session,
            "worksheet_mapped",
            actor=actor,
            entity_type="loader",
            entity_id=loader_number,
            year=year,
            month=month,
            old_name=previous,
            new_name=name,
        )
        return mapping, previous

    def remove_worksheet(self, loader_number: int, year: int, month: int, *, actor: int) -> bool:
        loader = self.require(loader_number)
        mapping = self.repo.get_worksheet(loader.id, year, month)
        if mapping is None:
            return False
        self.session.delete(mapping)
        audit(
            self.session,
            "worksheet_unmapped",
            actor=actor,
            entity_type="loader",
            entity_id=loader_number,
            year=year,
            month=month,
            old_name=mapping.worksheet_name,
        )
        return True

    def configured_worksheet(self, loader: Loader, year: int, month: int) -> str | None:
        mapping = self.repo.get_worksheet(loader.id, year, month)
        return mapping.worksheet_name if mapping and mapping.is_active else None
