"""Summaries for the boss, built from the sheet, with a button that opens WhatsApp with the summary
typed (one tap, then Send): the month summary (on /summary, or after every update when an admin
turns that on with /summary_auto on) and the operator summary (/operator_summary)."""

from __future__ import annotations

import logging
from datetime import date

from sqlalchemy.orm import Session

from app.bot.formatting import h
from app.container import AppContainer
from app.database.repositories import SettingRepository, SummaryRecipientRepository
from app.schemas.report import SHIFT_LABELS
from app.services.google_sheets_service import SheetsError
from app.services.retry import backoff_delay
from app.services.operator_summary import render_operator_summary
from app.services.summary_service import render_summary, whatsapp_link
from app.worker.job_queue import ClaimedJob, JobType, RetryJob, enqueue

log = logging.getLogger(__name__)


SUMMARY_LOADERS = "summary_loaders"  # app setting: comma-separated loader numbers; unset = every loader
SUMMARY_AUTO = "summary_auto"  # app setting: "on" / "off"; unset = SUMMARY_AFTER_UPDATE (off)


def summary_auto(session: Session, container: AppContainer) -> bool:
    """Whether a summary follows every update (otherwise only /summary sends one)."""
    value = SettingRepository(session).get(SUMMARY_AUTO)
    return container.settings.summary_after_update if value is None else value == "on"


def summary_loaders(session: Session) -> set[int] | None:
    """The loaders the boss summary covers (None: all of them)."""
    value = SettingRepository(session).get(SUMMARY_LOADERS)
    return None if not value else {int(n) for n in value.split(",")}


def summary_message(container: AppContainer, loaders: list[int], year: int, month: int, *, note: str | None = None):
    """(Telegram text, reply markup), or None when no loader could be summarised.
    Raises SheetsError when Google Sheets is temporarily unavailable."""
    summaries = container.summaries.build(loaders, year, month)
    if not summaries:
        return None
    text = render_summary(summaries, note=note)
    buttons, hint = whatsapp_buttons(container, text)
    body = f"📊 <b>Month summary</b> — tap the button, then Send in WhatsApp.\n\n{h(text)}{hint}"
    return body, {"inline_keyboard": buttons}


def operator_summary_message(container: AppContainer, year: int, month: int):
    """(Telegram text, reply markup) for the operator summary. Raises SheetsError when Google
    Sheets is temporarily unavailable."""
    text = render_operator_summary(container.operator_summaries.build(year, month))
    buttons, hint = whatsapp_buttons(container, text)
    body = f"👷 <b>Operator summary</b> — tap the button, then Send in WhatsApp.\n\n{h(text)}{hint}"
    return body, {"inline_keyboard": buttons}


def whatsapp_buttons(container: AppContainer, text: str) -> tuple[list[list[dict]], str]:
    """A "send on WhatsApp" button per /boss_add number (or one to pick the chat), and a hint."""
    with container.db.session() as session:
        recipients = [(r.name, r.phone) for r in SummaryRecipientRepository(session).list_all()]
    if recipients:
        return [[{"text": f"📲 Send to {name or '+' + phone} on WhatsApp", "url": whatsapp_link(text, phone)}] for name, phone in recipients], ""
    hint = "\n\n<i>Admin: /boss_add &lt;WhatsApp number&gt; &lt;name&gt; to open the boss's chat directly.</i>"
    return [[{"text": "📲 Share on WhatsApp", "url": whatsapp_link(text)}]], hint


def queue_summary(
    session: Session,
    container: AppContainer,
    *,
    chat_id: int,
    reply_to: int | None,
    loaders: list[int],
    day: date,
    note: str,
) -> None:
    if not summary_auto(session, container):
        return
    chosen = summary_loaders(session)
    if chosen is not None:
        if not chosen & set(loaders):
            return  # the update was for loaders the boss summary does not cover
        loaders = sorted(chosen)  # the boss gets all chosen loaders together (e.g. 08 and 11)
    enqueue(
        session,
        JobType.SEND_SUMMARY,
        {"chat_id": chat_id, "reply_to": reply_to, "loaders": loaders, "year": day.year, "month": day.month, "note": note},
        max_attempts=container.settings.job_max_attempts,
    )


def report_note(day: date, shift: int) -> str:
    return f"Updated: {day:%d-%m} {SHIFT_LABELS[shift]}"


def send_summary_job(container: AppContainer, job: ClaimedJob) -> None:
    p = job.payload
    try:
        built = summary_message(container, list(p["loaders"]), int(p["year"]), int(p["month"]), note=p.get("note"))
    except SheetsError as exc:
        if not job.is_last_attempt:
            base = container.settings.job_retry_base_seconds
            raise RetryJob(exc.message, delay_seconds=base * (2 ** (job.attempts - 1)) + backoff_delay(1, base=base))
        container.telegram.send_message(p["chat_id"], f"⚠️ Could not read the sheet for the month summary: {h(exc.message)}")
        return
    if built is None:
        return
    text, markup = built
    container.telegram.send_message(p["chat_id"], text, reply_markup=markup, reply_to_message_id=p.get("reply_to"))
    log.info("month summary sent", extra={"chat_id": p["chat_id"], "loaders": p["loaders"]})
