# FinFlow

Full-stack personal finance manager: salary engine, pay slips, spending, investments, growth planning and a family workspace.

**Live app:** https://revtrack-hrg1.onrender.com/#/dashboard

Hosted on Render's free tier, so the first visit after a quiet period can take about a minute to wake up. Click *Explore with demo account* to look around without signing up.

| Layer | Tech |
|---|---|
| Frontend | HTML + CSS + vanilla JS (`public/`), hand-written SVG charts and icons |
| Backend | **FastAPI** (Python 3.10+), Pydantic validation, REST API under `/api` |
| Database | SQLAlchemy 2 on SQLite (set `DATABASE_URL` for Postgres) |
| Auth | scrypt password hashing, signed HttpOnly session cookie |

## Run
```
run.bat                                   # Windows: sets up .venv, installs deps, opens the browser
```
or manually:
```
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m uvicorn backend.main:app --port 3000
```
Open http://localhost:3000 · interactive API docs at http://localhost:3000/docs

Tests (121, throwaway database): `.venv\Scripts\python -m pytest -q`

Env vars: `DATABASE_URL`, `DB_FILE`, `SECRET` (cookie signing key; otherwise generated in `data/secret.key`), `COOKIE_SECURE=1` (behind HTTPS), `ANTHROPIC_API_KEY` (optional, enables the AI coach), `COACH_MODEL` (optional, default `claude-opus-5-5`).

## Features worth knowing about
- **Smart import:** paste bank / UPI SMS text on the Spending page and FinFlow extracts amount, date, counterparty and a suggested category (`backend/importer.py`). You review and save; duplicates of transactions you already have are flagged and unticked. The text is parsed in memory and never stored. Parsing is generic (amount + debit/credit wording + counterparty heuristics) rather than one regex per bank, so odd formats may be skipped; skipped messages are reported, never guessed.
- **Statement upload (CSV, Excel, PDF):** upload a net-banking statement on the Spending page. Columns are detected from the header row (Date / Narration / Withdrawal / Deposit / Balance), UPI narrations such as `UPI-SWIGGY-swiggy@icici-...` become merchant names, and debit vs credit is worked out from the columns or from balance changes (oldest-first and newest-first statements both work). **Password-protected PDFs and Excel files are supported**: the user enters the bank's password (often a date of birth or customer ID) and it is used once to open the file. The file and password are never saved or logged, are not echoed in errors, and limits apply (5 MB, 60 pages, 3000 rows, 20 uploads per hour per user). Review, duplicate detection and merchant-category memory work exactly as for pasted SMS (`backend/statements.py`). Tested on synthetic files in the styles of HDFC, ICICI and SBI; real statements vary, so unreadable rows are reported rather than guessed.
- **What a bank message is, before what it says.** Every message is classified first: a future-payment notice ("will be debited"), a failed or declined payment, a collect request, a promotion and a one-time password never become transactions, and each refusal is reported with a reason. Money that moved but is not spending — ATM cash, credit card bill payments, transfers between your own accounts — is recorded as a `transfer`, so it is excluded from spending and income totals. This is where SMS trackers usually go wrong: the amount is easy, deciding what the message *is* is not (`classify()` in `backend/importer.py`, tests in `tests/test_classify.py`).
- **Nothing is dropped in silence.** A message FinFlow cannot read is kept in a "Could not read" list rather than discarded, so a transaction can never go missing without you knowing. Messages correctly identified as non-transactions (one-time passwords especially) are not stored at all.
- **Hands-free import (Android):** the Auto Import page issues a private ingest key. The phone's SMS forwarder posts each bank SMS to `POST /api/ingest` with `Authorization: Bearer <key>` (preferred, since a key in the URL leaks into server logs); `POST /api/ingest/<key>` stays as a fallback for apps that cannot send headers. If the app sends an `X-Signature` HMAC-SHA256 of the body, a wrong signature is rejected, and the transaction lands in an Incoming inbox for one-tap review. Only the key's SHA-256 hash is stored, creating a new key revokes the old one, and unknown keys get a generic 404. **Automatic saving** (on by default) saves a message without asking only when every condition holds: it is an expense, the merchant was categorised by the user before, the amount is at most 20,000, the message carries its own date, and it is not a repeat. Everything else waits for review, and every automatic save can be undone. Message text is kept only while an item is waiting, cleared on resolve and purged after 30 days. Incoming text is NFKC-normalised with control, zero-width and bidi characters stripped, so it cannot forge log lines or hide inside a merchant name, and every attempt to use the key is recorded in a visible activity log (`backend/inbox.py`).
- **Coverage, honestly.** Banks are cutting back on SMS alerts for small UPI payments and UPI Lite sends none at all, so SMS alone under-reports. The app says so on the Auto Import page and points at the monthly statement upload as the complete record.

- **Insights:** no-spend streak, this-week-vs-last-week by category, and spending challenges (stay under a limit per week or month) with live progress.
- **Spending coach:** built-in tips always work. With `ANTHROPIC_API_KEY` set, an "Ask AI coach" button asks Claude for personalised suggestions. Only aggregated numbers are sent (totals by category, monthly income and spend, goal and challenge progress), never individual transactions, descriptions or notes. Limited to 10 requests per user per hour.
## Structure
```
backend/
  main.py       routes, auth dependency, error handling, security headers, static hosting
  schemas.py    Pydantic request models (all validation)
  models.py     SQLAlchemy models + engine
  services.py   settings, state assembly, family aggregation, demo seed
  importer.py   SMS / UPI message parser for Smart import
  statements.py CSV / Excel / PDF statement reader (password-protected files supported)
  inbox.py      hands-free import: ingest keys, Incoming inbox, auto-save rules
  coach.py      privacy-preserving summaries, rule-based tips, optional Claude call
  calc.py       multi-cadence salary engine (weekly / bi-weekly / monthly / yearly / hourly)
  security.py   scrypt, signed tokens, rate limiting
public/         index.html, app.js, styles.css
tests/          pytest end-to-end API tests
```

## Deploy: Render (web service) + Neon (Postgres)
The app lives at the root of this repo, so no Root Directory is needed.

1. Render → **New + → Web Service** → pick this GitHub repo.
2. Settings:

| Field | Value |
|---|---|
| Root Directory | *(leave blank)* |
| Runtime | Python 3 |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `uvicorn backend.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*'` |
| Health Check Path | `/api/state` is auth-protected, so use `/` |

3. **Environment** variables:

| Key | Value |
|---|---|
| `DATABASE_URL` | your Neon connection string (Neon → Connect → copy; starts with `postgresql://`, keeps `?sslmode=require`) |
| `SECRET` | a long random string, e.g. `python -c "import secrets; print(secrets.token_hex(32))"` (keeps logins valid across deploys) |
| `COOKIE_SECURE` | `1` |

4. Deploy. Tables are created automatically on first start, inside a dedicated Postgres schema called `finflow` (override with `DB_SCHEMA`). That means FinFlow can safely share a Neon database with another app that also has `users` / `families` tables.

Notes: the free Render tier sleeps when idle, so the first request after a pause is slow. The demo account is shared by every visitor on a public deployment.

## Ideas adopted from dogiemagi/revenue-management
Salary engine, pay slips with print view + CSV export, accounts, family workspace with invite codes, demo account, bulk expense entry.

## Notes
- The demo account is shared by everyone who clicks it; "Reset demo data" restores it.
- For public deployment use HTTPS and set `COOKIE_SECURE=1`.
