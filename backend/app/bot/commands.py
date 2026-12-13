"""Telegram slash commands (user and administrator)."""

from __future__ import annotations

import logging
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, replace

from app.bot.card_handler import CARD_FORMAT_HELP
from app.bot.summary_handler import (
    SUMMARY_AUTO,
    SUMMARY_LOADERS,
    operator_summary_message,
    summary_auto,
    summary_loaders,
    summary_message,
)
from app.bot.confirmation_handler import approve_correction, reject_correction
from app.bot.formatting import fmt_date, h, loader_label, render_report_brief, render_result
from app.container import AppContainer
from app.database.models import RecordStatus, ReportStatus, SummaryRecipient, TrustedChat, User, UserRole
from app.database.repositories import (
    LoaderRepository,
    ReportRepository,
    SettingRepository,
    SummaryRecipientRepository,
    TrustedChatRepository,
    UserRepository,
    audit,
)
from app.schemas.telegram import TgMessage
from app.services.google_sheets_service import SheetsError
from app.services.loader_service import (
    ConfigurationError,
    LoaderService,
    extract_spreadsheet_id,
    file_periods,
    parse_loader_number,
)
from app.services.summary_service import normalize_phone
from app.services.operator_service import OperatorError, OperatorService, is_code
from app.services.sheet_layout import (
    Col,
    SheetLayoutError,
    column_letter,
    date_rows_summary,
    find_report_tables,
    locate_block,
    locate_table,
)
from app.services.worksheet_service import (
    MONTH_NAMES,
    WorksheetResolutionError,
    loader_tabs,
    month_label,
    operator_tabs,
    parse_month,
    resolve_worksheet,
    tab_months,
)
from app.worker.job_queue import JobType, enqueue

log = logging.getLogger(__name__)


class UsageError(ValueError):
    pass


@dataclass
class CommandContext:
    container: AppContainer
    message: TgMessage
    user: User | None
    is_admin: bool
    args: list[str]
    update_id: int

    @property
    def actor_id(self) -> int:
        return self.message.from_user.id if self.message.from_user else 0


@dataclass(frozen=True)
class Command:
    handler: Callable[[CommandContext], "str | tuple[str, dict]"]  # text, or (text, reply markup)
    usage: str
    description: str
    admin_only: bool = False
    requires_user: bool = True


COMMANDS: dict[str, Command] = {}


def command(name: str, usage: str, description: str, *, admin_only: bool = False, requires_user: bool = True):
    def register(func: Callable[[CommandContext], str]) -> Callable[[CommandContext], str]:
        COMMANDS[name] = Command(func, usage, description, admin_only, requires_user)
        return func

    return register


_COMMAND_RE = re.compile(r"^/(?P<name>[A-Za-z0-9_]+)(?:@(?P<bot>[A-Za-z0-9_]+))?(?:\s+(?P<rest>.*))?$", re.S)
_SMART_QUOTES = str.maketrans({"“": '"', "”": '"', "„": '"', "‘": "'", "’": "'"})


def split_args(text: str) -> list[str]:
    try:
        return shlex.split(text.translate(_SMART_QUOTES))
    except ValueError as exc:
        raise UsageError(f"Could not read the arguments ({exc}). Check the quotes.") from exc


def handle_command(container: AppContainer, update_id: int, message: TgMessage) -> None:
    text = (message.content or "").strip()
    match = _COMMAND_RE.match(text)
    if not match:
        return
    addressed_to = match.group("bot")
    own_username = container.settings.telegram_bot_username.lstrip("@").lower()
    if addressed_to and own_username and addressed_to.lower() != own_username:
        return  # "/help@SomeOtherBot" in a group
    name = match.group("name").lower()
    cmd = COMMANDS.get(name)
    reply_to = message.message_id
    if cmd is None:
        if message.chat.is_private:
            container.telegram.send_message(message.chat.id, "Unknown command. Send /help.", reply_to_message_id=reply_to)
        return

    with container.db.session() as session:
        user = container.auth.resolve_user(session, message.from_user)
        is_admin = container.auth.is_admin(user)
        if cmd.admin_only and not is_admin:
            audit(session, "admin_command_denied", actor=message.from_user.id if message.from_user else None, command=name)

    if cmd.admin_only and not is_admin:
        reply = "⛔ This command requires administrator rights."
    elif cmd.requires_user and user is None:
        reply = "⛔ You are not registered. Send /start to see your Telegram ID and ask an administrator for access."
    else:
        try:
            ctx = CommandContext(container, message, user, is_admin, split_args(match.group("rest") or ""), update_id)
            reply = cmd.handler(ctx)
        except UsageError as exc:
            reply = f"⚠️ {h(exc)}\nUsage: <code>{h(cmd.usage)}</code>"
        except ConfigurationError as exc:
            reply = f"⚠️ {h(exc)}"
    markup = None
    if isinstance(reply, tuple):
        reply, markup = reply
    container.telegram.send_message(message.chat.id, reply, reply_markup=markup, reply_to_message_id=reply_to)


# --- Argument helpers ---------------------------------------------------------------------------


def _loader_arg(args: list[str], index: int = 0) -> int:
    if len(args) <= index:
        raise UsageError("Loader number is missing")
    return parse_loader_number(args[index])


def _int_arg(args: list[str], index: int, what: str) -> int:
    if len(args) <= index:
        raise UsageError(f"{what} is missing")
    token = args[index].lstrip("#")
    if not re.fullmatch(r"-?\d+", token):
        raise UsageError(f"{what} must be a number, got '{args[index]}'")
    return int(token)


def _year_month(args: list[str], start: int) -> tuple[int, int]:
    year = _int_arg(args, start, "Year")
    if len(args) <= start + 1:
        raise UsageError("Month is missing")
    month = parse_month(args[start + 1])
    if month is None:
        raise UsageError(f"Invalid month '{args[start + 1]}' (use 1-12 or a month name)")
    return year, month


# --- Everyone -------------------------------------------------------------------------------------


@command("start", "/start", "Show your Telegram ID and access", requires_user=False)
def cmd_start(ctx: CommandContext) -> str:
    tg_id = ctx.actor_id
    if ctx.user is None:
        return (
            "👋 Hello! This bot updates the loader spreadsheets from forwarded WhatsApp reports.\n\n"
            f"Your Telegram user ID is <code>{tg_id}</code>.\n"
            "You are not registered yet — ask an administrator to run:\n"
            f"<code>/grant_loader {tg_id} &lt;loader&gt;</code>"
        )
    with ctx.container.db.session() as session:
        user = UserRepository(session).get_by_telegram_id(tg_id)
        loaders = ", ".join(f"{l.loader_number:02d}" for l in user.loaders) or "none"
    role = "Administrator (all loaders)" if ctx.is_admin else f"Reporter · loaders: {loaders}"
    return (
        f"👋 Welcome, {h(ctx.user.display_name)}.\nID <code>{tg_id}</code> · {role}\n\n"
        "Forward a WhatsApp loader report here; you will get a summary to confirm before any sheet is changed.\n"
        "Send /help for commands."
    )


@command("help", "/help", "List commands", requires_user=False)
def cmd_help(ctx: CommandContext) -> str:
    lines = ["<b>Commands</b>"]
    for name, cmd in COMMANDS.items():
        if not cmd.admin_only:
            lines.append(f"<code>{h(cmd.usage)}</code> — {h(cmd.description)}")
    if ctx.is_admin:
        lines += ["", "<b>Administrator</b>"]
        for name, cmd in COMMANDS.items():
            if cmd.admin_only:
                lines.append(f"<code>{h(cmd.usage)}</code> — {h(cmd.description)}")
    return "\n".join(lines)


@command("card_format", "/card_format", "Short message for card trips, hour meter and diesel", requires_user=False)
def cmd_card_format(ctx: CommandContext) -> str:
    return CARD_FORMAT_HELP


@command("my_loaders", "/my_loaders", "Loaders you may report for")
def cmd_my_loaders(ctx: CommandContext) -> str:
    with ctx.container.db.session() as session:
        if ctx.is_admin:
            loaders = LoaderRepository(session).list_all()
            header = "As an administrator you may report for every active loader:"
        else:
            loaders = UserRepository(session).get_by_telegram_id(ctx.actor_id).loaders
            header = "Your loaders:"
        if not loaders:
            return "No loaders assigned yet. Ask an administrator."
        lines = [header] + [f"• {l.label}" + ("" if l.is_active else " (disabled)") for l in loaders]
    return "\n".join(lines)


@command("my_reports", "/my_reports", "Your recent reports and their results")
def cmd_my_reports(ctx: CommandContext) -> str:
    with ctx.container.db.session() as session:
        reports = ReportRepository(session).recent(limit=10, telegram_user_id=ctx.actor_id)
        if not reports:
            return "You have not submitted any reports yet."
        return "<b>Your recent reports</b>\n" + "\n".join(render_report_brief(r) for r in reports) + "\n\nDetails: /report &lt;id&gt;"


@command("report", "/report <id>", "Processing result of a report")
def cmd_report(ctx: CommandContext) -> str:
    report_id = _int_arg(ctx.args, 0, "Report id")
    with ctx.container.db.session() as session:
        report = ReportRepository(session).get(report_id)
        if report is None or (report.telegram_user_id != ctx.actor_id and not ctx.is_admin):
            return f"Report #{report_id} not found."
        return render_result(report)


# --- Loaders & worksheets (admin) ---------------------------------------------------------------


@command(
    "set_sheet",
    "/set_sheet [loader …] [month year] <spreadsheet URL>",
    "Register a spreadsheet for loaders from a month on (earlier months keep their file); "
    "without numbers, for every 'Loader NN' tab in it",
    admin_only=True,
)
def cmd_set_sheet(ctx: CommandContext) -> str:
    today = ctx.container.today()
    numbers, chosen_month, url = _set_sheet_args(ctx.args, today)
    spreadsheet_id = extract_spreadsheet_id(url)
    try:
        info, access_error = ctx.container.sheets.get_spreadsheet_info(spreadsheet_id), None
    except SheetsError as exc:
        info, access_error = None, exc
    tabs_by_loader = loader_tabs(info.worksheet_titles) if info else {}

    # Without loader numbers, register every loader that has a "Loader NN …" tab in this file.
    auto = not numbers
    if auto:
        if info is None:
            return (
                f"⚠️ Could not open the spreadsheet to look for loader tabs: {h(access_error.message)}\n"
                "Share it first, or name the loaders: <code>/set_sheet 1 5 11 &lt;URL&gt;</code>"
            )
        if not tabs_by_loader:
            return (
                "No tabs named like 'Loader 11 nov 2026' were found in this spreadsheet.\n"
                "Name the loaders instead: <code>/set_sheet 1 5 11 &lt;URL&gt;</code>"
            )
        numbers = sorted(tabs_by_loader)

    current = (today.year, today.month)
    outcomes: list[tuple[int, str, list[tuple[tuple[int, int], str | None]], list[str]]] = []
    kept_elsewhere: list[int] = []
    with ctx.container.db.session() as session:
        service = LoaderService(session)
        for number in numbers:
            existing = service.repo.get_by_number(number)
            start = chosen_month or _start_month(info, number, today, new=existing is None)
            if auto and existing is not None and existing.spreadsheet_id_for(*start) != spreadsheet_id:
                kept_elsewhere.append(number)  # never move a loader implicitly
                continue
            result = service.set_sheet(number, url, actor=ctx.actor_id, start=start)
            when = month_label(*start)
            if result.created:
                state = "registered" if start == current else f"registered (file for {when})"
            elif not result.changed:
                state = f"already uses this spreadsheet for {when}"
            else:
                state = f"uses this spreadsheet from {when} (earlier months keep their file)"
            files = [
                f"{months}: {'this file' if sid == spreadsheet_id else _file_link(file_url, sid)}"
                for months, sid, file_url in file_periods(result.loader)
            ]
            # the tab of the start month, and of this month too when it also lives in this file
            months = [start] + ([current] if start < current and result.loader.spreadsheet_id_for(*current) == spreadsheet_id else [])
            tabs = [(m, service.configured_worksheet(result.loader, *m)) for m in months]
            outcomes.append((number, state, tabs, files))
        unregistered_tabs = []
        for n in sorted(set(tabs_by_loader) - set(numbers)):
            loader = service.repo.get_by_number(n)
            if loader is None or not loader.uses_spreadsheet(spreadsheet_id):
                unregistered_tabs.append(n)

    if info is not None:
        tabs = ", ".join(f"'{h(t)}'" for t in info.worksheet_titles[:15])
        more = " …" if len(info.worksheet_titles) > 15 else ""
        lines = [f"🔗 Access OK: <b>{h(info.title)}</b>", f"Tabs: {tabs}{more}", ""]
    else:
        lines = [f"⚠️ Saved, but the spreadsheet is not accessible yet: {h(access_error.message)}", ""]
    for number, state, tabs, files in outcomes:
        notes = "".join(_month_tab_note(ctx, number, configured, info, month) for month, configured in tabs)
        lines.append(f"✅ {loader_label(number)} {state}{notes}")
        if len(files) > 1:
            lines.extend(f"   • {f}" for f in files)
    for number in kept_elsewhere:
        lines.append(
            f"↪️ {loader_label(number)} has a tab here but already uses another spreadsheet — not changed "
            f"(move it with <code>/set_sheet {number} &lt;URL&gt;</code>)"
        )
    if not auto and unregistered_tabs:
        labels = ", ".join(loader_label(n) for n in unregistered_tabs)
        lines.append(
            f"\nℹ️ This spreadsheet also has tabs for {labels}. Register them with "
            f"<code>/set_sheet {' '.join(str(n) for n in unregistered_tabs)} &lt;URL&gt;</code> "
            "(or <code>/set_sheet &lt;URL&gt;</code> for every loader tab)."
        )
    return "\n".join(lines)


_SET_SHEET_FILLER = frozenset({"from", "for", "link", "on", "onward", "onwards", "month", "sheet", "url"})
_MONTH_YEAR_RE = re.compile(r"(?P<m>[a-z]+|\d{1,2})[-/.]?(?P<y>\d{4})")
_YEAR_MONTH_RE = re.compile(r"(?P<y>\d{4})[-/.](?P<m>\d{1,2})")


def _set_sheet_args(args: list[str], today) -> tuple[list[int], tuple[int, int] | None, str]:
    """Loader numbers, an optional start month ("dec 2026", "december", "12-2026") and the URL.
    Angle brackets copied from an example ("<December link>") are ignored."""
    tokens = [t for t in (a.strip().strip("<>").strip() for a in args) if t]
    if not tokens or not tokens[-1].lower().startswith("http"):
        raise UsageError("Spreadsheet URL is missing — send the numbers, then the link, e.g. /set_sheet 1 5 8 11 https://docs.google.com/…")
    url, rest = tokens[-1], tokens[:-1]
    numbers: list[int] = []
    month = year = None
    for token in rest:
        low = token.lower().strip(",")
        if low in _SET_SHEET_FILLER:
            continue
        glued = _MONTH_YEAR_RE.fullmatch(low) or _YEAR_MONTH_RE.fullmatch(low)
        if glued and parse_month(glued["m"]):
            month, year = parse_month(glued["m"]), int(glued["y"])
        elif low.isalpha() and parse_month(low):
            month = parse_month(low)
        elif re.fullmatch(r"\d{4}", low):
            if month is None or year is not None:
                raise UsageError(f"Put the month name before the year, e.g. dec {low}")
            year = int(low)
        else:
            numbers.append(parse_loader_number(token))
    if month is None:
        return sorted(set(numbers)), None, url
    if year is None:  # the nearest such month: "jan" in December is next January
        year = min((today.year - 1, today.year, today.year + 1), key=lambda y: abs((y - today.year) * 12 + month - today.month))
    if not 2000 <= year <= 2100:
        raise UsageError(f"Invalid year {year}")
    return sorted(set(numbers)), (year, month), url


def _summary_month(args: list[str], today, *, example: str = "/summary operator nov 2026") -> tuple[int, int]:
    """"nov", "nov 2026", "2026 11", "11 2026" or nothing (this month). A month without a year is
    the latest such month up to now ("nov" in January is last November)."""
    month = year = None
    for token in (a.lower().strip(",") for a in args):
        glued = _MONTH_YEAR_RE.fullmatch(token) or _YEAR_MONTH_RE.fullmatch(token)
        if glued and parse_month(glued["m"]):
            month, year = parse_month(glued["m"]), int(glued["y"])
        elif re.fullmatch(r"\d{4}", token):
            year = int(token)
        elif parse_month(token):
            month = parse_month(token)
        else:
            raise UsageError(f"'{token}' is not a month — e.g. {example}")
    if month is None:
        if year is not None:
            raise UsageError(f"Which month? e.g. {example}")
        return today.year, today.month
    if year is None:
        year = today.year if month <= today.month else today.year - 1
    if not 2000 <= year <= 2100:
        raise UsageError(f"Invalid year {year}")
    return year, month


def _start_month(info, number: int, today, *, new: bool) -> tuple[int, int]:
    """The month a file starts at when none was named: this month, unless the file's tabs are all for
    later months (a file set up in advance). A loader registered now with an older file (its tabs all
    for earlier months) starts at the newest of them, so next month's file can follow it.
    A registered loader never moves earlier months to a new file unless the month is named: a copied
    file may still carry last month's tab names."""
    current = (today.year, today.month)
    months = tab_months(info.worksheet_titles, number) if info is not None else set()
    if not months or current in months:
        return current
    later = [m for m in months if m > current]
    if later:
        return min(later)
    return max(months) if new else current


def _file_link(url: str, spreadsheet_id: str) -> str:
    return f'<a href="{h(url)}">file …{h(spreadsheet_id[-6:])}</a>'


def _month_tab_note(ctx: CommandContext, number: int, configured: str | None, info, start: tuple[int, int]) -> str:
    """Which tab this loader's reports for the start month will use."""
    if info is None:
        return ""
    year, month = start
    try:
        resolution = resolve_worksheet(
            loader_number=number,
            year=year,
            month=month,
            configured_name=configured,
            available_titles=info.worksheet_titles,
            auto_detect=ctx.container.settings.worksheet_auto_detect,
        )
    except WorksheetResolutionError as exc:
        return f"\n   ⚠️ {h(exc.message)}"
    how = "auto-selected" if resolution.auto_detected else "mapped"
    return f" · {MONTH_NAMES[month]} tab: '{h(resolution.worksheet_name)}' ({how})"


@command("list_loaders", "/list_loaders", "All loaders and their configuration", admin_only=True)
def cmd_list_loaders(ctx: CommandContext) -> str:
    with ctx.container.db.session() as session:
        loaders = LoaderRepository(session).list_all()
        if not loaders:
            return "No loaders configured. Use /set_sheet &lt;loader&gt; &lt;URL&gt;."
        lines = ["<b>Loaders</b>"]
        for l in loaders:
            state = "✅ active" if l.is_active else "⛔ disabled"
            periods = file_periods(l)
            files = (
                f"sheet <code>{h(l.spreadsheet_id[:12])}…</code>"
                if len(periods) == 1
                else "files " + ", ".join(f"{months} {_file_link(url, sid)}" for months, sid, url in periods)
            )
            lines.append(
                f"• <b>{l.label}</b> · {state} · {files} · "
                f"{len(l.worksheets)} tab mapping(s) · {len(l.users)} user(s)"
            )
    return "\n".join(lines)


@command("loader_info", "/loader_info <loader>", "Details of one loader", admin_only=True)
def cmd_loader_info(ctx: CommandContext) -> str:
    number = _loader_arg(ctx.args)
    with ctx.container.db.session() as session:
        loader = LoaderService(session).require(number)
        mappings = LoaderRepository(session).list_worksheets(loader.id)
        periods = file_periods(loader)
        lines = [f"<b>{loader.label}</b> — {'✅ active' if loader.is_active else '⛔ disabled'}"]
        if len(periods) == 1:
            lines += [f"URL: {h(loader.spreadsheet_url)}", f"Spreadsheet ID: <code>{h(loader.spreadsheet_id)}</code>"]
        else:
            lines.append("Files:")
            lines += [f"• {months}: {_file_link(url, sid)}" for months, sid, url in periods]
        lines += [
            "Worksheets: "
            + (", ".join(f"{m.year}-{m.month:02d} → '{h(m.worksheet_name)}'" for m in mappings[:6]) or "none configured"),
            "Users: " + (", ".join(f"<code>{u.telegram_user_id}</code>" for u in loader.users) or "none (admins only)"),
        ]
    if ctx.container.sheets.service_account_email:
        lines.append(f"Share the sheet with: <code>{h(ctx.container.sheets.service_account_email)}</code>")
    return "\n".join(lines)


def _set_active(ctx: CommandContext, active: bool) -> str:
    number = _loader_arg(ctx.args)
    with ctx.container.db.session() as session:
        LoaderService(session).set_active(number, active, actor=ctx.actor_id)
    return f"{'✅' if active else '⛔'} {loader_label(number)} {'enabled' if active else 'disabled'}."


@command("disable_loader", "/disable_loader <loader>", "Stop accepting updates for a loader", admin_only=True)
def cmd_disable_loader(ctx: CommandContext) -> str:
    return _set_active(ctx, False)


@command("enable_loader", "/enable_loader <loader>", "Accept updates for a loader again", admin_only=True)
def cmd_enable_loader(ctx: CommandContext) -> str:
    return _set_active(ctx, True)


@command(
    "set_worksheet",
    '/set_worksheet <loader> <year> <month> "<tab name>"',
    "Map a month to a worksheet tab",
    admin_only=True,
)
def cmd_set_worksheet(ctx: CommandContext) -> str:
    number = _loader_arg(ctx.args)
    year, month = _year_month(ctx.args, 1)
    if len(ctx.args) < 4:
        raise UsageError("Worksheet (tab) name is missing")
    name = " ".join(ctx.args[3:])
    with ctx.container.db.session() as session:
        mapping, previous = LoaderService(session).set_worksheet(number, year, month, name, actor=ctx.actor_id)
        spreadsheet_id = mapping.loader.spreadsheet_id_for(year, month)
    lines = [f"✅ {loader_label(number)} · {MONTH_NAMES[month]} {year} → '{h(name)}'"]
    if previous and previous != name:
        lines.append(f"(was '{h(previous)}')")
    try:
        titles = ctx.container.sheets.get_spreadsheet_info(spreadsheet_id).worksheet_titles
        if name not in titles:
            lines.append(
                "⚠️ No tab with exactly this name exists yet. Updates for this month will fail until it does.\n"
                "Existing tabs: " + ", ".join(f"'{h(t)}'" for t in titles[:20])
            )
    except SheetsError as exc:
        lines.append(f"⚠️ Could not verify the tab: {h(exc.message)}")
    return "\n".join(lines)


@command("remove_worksheet", "/remove_worksheet <loader> <year> <month>", "Remove a month→tab mapping", admin_only=True)
def cmd_remove_worksheet(ctx: CommandContext) -> str:
    number = _loader_arg(ctx.args)
    year, month = _year_month(ctx.args, 1)
    with ctx.container.db.session() as session:
        removed = LoaderService(session).remove_worksheet(number, year, month, actor=ctx.actor_id)
    if not removed:
        return f"No mapping for {loader_label(number)} {MONTH_NAMES[month]} {year}."
    return f"🗑 Removed mapping for {loader_label(number)} {MONTH_NAMES[month]} {year}."


@command("list_worksheets", "/list_worksheets <loader>", "Month→tab mappings of a loader", admin_only=True)
def cmd_list_worksheets(ctx: CommandContext) -> str:
    number = _loader_arg(ctx.args)
    with ctx.container.db.session() as session:
        loader = LoaderService(session).require(number)
        mappings = LoaderRepository(session).list_worksheets(loader.id)
        if not mappings:
            auto = "on" if ctx.container.settings.worksheet_auto_detect else "off"
            return f"No worksheet mappings for {loader.label} (auto-detection is {auto})."
        lines = [f"<b>{loader.label} worksheets</b>"] + [
            f"• {MONTH_NAMES[m.month]} {m.year} → '{h(m.worksheet_name)}'" + ("" if m.is_active else " (inactive)")
            for m in mappings
        ]
    return "\n".join(lines)


@command("check_sheet", "/check_sheet <loader> [year month]", "Check worksheet, headers and date rows", admin_only=True)
def cmd_check_sheet(ctx: CommandContext) -> str:
    number = _loader_arg(ctx.args)
    today = ctx.container.today()
    year, month = _year_month(ctx.args, 1) if len(ctx.args) >= 3 else (today.year, today.month)
    settings = ctx.container.settings
    with ctx.container.db.session() as session:
        service = LoaderService(session)
        loader = service.require(number)
        spreadsheet_id = loader.spreadsheet_id_for(year, month)
        configured = service.configured_worksheet(loader, year, month)
    sheets = ctx.container.sheets
    lines = [f"🔎 <b>{loader_label(number)}</b> · {MONTH_NAMES[month]} {year}"]
    try:
        info = sheets.get_spreadsheet_info(spreadsheet_id)
        lines.append(f"Spreadsheet: <b>{h(info.title)}</b>")
        resolution = resolve_worksheet(
            loader_number=number,
            year=year,
            month=month,
            configured_name=configured,
            available_titles=info.worksheet_titles,
            auto_detect=settings.worksheet_auto_detect,
        )
        how = "auto-detected" if resolution.auto_detected else "configured"
        shared = " — month tab shared by loaders" if resolution.shared else ""
        lines.append(f"Worksheet: '{h(resolution.worksheet_name)}' ({how}{shared})")
        tab = sheets.read_grid(spreadsheet_id, resolution.worksheet_name)
        grid, layout, table = locate_table(
            tab,
            number,
            settings.sheet_column_map,
            detection=settings.sheet_header_detection,
            strict=settings.sheet_header_strict,
            scan_rows=settings.sheet_header_scan_rows,
            require_title=resolution.shared,
        )
    except (SheetsError, WorksheetResolutionError, SheetLayoutError) as exc:
        lines.append(f"❌ {h(exc.message)}")
        return "\n".join(lines)
    tables, ignored = find_report_tables(tab, settings.sheet_column_map, scan_rows=settings.sheet_header_scan_rows)
    if len(tables) > 1 and table is not None:
        lines.append(f"Table: {h(table.describe())} (1 of {len(tables)} tables in this tab)")
    elif ignored and table is not None:
        lines.append(f"Table: {h(table.describe())}")
    if ignored:
        lines.append("Ignored (not a shift table): " + "; ".join(h(t.describe()) for t in ignored))
    lines.append(f"Header row(s): {', '.join(map(str, layout.header_rows))} · data from row {layout.data_start_row}")
    lines.append(
        "Columns: " + ", ".join(f"{c.value}={column_letter(layout.columns[c])}" for c in Col if c in layout.columns)
    )
    if layout.deviations:
        lines.append("⚠️ Differs from the configured mapping: " + "; ".join(layout.deviations))
    rows = date_rows_summary(grid, layout)
    if rows:
        lines.append(
            f"Date rows: {len(rows)} (row {rows[0][0]} = {fmt_date(rows[0][1])} … row {rows[-1][0]} = {fmt_date(rows[-1][1])})"
        )
        outside = [d for _, d in rows if (d.year, d.month) != (year, month)]
        if outside:
            lines.append(f"⚠️ {len(outside)} date row(s) are outside {MONTH_NAMES[month]} {year}")
    else:
        lines.append("⚠️ No date rows found below the header")
    lines.append(_operator_table_line(ctx, number, spreadsheet_id, info, tab, year, month))
    return "\n".join(lines)


def _operator_table_line(ctx: CommandContext, number: int, spreadsheet_id: str, info, main_grid, year: int, month: int) -> str:
    """Where operator codes from card messages will be written (the loader's tab or an operator tab)."""
    settings = ctx.container.settings
    try:
        tabs = operator_tabs(info.worksheet_titles, loader_number=number, year=year, month=month)
        grids = [main_grid] + [ctx.container.sheets.read_grid(spreadsheet_id, t) for t in tabs if t != main_grid.title]
    except SheetsError as exc:
        return f"⚠️ Operator table: could not read the operator tab ({h(exc.message)})"
    found = []
    for grid in grids:
        try:
            found.append(locate_block(grid, number, "operator", settings.sheet_column_map, scan_rows=settings.sheet_header_scan_rows))
        except SheetLayoutError:
            continue
    if not found:
        return "Operator table: none (only needed for operator codes in card messages)"
    if len(found) > 1:
        return "⚠️ Operator table: more than one — " + "; ".join(f"'{h(b.grid.title)}' {h(b.region.describe())}" for b in found)
    block = found[0]
    shifts = ", ".join(column_letter(block.columns[f"op{n}"]) for n in (1, 2, 3))
    return f"Operator table: {h(block.region.describe())} in '{h(block.grid.title)}' · shifts → {shifts}"


# --- Users & access (admin) -----------------------------------------------------------------


def _loader_numbers(args: list[str], start: int) -> list[int]:
    if len(args) <= start:
        raise UsageError("Loader number is missing")
    return [parse_loader_number(a) for a in args[start:]]


@command("grant_loader", "/grant_loader <user_id> <loader> [loader…]", "Allow a user to report for loaders", admin_only=True)
def cmd_grant_loader(ctx: CommandContext) -> str:
    target = _int_arg(ctx.args, 0, "User id")
    numbers = _loader_numbers(ctx.args, 1)
    with ctx.container.db.session() as session:
        users = UserRepository(session)
        service = LoaderService(session)
        loaders = [service.require(n) for n in numbers]
        user, created = users.get_or_create(target)
        if not user.is_active:
            user.is_active = True
        granted = [l.label for l in loaders if users.grant_loader(user, l, ctx.actor_id)]
        audit(session, "loader_granted", actor=ctx.actor_id, entity_type="user", entity_id=target, loaders=numbers)
    new = " (new user)" if created else ""
    if not granted:
        return f"User <code>{target}</code> already had access to {', '.join(loader_label(n) for n in numbers)}."
    return f"✅ User <code>{target}</code>{new} may now report for: {', '.join(granted)}."


@command("revoke_loader", "/revoke_loader <user_id> <loader> [loader…]", "Remove a user's access to loaders", admin_only=True)
def cmd_revoke_loader(ctx: CommandContext) -> str:
    target = _int_arg(ctx.args, 0, "User id")
    numbers = _loader_numbers(ctx.args, 1)
    with ctx.container.db.session() as session:
        users = UserRepository(session)
        user = users.get_by_telegram_id(target)
        if user is None:
            return f"User <code>{target}</code> is not registered."
        service = LoaderService(session)
        revoked = [service.require(n).label for n in numbers if users.revoke_loader(user, service.require(n))]
        audit(session, "loader_revoked", actor=ctx.actor_id, entity_type="user", entity_id=target, loaders=numbers)
    if not revoked:
        return f"User <code>{target}</code> had no access to those loaders."
    return f"🗑 Revoked {', '.join(revoked)} from user <code>{target}</code>."


@command("users", "/users", "Registered users and their loaders", admin_only=True)
def cmd_users(ctx: CommandContext) -> str:
    with ctx.container.db.session() as session:
        users = UserRepository(session).list_all()
        lines = ["<b>Users</b>"]
        for u in users:
            loaders = "all" if u.role == UserRole.ADMIN else (", ".join(f"{l.loader_number:02d}" for l in u.loaders) or "none")
            state = "" if u.is_active else " · ⛔ disabled"
            lines.append(f"• <code>{u.telegram_user_id}</code> {h(u.display_name)} · {u.role.value} · loaders: {loaders}{state}")
    return "\n".join(lines)


def _set_user_active(ctx: CommandContext, active: bool) -> str:
    target = _int_arg(ctx.args, 0, "User id")
    if not active and target in ctx.container.settings.admin_ids:
        return "⛔ Administrators from ADMIN_TELEGRAM_IDS cannot be disabled from Telegram."
    with ctx.container.db.session() as session:
        user = UserRepository(session).get_by_telegram_id(target)
        if user is None:
            return f"User <code>{target}</code> is not registered."
        user.is_active = active
        audit(session, "user_enabled" if active else "user_disabled", actor=ctx.actor_id, entity_type="user", entity_id=target)
    return f"{'✅ Enabled' if active else '⛔ Disabled'} user <code>{target}</code>."


@command("disable_user", "/disable_user <user_id>", "Block a user completely", admin_only=True)
def cmd_disable_user(ctx: CommandContext) -> str:
    return _set_user_active(ctx, False)


@command("enable_user", "/enable_user <user_id>", "Unblock a user", admin_only=True)
def cmd_enable_user(ctx: CommandContext) -> str:
    return _set_user_active(ctx, True)


# --- Groups (admin) -------------------------------------------------------------------------------


def _chat_arg(ctx: CommandContext) -> tuple[int, str | None]:
    if ctx.args:
        return _int_arg(ctx.args, 0, "Chat id"), None
    if ctx.message.chat.is_group:
        return ctx.message.chat.id, ctx.message.chat.title
    raise UsageError("Run this inside the group, or pass the group's chat id")


@command("trust_group", "/trust_group [chat_id]", "Accept reports from a group chat", admin_only=True)
def cmd_trust_group(ctx: CommandContext) -> str:
    chat_id, title = _chat_arg(ctx)
    with ctx.container.db.session() as session:
        repo = TrustedChatRepository(session)
        chat = repo.get(chat_id)
        if chat is None:
            session.add(TrustedChat(chat_id=chat_id, title=title, is_active=True, added_by=ctx.actor_id))
        else:
            chat.is_active = True
            chat.title = title or chat.title
        audit(session, "group_trusted", actor=ctx.actor_id, entity_type="chat", entity_id=chat_id)
    note = "" if ctx.container.settings.allow_group_submissions else (
        "\n⚠️ ALLOW_GROUP_SUBMISSIONS is off, so group reports are still ignored until it is enabled."
    )
    return f"✅ Group <code>{chat_id}</code> is trusted. Members still need loader access.{note}"


@command("untrust_group", "/untrust_group [chat_id]", "Stop accepting reports from a group", admin_only=True)
def cmd_untrust_group(ctx: CommandContext) -> str:
    chat_id, _ = _chat_arg(ctx)
    with ctx.container.db.session() as session:
        chat = TrustedChatRepository(session).get(chat_id)
        if chat is None or not chat.is_active:
            return f"Group <code>{chat_id}</code> was not trusted."
        chat.is_active = False
        audit(session, "group_untrusted", actor=ctx.actor_id, entity_type="chat", entity_id=chat_id)
    return f"🗑 Group <code>{chat_id}</code> is no longer trusted."


@command("list_groups", "/list_groups", "Trusted group chats", admin_only=True)
def cmd_list_groups(ctx: CommandContext) -> str:
    with ctx.container.db.session() as session:
        chats = [c for c in TrustedChatRepository(session).list_all() if c.is_active]
        if not chats:
            return "No trusted groups."
        return "<b>Trusted groups</b>\n" + "\n".join(f"• <code>{c.chat_id}</code> {h(c.title or '')}" for c in chats)


# --- Month summary for the boss ------------------------------------------------------------------


_OPERATOR_WORDS = frozenset({"operator", "operators", "operater", "operaters", "op", "ops", "opr", "oprator"})


@command("summary", "/summary [loader …] [month] · /summary operator [month]", "Month summary with a 'send on WhatsApp' button")
def cmd_summary(ctx: CommandContext):
    if ctx.args and ctx.args[0].lower() in _OPERATOR_WORDS:
        if not ctx.is_admin:
            return "⛔ The operator summary shows salaries, so only administrators can ask for it."
        return cmd_operator_summary(replace(ctx, args=ctx.args[1:]))
    numbers, rest = [], list(ctx.args)
    while rest and re.fullmatch(r"\d{1,3}", rest[0]):
        numbers.append(parse_loader_number(rest.pop(0)))
    today = ctx.container.today()
    year, month = _summary_month(rest, today, example="/summary 11 nov 2026")
    with ctx.container.db.session() as session:
        if ctx.is_admin:
            allowed = [l.loader_number for l in LoaderRepository(session).list_all() if l.is_active]
        else:
            allowed = [l.loader_number for l in UserRepository(session).get_by_telegram_id(ctx.actor_id).loaders if l.is_active]
        chosen = summary_loaders(session)
    # loaders named in the command; otherwise the ones the boss summary covers (/summary_loaders)
    loaders = [n for n in numbers if n in allowed] if numbers else [n for n in allowed if chosen is None or n in chosen]
    if not loaders:
        return "No loaders to summarise." + (" (You have no access to those loaders.)" if numbers else "")
    try:
        built = summary_message(ctx.container, loaders, year, month)
    except SheetsError as exc:
        return f"⚠️ {h(exc.message)}"
    return built or "Nothing to summarise yet."


def _phone_and_rest(args: list[str]) -> tuple[str, list[str]]:
    """A number may be typed with spaces ("+91 98765 43210"); the words after it are the name."""
    count = 0
    while count < len(args) and re.fullmatch(r"\+?[\d()\-]+", args[count]):
        count += 1
    if count == 0:
        raise UsageError("WhatsApp number is missing")
    raw = " ".join(args[:count])
    phone = normalize_phone(raw)
    if phone is None:
        raise UsageError(f"'{raw}' is not a phone number (e.g. 9876543210 or +91 98765 43210)")
    return phone, args[count:]


@command("summary_loaders", "/summary_loaders [loader …|all]", "Which loaders the boss summary covers", admin_only=True)
def cmd_summary_loaders(ctx: CommandContext) -> str:
    with ctx.container.db.session() as session:
        if ctx.args:
            if [a.lower() for a in ctx.args] == ["all"]:
                SettingRepository(session).set(SUMMARY_LOADERS, None, actor=ctx.actor_id)
            else:
                numbers = sorted({parse_loader_number(a) for a in ctx.args})
                known = {l.loader_number for l in LoaderRepository(session).list_all()}
                unknown = [n for n in numbers if n not in known]
                if unknown:
                    raise UsageError("Not registered: " + ", ".join(f"Loader {n:02d}" for n in unknown))
                SettingRepository(session).set(SUMMARY_LOADERS, ",".join(map(str, numbers)), actor=ctx.actor_id)
            audit(session, "summary_loaders_set", actor=ctx.actor_id, value=" ".join(ctx.args))
        chosen = summary_loaders(session)
    if chosen is None:
        return "The boss summary covers <b>every loader</b>. Limit it: <code>/summary_loaders 11</code>"
    names = ", ".join(f"Loader {n:02d}" for n in sorted(chosen))
    return f"The boss summary covers only <b>{names}</b>. Other loaders' updates send no summary. All again: <code>/summary_loaders all</code>"


@command("operator_summary", "/operator_summary [month year]", "Each operator's shifts, trips and salary for the month", admin_only=True)
def cmd_operator_summary(ctx: CommandContext):
    today = ctx.container.today()
    year, month = _summary_month(ctx.args, today)
    try:
        return operator_summary_message(ctx.container, year, month)
    except SheetsError as exc:
        return f"⚠️ {h(exc.message)}"


@command("summary_auto", "/summary_auto [on|off]", "Send the month summary after every update, or only on /summary", admin_only=True)
def cmd_summary_auto(ctx: CommandContext) -> str:
    with ctx.container.db.session() as session:
        if ctx.args:
            choice = ctx.args[0].lower()
            if choice not in ("on", "off"):
                raise UsageError("Write on or off")
            SettingRepository(session).set(SUMMARY_AUTO, choice, actor=ctx.actor_id)
            audit(session, "summary_auto_set", actor=ctx.actor_id, value=choice)
        on = summary_auto(session, ctx.container)
    if on:
        return "🔔 A month summary is sent after <b>every update</b>. Only on request: <code>/summary_auto off</code>"
    return "🔕 The month summary is sent <b>only when you ask</b>: <code>/summary</code>. After every update: <code>/summary_auto on</code>"


@command("boss_add", "/boss_add <WhatsApp number> [name]", "Add a WhatsApp number for the summary button", admin_only=True)
def cmd_boss_add(ctx: CommandContext) -> str:
    phone, rest = _phone_and_rest(ctx.args)
    name = " ".join(rest).strip() or None
    with ctx.container.db.session() as session:
        repo = SummaryRecipientRepository(session)
        recipient = repo.get(phone)
        if recipient is None:
            session.add(SummaryRecipient(phone=phone, name=name, added_by=ctx.actor_id))
        elif name:
            recipient.name = name
        audit(session, "summary_recipient_added", actor=ctx.actor_id, entity_type="summary_recipient", entity_id=phone)
    return f"✅ The month summary will offer a button to send it to {h(name or '')} <code>+{phone}</code> on WhatsApp."


@command("boss_remove", "/boss_remove <WhatsApp number>", "Remove a summary WhatsApp number", admin_only=True)
def cmd_boss_remove(ctx: CommandContext) -> str:
    phone, _ = _phone_and_rest(ctx.args)
    with ctx.container.db.session() as session:
        recipient = SummaryRecipientRepository(session).get(phone)
        if recipient is None:
            return f"<code>+{phone}</code> is not in the list."
        session.delete(recipient)
        audit(session, "summary_recipient_removed", actor=ctx.actor_id, entity_type="summary_recipient", entity_id=phone)
    return f"✅ Removed <code>+{phone}</code>."


@command("boss_list", "/boss_list", "WhatsApp numbers for the summary button", admin_only=True)
def cmd_boss_list(ctx: CommandContext) -> str:
    with ctx.container.db.session() as session:
        recipients = SummaryRecipientRepository(session).list_all()
        if not recipients:
            return "No WhatsApp numbers yet — the summary gets a plain 'Share on WhatsApp' button. Add one: /boss_add &lt;number&gt; &lt;name&gt;"
        auto = "on" if summary_auto(session, ctx.container) else "off, only on /summary"
        chosen = summary_loaders(session)
        covers = "every loader" if chosen is None else ", ".join(f"Loader {n:02d}" for n in sorted(chosen))
        return (
            "<b>Summary goes to</b>\n"
            + "\n".join(f"• {h(r.name or '')} <code>+{r.phone}</code>" for r in recipients)
            + f"\n\nCovers: {covers} (/summary_loaders)\nSent after every sheet update: {auto} (/summary_auto)"
        )


# --- Operators ------------------------------------------------------------------------------------


def _raw_args(ctx: CommandContext) -> str:
    """The text after the command, line breaks kept (names may come one per line)."""
    return re.sub(r"^/\S+[ \t]*", "", (ctx.message.content or "").strip(), count=1)


@command(
    "operator_add",
    "/operator_add <name> [CODE], <name> …",
    "Add operators; the code is the first two letters (SO for Sohel, SA1/SA2 when two match)",
    admin_only=True,
)
def cmd_operator_add(ctx: CommandContext) -> str:
    parts = [p.strip() for p in re.split(r"[,\n;]+", _raw_args(ctx)) if p.strip()]
    if not parts:
        raise UsageError("Operator name is missing")
    lines: list[str] = []
    with ctx.container.db.session() as session:
        service = OperatorService(session)
        for part in parts:
            words = part.split()
            code = words.pop() if len(words) > 1 and words[-1].isupper() and is_code(words[-1]) else None
            try:
                added = service.add(" ".join(words), code=code, actor=ctx.actor_id)
            except OperatorError as exc:
                lines.append(f"⚠️ {h(exc)}")
                continue
            lines.append(f"✅ <b>{h(added.operator.code)}</b> = {h(added.operator.name)}")
            lines += [
                f"   ↪️ {h(op.name)} is now <b>{h(op.code)}</b> (was {h(old)}) — two names start with {h(old)}"
                for op, old in added.renumbered
            ]
    lines.append("\nWrite the code at the end of the shift's line: <code>T1 52 O1 4805.7 C1 4811.7 SO</code>")
    return "\n".join(lines)


@command("operator_remove", "/operator_remove <code or name>", "Remove an operator", admin_only=True)
def cmd_operator_remove(ctx: CommandContext) -> str:
    if not ctx.args:
        raise UsageError("Operator code or name is missing")
    with ctx.container.db.session() as session:
        op = OperatorService(session).remove(" ".join(ctx.args), actor=ctx.actor_id)
        if op is None:
            return f"No operator '{h(' '.join(ctx.args))}'. Send /operators for the list."
        return f"🗑 Removed {h(op.code)} = {h(op.name)}. Names already in the sheet stay."


@command("operators", "/operators", "Operator codes for card messages")
def cmd_operators(ctx: CommandContext) -> str:
    with ctx.container.db.session() as session:
        operators = OperatorService(session).list_all()
        if not operators:
            return "No operators yet. Admin: <code>/operator_add Sohel, Guddu, Bindesh</code>"
        lines = ["<b>Operators</b> (code = name)"] + [f"• <b>{h(op.code)}</b> = {h(op.name)}" for op in operators]
    lines.append("\nIn a card message: <code>T1 52 O1 4805.7 C1 4811.7 SO</code>")
    return "\n".join(lines)


# --- History, retries, corrections (admin) --------------------------------------------------------


@command("history", "/history [count]", "Recent reports from everyone", admin_only=True)
def cmd_history(ctx: CommandContext) -> str:
    limit = min(max(_int_arg(ctx.args, 0, "Count"), 1), 50) if ctx.args else 15
    with ctx.container.db.session() as session:
        reports = ReportRepository(session).recent(limit=limit)
        if not reports:
            return "No reports yet."
        return "<b>Recent reports</b>\n" + "\n".join(render_report_brief(r) for r in reports)


@command("retry_report", "/retry_report <id>", "Retry loaders that failed to update", admin_only=True)
def cmd_retry_report(ctx: CommandContext) -> str:
    report_id = _int_arg(ctx.args, 0, "Report id")
    with ctx.container.db.session() as session:
        repo = ReportRepository(session)
        report = repo.get(report_id)
        if report is None:
            return f"Report #{report_id} not found."
        failed = [r for r in report.records if r.processing_status == RecordStatus.FAILED]
        if not failed:
            return f"Report #{report_id} has no failed loaders to retry (conflicts and blocked loaders need a new report)."
        ids = []
        for record in failed:
            if repo.transition_record(record.id, [RecordStatus.FAILED], RecordStatus.QUEUED, error_code=None, error_message=None):
                ids.append(record.id)
        report.status = ReportStatus.CONFIRMED
        report.completed_at = None
        enqueue(
            session,
            JobType.APPLY_REPORT,
            {"report_id": report_id, "record_ids": ids, "reason": "retry requested by an administrator"},
            max_attempts=ctx.container.settings.job_max_attempts,
        )
        audit(session, "report_retry", actor=ctx.actor_id, entity_type="report", entity_id=report_id, records=ids)
        labels = ", ".join(loader_label(r.loader_number) for r in failed)
    ctx.container.wake_worker()
    return f"🔁 Retrying {labels} for report #{report_id}. The result will be posted in the original chat."


@command("approve_correction", "/approve_correction <record_id>", "Approve a pending correction", admin_only=True)
def cmd_approve_correction(ctx: CommandContext) -> str:
    return h(approve_correction(ctx.container, ctx.user, _int_arg(ctx.args, 0, "Record id"))[1])


@command("reject_correction", "/reject_correction <record_id>", "Reject a pending correction", admin_only=True)
def cmd_reject_correction(ctx: CommandContext) -> str:
    return h(reject_correction(ctx.container, ctx.user, _int_arg(ctx.args, 0, "Record id"))[1])
