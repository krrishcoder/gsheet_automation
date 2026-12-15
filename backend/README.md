# Loader Report Bot

Forward a WhatsApp **LOADER REPORT** to a Telegram bot; it extracts every loader's trips and
quantity, shows a summary to confirm, then writes each loader's figures into **that loader's own
Google Spreadsheet**, in the right **monthly tab**, on the row for the **report date**, in the
columns for the **shift** — and recalculates the shift average and day totals.

```
Telegram ──POST /telegram/webhook──▶ FastAPI ──(1 transaction)──▶ telegram_updates + jobs ──▶ 200 OK
                                                                         │
                         background worker (DB-backed queue, survives restarts)
                                                                         ▼
     parse ─▶ validate ─▶ preview every loader against its sheet ─▶ summary + [Confirm] [Cancel]
                                                                         │ Confirm
                                                                         ▼
     per loader: lock tab ─▶ re-read row ─▶ conflict check ─▶ save intent ─▶ write cells ─▶ record result
                                                                         ▼
                                              result message (per-loader success / failure)
```

---

## 1. Assumptions to confirm

The implementation makes these choices. Each is either configurable or easy to change — please
confirm or correct them before go-live.

| # | Assumption | Where to change |
|---|---|---|
| 1 | The sheets look like the screenshots (headers *Date, HSD Fuel (L), 1st/2nd/3rd Shift × Trips/Weight (MT)/Avg (MT), Day Total Weight/Trips*), either as one header row or a merged "1st Shift" group row above "Trips / Weight / Avg". Columns are located **by header text**, not by fixed letters. Run `/check_sheet <loader>` on each real sheet to confirm detection. | `SHEET_HEADER_*`, `SHEET_COLUMN_MAP` |
| 2 | Avg (F/I/L) and Day Total (M/N) cells: if they already contain **formulas**, the bot leaves the formulas alone and only writes Trips/Weight. If they hold plain values, the bot writes the computed values. **Confirmed 2026-11-09:** the live sheets use formulas in C, F, I, L, M and N. | automatic |
| 3 | "Total Trip"/"Total Qty" in the report cover **all equipment in the message (loaders + PC)**. A mismatch is shown as a warning and never changes loader values. | `validation_service.py` |
| 4 | Dates are **day-first** (06/11/2026 = 6 Nov). Date cells in the sheet are real dates (serial numbers) or DD-MM-YYYY text. | — |
| 5 | Shifts are 1st/2nd/3rd (also *first*, *II*, *2nd.shipt*, *Shift 3*…). Names like *A/B/C*, *General*, *Night* are rejected rather than guessed. | `report_parser.py` |
| 6 | Weight is written with 3 decimals, the average rounded half-up to 2 decimals (696.380 / 21 = 33.16). | `WEIGHT_DECIMALS`, `AVERAGE_DECIMALS` |
| 7 | A partially Nil entry (e.g. `Trip:- 21 Qty:- Nil`) writes only the reported value; the other cell keeps whatever the sheet has. A fully Nil entry writes nothing. | — |
| 8 | Administrators may submit for every loader; users only for loaders granted to them. | `authorization_service.py` |
| 9 | Re-submitting data for a date+shift that already has values is a **correction**: the summary shows *old → new* and Confirm replaces (never adds). Alternatives: reject, or require admin approval. | `CORRECTION_POLICY` |
| 10 | When no explicit month→tab mapping exists, a tab is auto-selected only if **exactly one** tab title contains the loader number, the month and the year (e.g. `Loader 11 nov 2026`, `Oct loader 08 2026`). Tabs like `Sept 2026` or `Loader 12` need `/set_worksheet`. The chosen tab is always shown before confirmation. | `WORKSHEET_AUTO_DETECT` |
| 11 | Worksheets are **never created** by the bot. A month tab without a loader number (`Nov 2026`) may hold one table per loader; each table must be titled "Loader NN …". A missing tab or date row is reported as an error. | — |
| 12 | Reports from group chats are off by default (`ALLOW_GROUP_SUBMISSIONS`); when enabled, only groups trusted with `/trust_group` count, and every sender still needs per-loader access. | `ALLOW_GROUP_SUBMISSIONS` |

---

## 2. What happens to a report

Example input (formatting may vary — extra spaces, `*bold*`, `:-`, `–` dashes, different case):

```
*LOADER REPORT - CHP*
*DATE*:- 06/11/2026
*SHIFT*:- 1st Shift
*LOADER - 01*
Trip:- 42 Qty:-1340.840
*LOADER - 11*
Trip:- 21 Qty:-696.380
*PC - 15*
Trip:- Nil Qty:- Nil
*Total Trip*:-63
*Total Qty*:-2037.220
```

1. **Parse** (`services/report_parser.py`, regular expressions, no LLM): date → `2026-11-06`,
   shift → `1`, one entry per `LOADER - NN`. `PC - NN` is kept as *other equipment* and never routed
   to a loader sheet. `Nil` = unavailable (not zero); `0` = a real zero. Unreadable numbers
   (e.g. `696,380`) are an error for that loader, never guessed.
2. **Validate** (`services/validation_service.py`): totals cross-check, quantity with 0 trips
   (blocks that loader), future date, partial values.
3. **Preview** each loader independently (`services/report_processor.py`): loader configured and
   active? user authorised for *this* loader? monthly tab found? headers recognised? date row found?
   current values of the shift? → each loader becomes READY, SKIPPED (Nil / identical values) or
   BLOCKED (with the reason). Nothing is written yet.
4. **Summary** with *Confirm Update* / *Cancel* (expires after `CONFIRMATION_TTL_MINUTES`). Only the
   sender or an admin can press them.
5. **Apply** after Confirm, per loader: lock the tab → re-read the row → if the shift's cells changed
   since the summary, stop with CONFLICT → store old values + planned values → write cells → mark
   UPDATED + audit log.
6. **Result** message listing each loader's outcome — `SUCCESS`, `PARTIAL SUCCESS` or `FAILED`.

For Loader 11 above, row *06-11-2026* of tab *Loader 11 nov 2026*:

| Cell | Written |
|---|---|
| D (1st Shift Trips) | `21` |
| E (1st Shift Weight) | `696.38` (number; the cell's `0.000 "MT"` format shows 696.380 MT) |
| F (1st Shift Avg) | `33.16` |
| M (Day Total Weight) | 1st + 2nd + 3rd shift weights **as they are in the row after the update** |
| N (Day Total Trips) | same for trips |

HSD Fuel (C), the other shifts' cells and every other row are never written. Values are written
with `valueInputOption=RAW`, so they are numbers, and cell number formats are untouched.

---

## 3. Project layout

```
backend/
├── app/
│   ├── main.py                     FastAPI app + lifespan (starts the in-process worker)
│   ├── container.py                dependency wiring (tests inject fakes here)
│   ├── api/telegram_webhook.py     POST /telegram/webhook: verify secret, persist, 200
│   ├── api/health.py               GET /health
│   ├── bot/dispatcher.py           routes an update to a handler
│   ├── bot/message_handler.py      report → parse → validate → preview → summary
│   ├── bot/confirmation_handler.py Confirm/Cancel, correction Approve/Reject buttons
│   ├── bot/commands.py             /commands
│   ├── bot/formatting.py           Telegram message texts
│   ├── services/report_parser.py   WhatsApp format parser
│   ├── services/validation_service.py
│   ├── services/report_processor.py  per-loader preview/apply state machine
│   ├── services/sheet_layout.py    header detection, date rows, cell read/write plan
│   ├── services/calculations.py    Decimal averages and day totals
│   ├── services/worksheet_service.py monthly tab selection
│   ├── services/google_sheets_service.py  Sheets API v4 client + retries
│   ├── services/telegram_service.py Bot API client + retries
│   ├── services/authorization_service.py, loader_service.py, locks.py, retry.py
│   ├── worker/job_queue.py         durable DB job queue
│   ├── worker/handlers.py          job handlers
│   ├── worker/runner.py            worker loop (thread or `python -m app.worker.runner`)
│   ├── database/models.py, database.py, repositories.py
│   ├── schemas/report.py, telegram.py, sheets.py
│   └── core/config.py, security.py, logging.py
├── scripts/set_webhook.py          register / inspect / delete the webhook
├── tests/                          330 tests, external APIs faked
├── deploy/Caddyfile                HTTPS reverse proxy (EC2)
├── Dockerfile, docker-compose.yml, .env.example, requirements*.txt
```

Deviations from the suggested structure, and why: the worker lives in `app/worker/` (it is a
separate runtime concern, and can run as its own process); sheet layout and calculations are their
own pure modules so they can be tested without Google; `container.py` wires dependencies so tests
can swap in fake Telegram/Sheets clients.

---

## 4. Setup

### 4.1 Google service account

**Current setup:** the local `backend/.env` (not in git) already contains a service account key
reused from another project; its e-mail address is in the comment above `GOOGLE_SERVICE_ACCOUNT_JSON`
and is also shown by `/loader_info`. Share every loader spreadsheet with that address as **Editor**.
That account can then reach both projects' sheets; for separation, create a dedicated account with
the steps below and replace `GOOGLE_SERVICE_ACCOUNT_JSON`.

1. In [Google Cloud Console](https://console.cloud.google.com/) create (or pick) a project.
2. *APIs & Services → Library →* enable **Google Sheets API**.
3. *IAM & Admin → Service Accounts → Create*. No roles are needed.
4. Open the account → *Keys → Add key → JSON*. Save it as `backend/secrets/google-service-account.json`
   (or paste the JSON into `GOOGLE_SERVICE_ACCOUNT_JSON`). Keep it out of git.
5. **Share every loader spreadsheet** with the service account's e-mail
   (`…@….iam.gserviceaccount.com`) as **Editor**. `/loader_info` shows the address; `/set_sheet`
   tells you if access is missing.

### 4.2 Telegram bot

1. Talk to [@BotFather](https://t.me/BotFather) → `/newbot` → copy the token into `TELEGRAM_BOT_TOKEN`.
2. `python scripts/set_webhook.py generate-secret` → put it in `TELEGRAM_WEBHOOK_SECRET`.
3. Send `/start` to your bot (once the server runs) to learn your Telegram ID → `ADMIN_TELEGRAM_IDS`.
   Every admin should open a private chat with the bot once, so it can message them.
4. For group submissions, also disable privacy mode in BotFather (`/setprivacy → Disable`), otherwise
   the bot only sees commands in groups.

### 4.3 Configuration

`backend/.env` holds the local settings (git-ignored; `.env.example` documents every option). The
app reads `.env` from the directory it is started in, i.e. `backend/`. On Render the file is not
used; set the variables in the dashboard. Required:
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `ADMIN_TELEGRAM_IDS`, and
`GOOGLE_SERVICE_ACCOUNT_FILE` or `GOOGLE_SERVICE_ACCOUNT_JSON`. The server refuses to start without them.

---

## 5. Running locally

```bash
cd backend
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```

```bash
uvicorn app.main:app --port 8000
```

Telegram needs a public HTTPS URL. For local testing use a tunnel, e.g.
`cloudflared tunnel --url http://localhost:8000`, set `PUBLIC_BASE_URL` to the printed URL, then:

```bash
python scripts/set_webhook.py set
```

---

## 6. Onboarding loaders (in Telegram, as an admin)

```
/set_sheet 11 https://docs.google.com/spreadsheets/d/<id>/edit
/set_worksheet 11 2026 11 "Loader 11 nov 2026"
/check_sheet 11 2026 11            ← verify tab, detected columns, date rows
/grant_loader 123456789 11         ← let a reporter submit for Loader 11
```

Repeat `/set_worksheet` every month (or rely on auto-detection when tab names follow the
*Loader NN mon YYYY* pattern). Changing a spreadsheet URL keeps the month→tab mappings.

**A new spreadsheet each month.** Send the numbers, then the new link (no `<` `>` needed, they are
ignored if copied from an example):

```
/set_sheet 1 5 8 11 https://docs.google.com/spreadsheets/d/<december id>/edit
/set_sheet 1 5 8 11 dec 2026 https://…       ← or name the month the file starts at
```

A file is used **from a month on**, until a later month that has a file of its own. Earlier months
keep the file they had, so a late report for 30 Nov, a card entry for November, `/summary … 2026 11`
and `/check_sheet 11 2026 11` still go to November's file after switching to December's. A report
previewed before the switch can still be confirmed if its month did not move; one whose month moved
is refused ("please resend"). Without a month the file starts at the current month — or at the month
its tabs are named for when they are all for later months (a file set up in advance). A loader
registered on an empty database with an older file (tabs all for earlier months) starts at the newest
of those months, so next month's file can follow. A registered loader never moves earlier months to a
new file unless the month is named, since a copied file may still carry last month's tab names.
Month forms: `dec 2026`, `december` (nearest one), `12-2026`, `2026-12`, `jan2027`. `/loader_info` and
`/list_loaders` show which months each file holds. Files are kept in the `loader_spreadsheets` table
(created at startup); a loader set up earlier uses its single file for every month until it is moved.

**One spreadsheet with tabs for several loaders** (e.g. `Loader 11 nov 2026`, `Loader 01 nov 2026`,
`Loader 05 nov 2026` in one file): the link identifies the file, never a tab (`#gid=…` is ignored).
Register it once for all its loaders:

```
/set_sheet https://docs.google.com/spreadsheets/d/<id>/edit        ← every "Loader NN …" tab in the file
/set_sheet 1 5 11 https://docs.google.com/spreadsheets/d/<id>/edit ← or exactly these loaders
```

Each loader then uses only its own tab (chosen from the report's month), and each tab is locked
separately while it is written. Without loader numbers, a tab counts only if its name contains
"Loader" and exactly one loader number (`Sept 2026` or `Loader 11 & 12` are ignored), and a loader
that already uses a different spreadsheet is never moved — the reply lists it instead. If a report
names a loader that is not registered but its tab is in a spreadsheet the report already uses, the
summary says so.

**One tab with a separate table per loader** (e.g. tab `Loader Report nov 2026` holding the tables
*Loader 11 Whatsapp*, *Loader 01 Whatsapp*, *Loader 05 Whatsapp*, side by side or one under another):

* Give each table a title above its header row that contains **"Loader" and its number**
  (`Loader 05 Whatsapp`, `Loader 05 – November 2026`). Each table needs its own *Date* column.
* Name the tab for the month without a loader number (`Nov 2026`, `Loader Report nov 2026`). With no
  `/set_worksheet` mapping, that tab is used for every loader that has no tab of its own for the month,
  and only if it is the only such tab. You can also map it explicitly: `/set_worksheet 5 2026 11 "Loader Report nov 2026"`.
* Register the spreadsheet for the loaders: `/set_sheet 1 5 11 <URL>`.
* The bot finds each table by its "Date" header, takes the loader from the title, and reads, matches
  and writes **only inside that table**. Another loader's rows are never matched or written. A loader
  without a titled table in a shared tab is blocked ("none titled 'Loader 05'"), and so is a title used
  twice. A tab with a single table still works without a title, unless the title names a different
  loader (e.g. a tab copied from another loader).
* Other blocks in the tab that have their own *Date* column but are not shift reports (e.g.
  *Loader 11 Card Details*: Date, fuel, trips per shift, no per-shift weight/avg) are **ignored**, even
  when their title names a loader. A table counts only if its headers have Trips, Weight and Avg for
  all three shifts plus the Day Total columns.
* `/check_sheet 5 2026 11` shows which table was picked (title, rows, columns), its columns, and any
  ignored blocks.
* The bot always reads the whole tab, however far right or down the tables go. (Older versions had
  `SHEET_READ_MAX_ROWS` / `SHEET_READ_LAST_COLUMN`; they are no longer used and are ignored if still set.)

### Card messages: trips, hour meter, diesel

The operator's trip card, the hour-meter readings and the diesel refills are typed into one short
message (on WhatsApp, then forwarded, or straight to the bot) and saved in three of the loader's
blocks in its month tab:

```
L11 10-11
T1 37 O1 4268 C1 4272
T2 35 O2 4272 C2 4276.2
T3 40 O3 4276.2 C3 4280
H 132.4 4276.2
```

| Code | Meaning | Written to |
|---|---|---|
| `L11 10-11` | first line: loader and date (year optional) | — |
| `T1` `T2` `T3` | trips of the 1st / 2nd / 3rd shift | *Loader 11 Card Details* → 1st/2nd/3rd Shift Trips |
| `O1`…`O3`, `C1`…`C3` | opening / closing hour meter of the shift; `O` / `C` without the number take the shift of the line's `T` (`T1 47 O 4847.8 C 4854.2` is the 1st shift) or the message's only shift | *Loader 11 Opening and Closing* → Nth shift Opening / Closing HM |
| `H litres HM` | a diesel refill and the HM at the refill (one `H` per refill) | *Loader 11 hsd avg* → a new row: Date (written by the bot as a real date, `dd-mm-yyyy`), hsd, hm, and avg `=hsd/(hm − previous hm)`; the litres are also added to *Card Details* → HSD Fuel (L) |

* **Send only what you have**: any codes, in any order, on one or more lines
  (`L11 10-11 C3 4280`). Only those cells are written; formulas (Total Trips, working hours, speed, …)
  are never touched.
* A value that is already in a cell is replaced only after the preview has shown "⚠️ replaces …"
  and you confirmed (same correction policy as reports).
* HSD Fuel keeps the day's fills as a sum (`=190+154.98`); a fill already in it is not added again.
  The refill log skips a refill whose litres and HM are already logged. Re-sending a message never
  double counts.
* **Refused**: a closing HM below the opening HM; a refill HM that is not after the last refill's
  HM (the avg would be wrong); any number the bot could not place (`T137`, `01` typed for `O1`).
* **Warned** (still confirmable): a shift over 8 hours by the hour meter; an opening HM that is
  not the previous shift's (or, for the 1st shift, the previous day's 3rd-shift) closing HM.
* The preview compares the card's trips with the CHP report ("CHP report 21 (card +15)").
* Blocks are found by their title ("Loader NN" + anything) and headers, never by position; a
  block may sit anywhere in the tab. `/card_format` shows the format in Telegram.
* The older long form (`CARD L11` / `Date: 06-11-2026` / `1st: 36` / `HSD: 190 + 154.98`) still
  works; its HSD line has no HM, so it only adds to HSD Fuel.

**A loader kept as one row per day** (tab *Loader 8 nov 2026*, table *Loader 8*: Date, HSD, HM,
Total TRIP, Per trip avg, AVG):

```
L08 10-11
H 120 5355.2
T 110
```

* `T 110` (a space after T, no shift digit) is the day's **Total TRIP**.
* `H litres HM` adds the litres to the day's **HSD** (a sum when there are two refills), puts the
  day's latest HM in **HM**, and writes **AVG** as `=HSD/(HM − previous day's HM)` (like the typed
  `=C12/(D12-D11)`) if it is empty. A refill whose HM is not after the previous refill's is refused.
* T1/T2/T3 for this loader, or `T` for a loader with shifts, get a short "use … instead" reply.
* In the boss summary this loader shows trips, quantity (its "Quantity" column), the per-trip avg
  (the month's HSD ÷ trips, and the latest day's "Per trip avg"), the latest AVG, and the two profits.

### Operators: who ran each shift

Add the operators once (admin). The code is the **first two letters** of the name; when two names
start with the same letters both are numbered and the reply says so (Sachin `SA` → `SA1`, Saurabh
`SA2`). A code can be chosen by writing it in capitals after the name.

```
/operator_add Sohel, Guddu, Bindesh, Shaimmi, Vishanu, Nandlal   ← one per comma or line
/operator_add Shaimmi SH                                          ← a code of your own
/operators                                                        ← codes (any reporter)
/operator_remove SO                                               ← by code or name
```

In a card message write the code **at the end of the shift's line**; with only one shift in the
message it may go anywhere (on its own line, in quotes, any case, the full name, or the start of
the name — three letters or more, `Vish` for Vishanu; if two names start that way the bot asks for
the code):

```
L11 12-12
T1 52 O1 4805.7 C1 4811.7 SO
T2 48 O2 4811.7 C2 4817 GU
H 139 4808.0
```

The bot writes the **full name** ("Sohel") into that day's row of the loader's **Operator** table, in
the shift's column, so the sheet's own name-based formulas (working shifts, salary) count it.

* The table is found by its **title** — "Loader 11 Operator Attance" / "… Operator Attendance" — with a
  Date column and one column per shift (headers such as "1st Shift Trips" are fine). It may sit in the
  loader's own tab or in a month tab for operators (`Operator Attance Dec 2026`, one table per loader).
  Because the title decides, such a table is never mistaken for the Card Details block, and an operator
  tab is never taken for the month's report tab.
* A name already in the cell in another case ("sohel") counts as the same; a different name is shown as
  a change and replaced only after Confirm. Both tabs are locked and re-checked before writing.
* Refused, with nothing saved: an unknown code (`'XY' is not an operator code`), or an operator on its
  own line when the message has several shifts. Words such as "Operator:", "hm", "ltr" are ignored.
  Until the first operator is added, words in card messages are ignored as before.
* `/check_sheet 11` shows where the Operator table is (`… in 'Operator Attance Dec 2026' · shifts → D, E, F`).

### Month summary for the boss (WhatsApp, one tap)

`/summary` sends a **month summary** with a button. Tapping the button opens WhatsApp with the
summary already typed to the boss; pressing **Send** sends it from your own number. It comes only
when asked; `/summary_auto on` (admin) sends one after every sheet update (a confirmed report or
card message) as well, `/summary_auto off` stops that again. (A fully automatic
send needs the WhatsApp Business API; iPhones cannot send SMS by themselves.)

```
*Loader summary · November 2026*
Updated: 09-11 3rd Shift

*Loader 11* (till 10-11)
WhatsApp report: 1,046 trips · 34,884.31 MT
Card details: 1,098 trips · 36,618.52 MT
Diesel avg: 16.146 L/h (last refill, HM 4276.2)
Speed: 8.432 min/trip (10-11, 1st shift)
Net operating profit: ₹78,868.07
Profit with GST: ₹139,201.66
```

* Everything is read from the loader's month tab right after the update, as the sheet computes it:
  trips and quantity from the shift table (the CHP report figures, month to date); for a loader
  with a card block, the **card's** trips (its three shifts) and quantity (the Total of its
  *Est. Weight (MT)* column, else the sum of the days) on a second line; **diesel avg**
  = the latest refill's avg in *Loader NN hsd avg*; **speed** = the latest shift with a speed in
  *Loader NN Per trip Speed* (0 and #DIV/0! are skipped); **profits** = the numbers next to
  "Operating Profit (Pre-GST)" and "Profit With Gst" inside the loader's blocks. A figure a loader
  does not have (e.g. no refill log) is left out.
* The summary covers the loaders the update wrote (a report: all of them; a card message: that
  loader). `/summary_loaders 8 11` (admin) fixes the list: every summary then shows Loaders 08 and
  11 together, whichever of them was updated, and an update that only touches other loaders sends
  no summary. `/summary_loaders` shows the choice,
  `/summary_loaders all` resets it.
* `/boss_add <WhatsApp number> [name]` (admin) makes the button open that person's chat directly
  ("📲 Send to Sharma ji on WhatsApp", one button per number); without a number the button lets
  you pick the chat. `/boss_list`, `/boss_remove <number>`. A 10-digit number gets +91.
* `/summary [loader …] [month]` sends the summary on demand (users: their own loaders); the month
  may be `nov`, `nov 2026` or `2026 11`.
* `/summary_auto on|off` (admin) decides whether a summary follows every update; without it the
  `SUMMARY_AFTER_UPDATE` setting decides, and that is off by default.

### Operator summary for the boss

`/summary operator [month]` — or `/operator_summary [month]` — (admin; `nov`, `nov 2026`, or nothing
for this month) reads the month's operator tab and sends every operator who worked that month, with
the same WhatsApp button:

```
👷 Operator summary — December 2026
Monthly Base Salary ₹20,000 · Month Days 31 · Per-Shift Rate ₹645

Sohel: 5 shifts · 82 trips · avg 34.08 · speed 8.76 · ₹3,226
Guddu: 2 shifts · 82 trips · avg 32.35 · speed 8.00 · ₹1,290
Shaimmi: 1 shift · ₹645

Total: 8 shifts · ₹5,161
```

* The figures are the sheet's own **Operator Name | Working Shifts | Total Trips | Loading Avg |
  Avg Speed | Salary** dashboard, as the sheet shows them, so the summary always agrees with the
  sheet; the salary basis comes from the row above it. Zero trips/avg/speed (no trips yet) are left out.
* A tab without that dashboard still gets the shifts counted from the attendance tables:
  `Sohel: 3 shifts (L11 1, L12 2)`.

### Commands

| Command | Who | Purpose |
|---|---|---|
| `/start`, `/help` | everyone | your Telegram ID, role and commands |
| `/my_loaders` | user | loaders you may report for |
| `/summary [loader …] [month]` | user | month summary with a "send on WhatsApp" button |
| `/summary_auto [on\|off]` | admin | a summary after every update, or only on `/summary` (default) |
| `/summary operator [month]`, `/operator_summary [month]` | admin | each operator's shifts, trips and salary, with a WhatsApp button |
| `/boss_add <number> [name]`, `/boss_remove <number>`, `/boss_list` | admin | WhatsApp numbers the summary button opens |
| `/operator_add <name> [CODE], …`, `/operator_remove <code>` | admin | operators and their card-message codes |
| `/operators` | user | operator codes |
| `/summary_loaders [loader …\|all]` | admin | which loaders the boss summary covers |
| `/card_format` | everyone | the short message for card trips, hour meter and diesel |
| `/my_reports`, `/report <id>` | user | your recent reports, per-loader results |
| `/set_sheet [loader …] [month year] <url>` | admin | register / change spreadsheet for one or more loaders from a month on (earlier months keep their file); without numbers, for every "Loader NN" tab in the file (validates the URL, checks access, shows each loader's tab) |
| `/list_loaders`, `/loader_info <loader>` | admin | configuration overview |
| `/enable_loader`, `/disable_loader <loader>` | admin | stop/resume updates for a loader |
| `/set_worksheet <loader> <year> <month> "<tab>"` | admin | month → tab mapping (month may be `11` or `nov`) |
| `/remove_worksheet`, `/list_worksheets` | admin | manage mappings |
| `/check_sheet <loader> [year month]` | admin | diagnose tab / headers / date rows |
| `/grant_loader <user_id> <loader…>` | admin | give access (creates the user) |
| `/revoke_loader <user_id> <loader…>` | admin | remove access |
| `/users`, `/disable_user`, `/enable_user <user_id>` | admin | user management |
| `/history [n]` | admin | processing history of all reports |
| `/retry_report <id>` | admin | retry loaders that FAILED (e.g. after sharing a sheet) |
| `/approve_correction`, `/reject_correction <record_id>` | admin | (also inline buttons) |
| `/trust_group [chat_id]`, `/untrust_group`, `/list_groups` | admin | group submissions |

---

## 7. Corrections and duplicates

* **Webhook re-delivery**: `update_id` is the primary key of `telegram_updates`; a repeated delivery
  is acknowledged and ignored.
* **Logical identity**: `(loader, date, shift)` — `shift_entries` stores the latest applied values
  and a revision counter.
* **Same report forwarded twice**: values identical to the sheet → *"Same values are already in the
  sheet"*, nothing to confirm.
* **Different values for a filled shift** (`CORRECTION_POLICY`):
  * `confirm` (default): the summary says *will REPLACE existing 21 trips / 696.380 MT*; Confirm
    replaces the values.
  * `reject`: the loader is blocked.
  * `admin_approval`: after the user confirms, admins get *Approve / Reject* buttons; an admin's own
    corrections need no extra approval.
* **Sheet edited by hand between summary and Confirm**: the loader ends in CONFLICT and nothing is
  written; resend the report to see the current values.
* The audit log (`audit_logs`) records old and new row values of every write, plus every
  configuration change and access decision.

---

## 8. Reliability

* **Ack fast, process durably**: the webhook stores the update and a job in one transaction and
  returns 200; processing happens in the worker. A restart never loses an accepted update.
* **Job queue** in the database (`jobs`): atomic claim, exponential backoff, dead-lettering after
  `JOB_MAX_ATTEMPTS`, stale-lease recovery for crashed workers.
* **Per-loader state machine** (`loader_report_records.processing_status`). Different spreadsheets
  are **not** updated atomically as a group — each loader's result is tracked separately and
  reported honestly (`PARTIAL SUCCESS`).
* **Crash safety**: before writing, the record is set to APPLYING with the row's previous values.
  Writes are absolute values, so re-running after a crash is idempotent and the original
  "previous values" are kept.
* **Concurrency**: a lock per spreadsheet tab (in-process lock + database lease shared by all
  processes) serialises read-modify-write, so two shifts of the same day processed at once cannot
  lose each other's totals. Confirm/Cancel/Approve are compare-and-set transitions (no double apply).
* **Google / Telegram errors**: 429/5xx/network errors are retried with exponential backoff and
  jitter; permission (403), missing spreadsheet (404) and missing tab errors are not retried and are
  reported with the fix ("share with …").
* **Security**: secret-token header checked in constant time; per-loader authorisation on every
  record; admin-only commands; secrets only from the environment; the bot token is never logged.

---

## 9. Deployment

### Do I need a database?

Yes. It holds what you configure through Telegram (loader → spreadsheet URLs, month → tab
mappings, users and their loaders, trusted groups), the reports waiting for Confirm, the job queue
that lets the webhook answer Telegram immediately without losing work, duplicate-update protection,
and the audit log. Without it, everything set with `/set_sheet` or `/grant_loader` would vanish on
every restart.

It does **not** need Docker:

* **Locally**: SQLite, a plain file at `backend/data/app.db`. Nothing to install.
* **On Render**: an external PostgreSQL — currently **Neon** (`DB_URL`). Render's own disk is wiped
  on every deploy and restart, so a SQLite file there would lose data. Any PostgreSQL works (Neon,
  Supabase, RDS, Render Postgres): set `DB_URL` or `DATABASE_URL` (one of them) to the connection
  string as the provider gives it (`postgres://` / `postgresql://`, `?sslmode=require` etc.).
  Pooled endpoints (Neon `-pooler`, PgBouncer, Supabase :6543) are supported: the app turns off
  psycopg's automatic prepared statements, which transaction-mode poolers cannot keep.
* **Letting Neon sleep.** Neon's Free plan has a monthly compute quota (100 CU-hours ≈ 400 hours at
  0.25 CU) and suspends the database until the next month once it is used up. Neon scales to zero
  only after 5 minutes without queries or connections, so the app never polls: the worker sleeps
  until a Telegram message (or a delayed retry) wakes it, `/health` does not touch the database,
  and connections are closed after each piece of work. The database then runs only a few minutes
  after each message. Don't point an uptime monitor at `/health?deep=1`.
* Tables are created on first start; the database user needs permission to create tables.

### Render (native Python, no Docker) — recommended

`render.yaml` at the repository root is a Blueprint for a **Python** web service (pip build +
uvicorn, no Docker) in Render's **Ohio** region, next to the Neon database (AWS us-east-2). Keep the
service and the database in the same region: one report makes a few hundred small queries, which
take milliseconds in-region but over a minute across continents.

1. Push the repository to GitHub/GitLab.
2. Render → *New → Blueprint* → pick the repository. Render reads `render.yaml`.
3. Enter the secret values it asks for. Copy them from `backend/.env`:
   * `DB_URL`: the Neon connection string from `backend/.env`.
   * `GOOGLE_SERVICE_ACCOUNT_JSON`: the JSON **between the single quotes** (starts with `{"type":"service_account"`).
   * `TELEGRAM_WEBHOOK_SECRET`: the generated value.
   * `TELEGRAM_BOT_TOKEN`, `ADMIN_TELEGRAM_IDS`.
   * `PUBLIC_BASE_URL`: the service URL, e.g. `https://loader-report-bot.onrender.com` (you can fill it in after the first deploy).
4. After the deploy is live, open the service's *Shell* and register the webhook once:

   ```bash
   python scripts/set_webhook.py set
   ```

5. Check `https://<service>.onrender.com/health`, then send `/start` to the bot.

Plans: the web service uses `starter` because the free plan sleeps after 15 idle minutes (Telegram
retries, but the first update after a nap then takes about a minute). Adjust in `render.yaml` if
needed. Keep `numInstances: 1`: the background worker runs inside the web process.

Render takes care of HTTPS, restarts, and log streaming (*Logs* tab; JSON lines). Backups and
point-in-time restore of the data are handled by Neon (see the Neon console for your plan's
retention).

### Docker Compose on AWS EC2 (alternative, with automatic HTTPS)

1. EC2 instance (t3.small is plenty), Docker + Compose plugin installed; security group open on
   80 and 443; a DNS record (e.g. `bot.example.com`) pointing at the instance.
2. Copy `backend/` to the server, create `.env` and `secrets/google-service-account.json`.
3. Start the bot and Caddy (Caddy obtains a Let's Encrypt certificate and exposes only
   `/telegram/webhook` and `/health`):

   ```bash
   DOMAIN=bot.example.com docker compose --profile https up -d --build
   ```

4. Register the webhook once:

   ```bash
   docker compose exec bot python scripts/set_webhook.py set
   ```

The SQLite database lives in the `bot_data` volume. Back it up, e.g. nightly:

```bash
docker compose exec bot python -c "import sqlite3; s=sqlite3.connect('/app/data/app.db'); d=sqlite3.connect('/app/data/backup.db'); s.backup(d)"
```

### Production process

`uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1 --proxy-headers` (Render's start
command and the Docker `CMD`).
The worker runs as a thread in that process (`RUN_WORKER_IN_PROCESS=true`). Keep one Uvicorn worker
with SQLite. To scale out, move to PostgreSQL (`DATABASE_URL=postgresql+psycopg://…`), set
`RUN_WORKER_IN_PROCESS=false` on the web processes and run `python -m app.worker.runner` separately.

### Health, logging, monitoring

* `GET /health` → `{"status": "ok"|"degraded", "version": "<commit>", "worker": {...}}` without touching
  the database (safe for Render's health check and uptime monitors); `degraded` means the worker
  thread stopped or is stuck. `GET /health?deep=1` also checks the database (503 if unreachable)
  and returns job counts (`degraded` if some jobs are DEAD) — use it by hand, not from a monitor.
* Logs are JSON lines on stdout (`LOG_FORMAT=json`) with fields such as `update_id`, `report_id`,
  `record_id`, `loader_number`, `worksheet`. Ship them with CloudWatch agent / Render log streams.
  Useful alerts: `"level": "ERROR"`, `"message": "job failed"`, `"record not applied"`.
* `python scripts/set_webhook.py info` shows Telegram's view, including the last delivery error.

---

## 10. Data model

`users`, `loaders`, `user_loaders`, `loader_worksheets (loader, year, month) unique`,
`trusted_chats`, `telegram_updates (update_id PK)`, `operational_reports (source_update_id unique)`,
`loader_report_records (report, loader_number) unique — status, previous/updated values, error`,
`shift_entries (loader, date, shift) unique`, `card_entries`, `loader_spreadsheets (loader, start month) unique`,
`operators (code unique)`, `summary_recipients`, `app_settings`, `jobs`, `resource_locks`, `audit_logs`.
Tables are created at startup (`create_all`).

---

## 11. Testing

`pytest` runs 330 tests with fake Telegram and in-memory Google Sheets: parser variants (shifts,
dates, Nil, PC, duplicates), totals validation, header detection (single/two-tier/merged/moved
columns/not row 1), date-row matching (serials and text), column mapping, averages and totals,
preservation of other cells and formulas, worksheet routing, authorisation per loader, corrections
under all three policies, cancel/expiry/double-confirm, partial failures, transient-error retries,
crash recovery, concurrent updates of one row, a new spreadsheet per month, operator codes, the Operator table and the operator summary, summaries only on request, job claiming, webhook authentication and idempotency,
and the HTTP clients' retry/error mapping.

To run the suite against PostgreSQL: `TEST_DATABASE_URL=postgresql://… pytest`
(the database is wiped for each test). The suite (147 tests at the time) passed in full on PostgreSQL 16.

---

## 12. Known limitations

* Schema changes are applied with `create_all` (new tables only). Add Alembic before changing
  existing columns in production.
* The bot does not create monthly worksheets; an admin creates the tab and maps it.
* Reports must be forwarded as text (photos/PDFs are rejected with a hint).
