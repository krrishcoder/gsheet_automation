"""A new spreadsheet each month: earlier months keep their file (late reports, cards, summaries)."""

from datetime import date

import pytest
from sqlalchemy import select

from app.bot.commands import UsageError, _set_sheet_args

from app.database.models import Loader, LoaderReportRecord, RecordStatus
from tests.conftest import ADMIN_ID, add_loader, sheet_id
from tests.fakes import add_card_block, build_month_sheet

NOV_ID = sheet_id(11)  # add_loader's file, with 'Loader 11 nov 2026'
DEC_ID = "december-file-abcdefghijklmnop"
DEC_URL = f"https://docs.google.com/spreadsheets/d/{DEC_ID}/edit?usp=drivesdk"
NOV_URL = f"https://docs.google.com/spreadsheets/d/{NOV_ID}/edit"
NOV30, DEC1 = date(2026, 11, 30), date(2026, 12, 1)


def report(day: date, trips: int = 21, qty: str = "696.380") -> str:
    return (
        f"*LOADER REPORT - CHP*\n\n*DATE*:- {day:%d/%m/%Y}\n\n*SHIFT*:- 1st Shift\n\n"
        f"*LOADER - 11*\nTrip:- {trips} Qty:-{qty}\n\n*Total Trip*:-{trips}\n\n*Total Qty*:-{qty}"
    )


def december_file(container, *, title: str = "Loader 11 dec 2026", year: int = 2026, month: int = 12):
    container.sheets.add_spreadsheet(DEC_ID, title="December loaders")
    ws, rows = build_month_sheet(title, year, month, loader_number=11)
    container.sheets.add_worksheet(DEC_ID, ws)
    return ws, rows


def setup(container, *, today=DEC1):
    nov_ws, nov_rows = add_loader(container, 11)  # 'Loader 11 nov 2026', mapped for November
    dec_ws, dec_rows = december_file(container)
    container.today = lambda: today
    return (nov_ws, nov_rows), (dec_ws, dec_rows)


def files(container, number: int = 11) -> dict[tuple[int, int], str]:
    with container.db.session() as s:
        loader = s.scalars(select(Loader).where(Loader.loader_number == number)).one()
        return {(y, m): loader.spreadsheet_id_for(y, m) for y, m in [(2026, 10), (2026, 11), (2026, 12), (2027, 1)]}


def confirm_report(bot, day: date) -> dict:
    summary = bot.send(report(day), user_id=ADMIN_ID)
    return bot.confirm(summary, user_id=ADMIN_ID)


# --- Switching to a new month's file --------------------------------------------------------------------


def test_new_file_from_this_month_keeps_earlier_months_on_the_old_file(bot, container):
    setup(container)
    text = bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)["text"]
    assert "Loader 11 uses this spreadsheet from Dec 2026 (earlier months keep their file)" in text
    assert "December tab: 'Loader 11 dec 2026' (auto-selected)" in text
    assert f"up to Nov 2026: <a href=\"{NOV_URL}\">file …" in text and "from Dec 2026: this file" in text
    assert files(container) == {(2026, 10): NOV_ID, (2026, 11): NOV_ID, (2026, 12): DEC_ID, (2027, 1): DEC_ID}
    with container.db.session() as s:
        loader = s.scalars(select(Loader)).one()
        assert loader.spreadsheet_id == DEC_ID  # the file for the newest months


def test_late_report_for_last_month_goes_to_last_months_file(bot, container):
    (nov_ws, nov_rows), (dec_ws, dec_rows) = setup(container)
    bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)
    assert confirm_report(bot, NOV30)["text"].startswith("✅ SUCCESS")
    assert confirm_report(bot, DEC1)["text"].startswith("✅ SUCCESS")
    assert nov_ws.value(f"D{nov_rows[NOV30]}") == 21
    assert dec_ws.value(f"D{dec_rows[DEC1]}") == 21
    assert {w[0] for w in bot.sheets.writes} == {NOV_ID, DEC_ID}


def test_report_previewed_before_the_switch_can_still_be_confirmed(bot, container):
    (nov_ws, nov_rows), _ = setup(container)
    summary = bot.send(report(NOV30), user_id=ADMIN_ID)
    bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)  # November stays on its file
    assert bot.confirm(summary, user_id=ADMIN_ID)["text"].startswith("✅ SUCCESS")
    assert nov_ws.value(f"D{nov_rows[NOV30]}") == 21


def test_report_previewed_before_its_month_moved_is_refused(bot, container):
    _, (dec_ws, dec_rows) = setup(container)
    container.sheets.add_worksheet(NOV_ID, build_month_sheet("Loader 11 dec 2026", 2026, 12)[0])
    summary = bot.send(report(DEC1), user_id=ADMIN_ID)  # previewed against the November file
    bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)
    bot.confirm(summary, user_id=ADMIN_ID)
    with container.db.session() as s:
        record = s.scalars(select(LoaderReportRecord)).one()
        assert (record.processing_status, record.error_code) == (RecordStatus.CONFLICT, "CONFIGURATION_CHANGED")
    assert dec_ws.value(f"D{dec_rows[DEC1]}") is None


def test_month_summary_and_check_sheet_read_that_months_file(bot, container):
    setup(container)
    bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)
    nov = bot.send("/check_sheet 11 2026 11", user_id=ADMIN_ID)["text"]
    assert "Spreadsheet: <b>Loader 11 production</b>" in nov and "'Loader 11 nov 2026'" in nov
    dec = bot.send("/check_sheet 11", user_id=ADMIN_ID)["text"]
    assert "Spreadsheet: <b>December loaders</b>" in dec and "'Loader 11 dec 2026'" in dec
    summary_nov = bot.send("/summary 11 2026 11", user_id=ADMIN_ID)["text"]
    assert "November 2026" in summary_nov and "No worksheet" not in summary_nov


def test_card_for_last_month_goes_to_last_months_file(bot, container):
    (nov_ws, _), (dec_ws, _) = setup(container)
    nov_cards = add_card_block(nov_ws, top=41, month=11)
    add_card_block(dec_ws, top=41, month=12)
    bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)
    summary = bot.send("L11 30-11\nT1 37", user_id=ADMIN_ID)
    button = next(d for d in bot.telegram.buttons(summary) if d.startswith("kc:"))
    bot.press(button, user_id=ADMIN_ID, message=summary)
    assert nov_ws.value(f"F{nov_cards[NOV30]}") == 37
    assert all(w[0] == NOV_ID for w in bot.sheets.writes)


def test_setting_the_same_file_again_changes_nothing(bot, container):
    setup(container)
    bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)
    text = bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)["text"]
    assert "already uses this spreadsheet for Dec 2026" in text
    with container.db.session() as s:
        assert len(s.scalars(select(Loader)).one().spreadsheets) == 2


def test_loader_info_and_list_show_each_months_file(bot, container):
    setup(container)
    bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)
    info = bot.send("/loader_info 11", user_id=ADMIN_ID)["text"]
    assert "Files:" in info and "• up to Nov 2026: <a href" in info and f"• from Dec 2026: <a href=\"{DEC_URL}\">" in info
    listing = bot.send("/list_loaders", user_id=ADMIN_ID)["text"]
    assert "files up to Nov 2026 <a href" in listing and "from Dec 2026 <a href" in listing


# --- Naming the month ---------------------------------------------------------------------------------


def test_example_placeholder_brackets_are_ignored(bot, container):
    """The user copied "<December link>" from an example: '<December' and 'link>' are read sensibly."""
    setup(container)
    text = bot.send(f"/set_sheet 11 <December {DEC_URL}>", user_id=ADMIN_ID)["text"]
    assert "uses this spreadsheet from Dec 2026" in text
    assert files(container)[(2026, 12)] == DEC_ID


def test_month_forms():
    today = DEC1
    for form, start in [
        ("dec 2026", (2026, 12)),
        ("december", (2026, 12)),
        ("12-2026", (2026, 12)),
        ("2026-12", (2026, 12)),
        ("from jan", (2027, 1)),  # in December, "jan" is next January
        ("Jan2027", (2027, 1)),
        ("nov", (2026, 11)),
    ]:
        assert _set_sheet_args(["1", "8", *form.split(), DEC_URL], today) == ([1, 8], start, DEC_URL), form
    assert _set_sheet_args(["L11", "loader-8", f"{DEC_URL}>"], today) == ([8, 11], None, DEC_URL)
    with pytest.raises(UsageError, match="month name before the year"):
        _set_sheet_args(["11", "2026", DEC_URL], today)
    with pytest.raises(UsageError, match="URL is missing"):
        _set_sheet_args(["11", "dec"], today)


def test_file_set_up_in_advance_starts_at_its_month(bot, container):
    setup(container, today=date(2026, 11, 28))
    text = bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)["text"]
    assert "uses this spreadsheet from Dec 2026" in text
    assert files(container)[(2026, 11)] == NOV_ID


def test_copied_file_with_last_months_tab_name_never_takes_last_month(bot, container):
    add_loader(container, 11)
    december_file(container, title="Loader 11 nov 2026", month=11)  # copied, tab not renamed yet
    container.today = lambda: DEC1
    text = bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)["text"]
    assert "uses this spreadsheet from Dec 2026" in text
    assert "No worksheet configured for December 2026" in text
    assert files(container)[(2026, 11)] == NOV_ID


def test_later_month_keeps_its_own_file_when_an_earlier_one_is_set(bot, container):
    setup(container)
    jan = "https://docs.google.com/spreadsheets/d/january-file-abcdefghijklmnop/edit"
    bot.send(f"/set_sheet 11 jan 2027 {jan}", user_id=ADMIN_ID)
    bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)
    assert files(container) == {
        (2026, 10): NOV_ID,
        (2026, 11): NOV_ID,
        (2026, 12): DEC_ID,
        (2027, 1): "january-file-abcdefghijklmnop",
    }


# --- Starting again on an empty database --------------------------------------------------------------


def _fresh_files(container):
    container.sheets.add_spreadsheet(NOV_ID, title="November loaders")
    container.sheets.add_worksheet(NOV_ID, build_month_sheet("Loader 11 nov 2026", 2026, 11)[0])
    december_file(container)
    container.today = lambda: DEC1


def test_empty_database_old_file_first_then_new_file(bot, container):
    _fresh_files(container)
    text = bot.send(f"/set_sheet 11 {NOV_URL}", user_id=ADMIN_ID)["text"]
    assert "Loader 11 registered (file for Nov 2026)" in text
    assert "No worksheet configured for December 2026" in text  # this month's tab is not in that file
    bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)
    assert files(container) == {(2026, 10): NOV_ID, (2026, 11): NOV_ID, (2026, 12): DEC_ID, (2027, 1): DEC_ID}


def test_empty_database_new_file_first_then_old_file_named(bot, container):
    _fresh_files(container)
    assert "Loader 11 registered ·" in bot.send(f"/set_sheet 11 {DEC_URL}", user_id=ADMIN_ID)["text"]
    text = bot.send(f"/set_sheet 11 nov 2026 {NOV_URL}", user_id=ADMIN_ID)["text"]
    assert "uses this spreadsheet from Nov 2026" in text
    assert files(container) == {(2026, 10): NOV_ID, (2026, 11): NOV_ID, (2026, 12): DEC_ID, (2027, 1): DEC_ID}
