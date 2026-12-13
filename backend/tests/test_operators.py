"""Operators: short codes in card messages, full names in the Operator attendance table."""

from datetime import date

import pytest
from sqlalchemy import select

from app.database.models import CardEntry, CardStatus, Operator
from app.services.operator_service import OperatorError, OperatorService
from app.services.worksheet_service import resolve_worksheet
from tests.conftest import ADMIN_ID, USER_ID, add_loader
from tests.fakes import FakeWorksheet, add_operator_block
from tests.test_cards import SHARED_ID, card, send_and_confirm, setup_shared

D9 = date(2026, 11, 9)
CARD_ROW = 51  # 09-11 in the card block
OP_ROW = 13  # 09-11 in the operator table (title C3, header C4, 01-11 at C5)


def add_operators(bot, names: str = "Sohel, Guddu, Bindesh") -> str:
    return bot.send(f"/operator_add {names}", user_id=ADMIN_ID)["text"]


def operator_tab(container, title: str = "Operator Attance Nov 2026"):
    """The month's operator tab, as in the real file: Loader 11's table at C3, Loader 12's at H3."""
    ws = FakeWorksheet(title)
    rows = add_operator_block(ws, top=3, left=3, loader_number=11)
    add_operator_block(ws, top=3, left=8, loader_number=12)
    container.sheets.add_worksheet(SHARED_ID, ws)
    return ws, rows


def ops(ws, row=OP_ROW):
    """(1st, 2nd, 3rd) shift names of Loader 11's operator row (columns D–F)."""
    return tuple(ws.value(f"{c}{row}") for c in "DEF")


# --- Codes ----------------------------------------------------------------------------------------


def test_code_is_first_two_letters_and_numbered_when_two_match(container):
    with container.db.session() as s:
        service = OperatorService(s)
        assert service.add("Sohel", actor=ADMIN_ID).operator.code == "SO"
        assert service.add("guddu", actor=ADMIN_ID).operator.name == "Guddu"  # typed in lower case
        assert service.add("Sachin", actor=ADMIN_ID).operator.code == "SA"
        added = service.add("Saurabh", actor=ADMIN_ID)
        assert added.operator.code == "SA2"
        assert [(op.name, op.code, old) for op, old in added.renumbered] == [("Sachin", "SA1", "SA")]
        assert service.add("Sanjay", actor=ADMIN_ID).operator.code == "SA3"
        assert service.add("Shaimmi Devi", code="SH", actor=ADMIN_ID).operator.code == "SH"
        with pytest.raises(OperatorError, match="already an operator"):
            service.add("SOHEL", actor=ADMIN_ID)
        with pytest.raises(OperatorError, match="already Shaimmi Devi's"):
            service.add("Shyam", code="SH", actor=ADMIN_ID)
        assert service.find("sa2").name == "Saurabh" and service.find("sohel").code == "SO"


def test_operator_commands(bot, container):
    add_loader(container, 11)  # USER_ID becomes a registered reporter
    text = add_operators(bot, "Sohel, Guddu\nBindesh\nShaimmi SH")
    assert "✅ <b>SO</b> = Sohel" in text and "✅ <b>GU</b> = Guddu" in text and "✅ <b>BI</b> = Bindesh" in text
    assert "✅ <b>SH</b> = Shaimmi" in text
    text = add_operators(bot, "Sonu")
    assert "✅ <b>SO2</b> = Sonu" in text and "Sohel is now <b>SO1</b> (was SO)" in text
    assert "already an operator" in add_operators(bot, "guddu")
    listing = bot.send("/operators", user_id=USER_ID)["text"]  # reporters may look up codes
    assert "• <b>BI</b> = Bindesh" in listing and "• <b>SO1</b> = Sohel" in listing
    assert "requires administrator" in bot.send("/operator_add Ramesh", user_id=USER_ID)["text"]
    assert "Removed GU = Guddu" in bot.send("/operator_remove gu", user_id=ADMIN_ID)["text"]
    assert "No operator 'Guddu'" in bot.send("/operator_remove Guddu", user_id=ADMIN_ID)["text"]
    with container.db.session() as s:
        assert sorted(op.code for op in s.scalars(select(Operator))) == ["BI", "SH", "SO1", "SO2"]


# --- Card messages ------------------------------------------------------------------------------------


def test_operator_name_goes_to_the_operator_tab(bot, container):
    ws, _ = setup_shared(container, bot)
    op_ws, _ = operator_tab(container)
    add_operators(bot)
    summary, result = send_and_confirm(bot, "L11 09-11\nT1 52 O1 4268 C1 4272 SO\nT2 40 GU")
    s = summary["text"]
    assert "Operator — Loader 11 Operator Attance in 'Operator Attance Nov 2026', row 13" in s
    assert "• 1st: Sohel (SO) (D13, new)" in s and "• 2nd: Guddu (GU) (E13, new)" in s
    assert result["text"].startswith("✅ <b>Saved</b>")
    assert "• 1st shift operator Sohel (D13)" in result["text"]
    assert ops(op_ws) == ("Sohel", "Guddu", None)
    assert card(ws, CARD_ROW)[1:3] == (52, 40)
    assert {w[1] for w in bot.sheets.writes} == {"Loader Report nov 2026", "Operator Attance Nov 2026"}


def test_lone_operator_line_belongs_to_the_only_shift(bot, container):
    """The boss's example: the operator on its own line after H."""
    setup_shared(container, bot)
    op_ws, _ = operator_tab(container)
    add_operators(bot)
    send_and_confirm(bot, "L11 09-11\nT1 52 O1 4268 C1 4272\nH 120 4272\n'SO'")
    assert ops(op_ws) == ("Sohel", None, None)


def test_operator_by_full_name_and_in_lower_case(bot, container):
    setup_shared(container, bot)
    op_ws, _ = operator_tab(container)
    add_operators(bot)
    send_and_confirm(bot, "L11 09-11\nT1 52 bindesh\nT3 40 so")
    assert ops(op_ws) == ("Bindesh", None, "Sohel")


def test_operator_table_in_the_loaders_own_tab(bot, container):
    """Next to the Card Details block: its "1st Shift Trips" headers do not make it a second card block."""
    ws, _ = setup_shared(container, bot)
    rows = add_operator_block(ws, top=100, left=4, month=11)
    add_operators(bot)
    summary, _ = send_and_confirm(bot, "L11 09-11\nT1 52 SO")
    assert "Operator — Loader 11 Operator Attance, row" in summary["text"]
    assert ws.value(f"E{rows[D9]}") == "Sohel"
    assert card(ws, CARD_ROW)[1] == 52


def test_unknown_code_and_unplaced_operator_are_refused(bot, container):
    setup_shared(container, bot)
    operator_tab(container)
    add_operators(bot)
    text = bot.send("L11 09-11\nT1 52 XY", user_id=ADMIN_ID)["text"]
    assert "'XY' is not an operator code" in text and "/operators" in text
    text = bot.send("L11 09-11\nT1 52 T2 40\nSO", user_id=ADMIN_ID)["text"]
    assert "Operator SO (Sohel): which shift?" in text and "several shifts" in text
    with container.db.session() as s:
        assert s.scalars(select(CardEntry)).first() is None  # nothing was saved for either


def test_words_are_ignored_while_no_operator_is_set_up(bot, container):
    ws, _ = setup_shared(container, bot)
    operator_tab(container)
    send_and_confirm(bot, "L11 09-11\nT1 52 SO")
    assert card(ws, CARD_ROW)[1] == 52


def test_filler_words_are_not_operators(bot, container):
    setup_shared(container, bot)
    op_ws, _ = operator_tab(container)
    add_operators(bot)
    send_and_confirm(bot, "L11 09-11\nT1 52 O1 4268 C1 4272 hm\nOperator: SO")
    assert ops(op_ws) == ("Sohel", None, None)


def test_name_already_there_in_another_case_is_unchanged(bot, container):
    setup_shared(container, bot)
    op_ws, _ = operator_tab(container)
    op_ws.set(f"D{OP_ROW}", "sohel ")
    add_operators(bot)
    summary, _ = send_and_confirm(bot, "L11 09-11\nT1 52 SO")
    assert "• 1st: Sohel (SO) (D13, already in sheet)" in summary["text"]
    assert op_ws.value(f"D{OP_ROW}") == "sohel "  # not rewritten


def test_other_name_already_there_is_shown_as_a_change(bot, container):
    setup_shared(container, bot)
    op_ws, _ = operator_tab(container)
    op_ws.set(f"D{OP_ROW}", "Guddu")
    add_operators(bot)
    summary, _ = send_and_confirm(bot, "L11 09-11\nT1 52 SO")
    assert "• 1st: Sohel (SO) (D13, ⚠️ replaces Guddu)" in summary["text"]
    assert op_ws.value(f"D{OP_ROW}") == "Sohel"


def test_operator_cell_edited_before_confirm_is_a_conflict(bot, container):
    setup_shared(container, bot)
    op_ws, _ = operator_tab(container)
    add_operators(bot)
    summary = bot.send("L11 09-11\nT1 52 SO", user_id=ADMIN_ID)
    op_ws.set(f"D{OP_ROW}", "Guddu")
    button = next(d for d in bot.telegram.buttons(summary) if d.startswith("kc:"))
    bot.press(button, user_id=ADMIN_ID, message=summary)
    with container.db.session() as s:
        entry = s.scalars(select(CardEntry)).one()
        assert (entry.status, entry.error_code) == (CardStatus.CONFLICT, "SHEET_CHANGED")
        assert "Operator Attance Nov 2026!D13 changed" in entry.error_message
    assert bot.sheets.writes == []


def test_missing_operator_table_blocks_the_entry(bot, container):
    setup_shared(container, bot)
    add_operators(bot)
    text = bot.send("L11 09-11\nT1 52 SO", user_id=ADMIN_ID)["text"]
    assert "No Operator table for Loader 11" in text and "⛔ Not saved" in text


# --- The operator tab never stands in for a loader's report tab -----------------------------------------


def test_operator_tab_is_not_a_month_tab_for_reports():
    titles = ["Dashboad", "Loader Report dec 2026", "Loader 12 dec 2026", "Operator Attance Dec 2026", "Calc_Data"]
    resolution = resolve_worksheet(
        loader_number=11, year=2026, month=12, configured_name=None, available_titles=titles, auto_detect=True
    )
    assert resolution.worksheet_name == "Loader Report dec 2026" and resolution.shared


def test_check_sheet_shows_the_operator_table(bot, container):
    setup_shared(container, bot)
    operator_tab(container)
    text = bot.send("/check_sheet 11", user_id=ADMIN_ID)["text"]
    assert "Operator table: 'Loader 11 Operator Attance'" in text and "in 'Operator Attance Nov 2026' · shifts → D, E, F" in text
