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

Tests (44, throwaway database): `.venv\Scripts\python -m pytest -q`

Env vars: `DATABASE_URL`, `DB_FILE`, `SECRET` (cookie signing key; otherwise generated in `data/secret.key`), `COOKIE_SECURE=1` (behind HTTPS), `ANTHROPIC_API_KEY` (optional, enables the AI coach), `COACH_MODEL` (optional, default `claude-opus-5-5`).

## Features worth knowing about
- **Smart import:** paste bank / UPI SMS text on the Spending page and FinFlow extracts amount, date, counterparty and a suggested category (`backend/importer.py`). You review and save; duplicates of transactions you already have are flagged and unticked. The text is parsed in memory and never stored. Parsing is generic (amount + debit/credit wording + counterparty heuristics) rather than one regex per bank, so odd formats may be skipped; skipped messages are reported, never guessed.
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
