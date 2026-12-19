# father_help

A Django web application for scraping, tracking, and AI-assisted filtering of Belarusian public procurement tenders across three platforms:

- **BUTB** (`zakupki.butb.by`) — Belarusian Universal Commodity Exchange
- **Goszakupki** (`goszakupki.by`) — Belarus public procurement portal
- **IceTrade** (`icetrade.by`) — Belarus electronic trading platform

Scraped tenders are stored in SQLite via Django ORM, displayed in interactive DataTables on a single web page, and tracked so completed/processed tenders are skipped on subsequent runs.

## Features

- **Keyword-based tender scraping** for postings created between yesterday and today.
- **Interactive web dashboard** (`/`) built with jQuery and DataTables (multi-row selection, sorting, search, and per-platform action buttons).
- **Duplicate & processed tracking**:
  - *Complete* moves selected (or all) tenders into dedicated archive/ignore tables (`ParserDelete`, `ParserZakuDelete`, `ParserIceDelete`) so they are not re-imported.
  - *Delete* clears items from the active table without archiving them.
- **AI relevance forecasting** (`main/ai_assistent/`) to classify whether a tender matches target purchasing criteria (computer hardware / electronics) using Replicate's Llama-2 model (currently wired for Goszakupki; BUTB AI evaluation is stubbed).
- **Django Admin** (`/admin/`) registered for all active and archived tender tables.

## Project Structure

```text
father_help/
├── father_help/             # Django project settings, root URLs, WSGI/ASGI
│   ├── logging_setup.py     # Per-run log file in logs/, console-output mirror, log download view
│   ├── self_update.py       # "Обновить" button: updates project files from the GitHub repository
├── main/                    # Core Django application
│   ├── models.py            # Parser/ParserDelete (BUTB), ParserZaku/ParserZakuDelete, ParserIce/ParserIceDelete
│   ├── views.py             # Dashboard view and JSON AJAX endpoints
│   ├── urls.py              # App routes
│   ├── admin.py             # Django Admin registrations
│   ├── migrations/          # Database migrations (0001–0008)
│   ├── templates/main/
│   │   └── index.html       # Main dashboard page with BUTB, Goszakupki, and IceTrade tables
│   ├── static/
│   │   ├── css/main/index.css
│   │   └── js/              # DataTables & AJAX logic (parse_butb.js, parse_zaku.js, parse_ice.js)
│   ├── parsers/
│   │   ├── settings.py      # Keyword file loader and date helper (today / yesterday)
│   │   ├── BUTB/butb.py     # Async Playwright + BeautifulSoup scraper for zakupki.butb.by
│   │   ├── goszakupki/zaku.py  # Async Playwright + BeautifulSoup scraper for goszakupki.by
│   │   └── ice/ice.py       # Sync Playwright + requests + BeautifulSoup scraper for icetrade.by
│   └── ai_assistent/
│       ├── settings.py      # Prompts and classification criteria
│       ├── validate.py      # Keyword-based pre-filter (e.g., furniture/chemistry exclusion)
│       ├── run_zaku.py      # Replicate (Llama-2) classifier for Goszakupki tenders
│       ├── run_butb.py      # Placeholder script (BUTB AI endpoint currently disabled)
│       └── run_*_old.py     # Legacy g4f-based implementations
├── templates/base.html      # Base HTML template
├── static/css/base.css      # Base stylesheet
├── manage.py
└── requirements.txt
```

## Setup & Installation

### 1. Create and activate a virtual environment

```bash
python -m venv venv
# Windows (Git Bash)
source venv/Scripts/activate
# Windows (PowerShell)
.\venv\Scripts\Activate.ps1
```

### 2. Install dependencies and Playwright browsers

```bash
pip install -r requirements.txt
playwright install chromium
```

> **Note:** If you plan to use the Goszakupki AI classifier (`main/ai_assistent/run_zaku.py`), also install `replicate`:
> ```bash
> pip install replicate
> ```

### 3. Configure search keywords

The parsers read search queries (one keyword per line, UTF-8) from `main/parsers/keywords.txt`. Edit `main/parsers/keywords.txt` to customize the tracked keywords (a sample template is also available in `main/parsers/keywords.example.txt`).

### 4. Configure environment variables (optional)

Copy `.env.example` to `.env` if you want to configure a proxy or custom pacing for IceTrade:

```bash
cp .env.example .env
```

- `ICETRADE_SEARCH_MODE` — default IceTrade search mode: `local` (fetch daily listings with `onPage=100` and match keywords locally; fewer requests) or `server` (query `icetrade.by` once per keyword). Also switchable in the web UI toggle.
- `ICETRADE_MAX_LOCAL_PAGES` — page cap for IceTrade `local` mode (default `15`).
- `ICETRADE_PROXY` — optional HTTP/HTTPS proxy URL (e.g. `http://user:pass@host:port`).
- `ICETRADE_TARGET_DURATION_MIN` — default target duration of a background IceTrade scraping run in minutes (default `60`; editable in the UI before starting a run; set `0` for fast mode without long anti-WAF pauses).
- `ICETRADE_MIN_DELAY_SEC` / `ICETRADE_MAX_DELAY_SEC` — min/max pause bounds between requests (default `20` / `110`).
- `ICETRADE_HEADLESS` — run browser headless (`true` by default).
- `FATHER_HELP_UPDATE_REPO` / `FATHER_HELP_UPDATE_BRANCH` — GitHub repository and branch the "Обновить" button updates the server's files from (default `NIKsun/parse_sales`, branch `main`).

For Goszakupki AI classification (`main/ai_assistent/run_zaku.py`), also set:

```bash
export REPLICATE_API_TOKEN="your-token-here"
```

### 5. Apply database migrations and run the server

```bash
python manage.py migrate
python manage.py createsuperuser  # optional, for /admin/
python manage.py runserver
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

## Main Endpoints

| Endpoint | Platform | Action |
| --- | --- | --- |
| `/` | All | Main dashboard with three tender tables |
| `/data_butb/`, `/data_zaku/`, `/data_ice/` | BUTB / Goszakupki / IceTrade | Run scraper asynchronously in background and import new tenders incrementally |
| `/status_butb/`, `/cancel_butb/` | BUTB | Poll background scraping progress/status or cancel the active BUTB job |
| `/status_zaku/`, `/cancel_zaku/` | Goszakupki | Poll background scraping progress/status or cancel the active Goszakupki job |
| `/status_ice/`, `/cancel_ice/` | IceTrade | Poll background scraping progress/status or cancel the active IceTrade job |
| `/complete_butb/`, `/complete_zaku/`, `/complete_ice/` | BUTB / Goszakupki / IceTrade | Archive selected tenders so they are skipped next time |
| `/complete_all_zaku/`, `/complete_all_ice/` | Goszakupki / IceTrade | Archive all active tenders for the platform |
| `/delete_butb/` | BUTB | Delete selected tenders from active table |
| `/delete_all_butb/`, `/delete_all_zaku/`, `/delete_all_ice/` | BUTB / Goszakupki / IceTrade | Clear all active tenders for the platform |
| `/ai_start/` | Goszakupki | Run AI relevance forecast on active Goszakupki tenders |
| `/admin/` | All | Django Admin interface |
| `/logs/download/` | All | Download the log file of the current server run ("Скачать логи" button on the dashboard) |
| `/update/`, `/update/status/` | All | Start updating the server's files from GitHub (`NIKsun/parse_sales`, branch `main`) in the background, or poll the state of that update ("Обновить" button on the dashboard) |

## Logging

Every `python manage.py runserver` start creates a new log file `logs/father_help_<YYYY-MM-DD_HH-MM-SS>.log` (`logs/` is git-ignored). Autoreload restarts append to the same file, so one launch = one log.

The file mirrors everything the server prints to the console (`print()` output of the parsers, `manage.py` messages) and the Django loggers (runserver requests, errors with tracebacks). Each line has a timestamp and the thread name, so the last line shows where a job stopped:

```text
2026-12-19 22:30:02 INFO    [print] MainThread: Starting development server at http://127.0.0.1:8000/
2026-12-19 22:30:09 INFO    [print] butb-parser-worker: [BUTB] Ошибка при обработке ключевого слова "монитор": ...
2026-12-19 22:31:15 WARNING [django.server] Thread-4: "POST /data_butb/ HTTP/1.1" 200
```

The current log can be downloaded with the "Скачать логи" button at the top of the dashboard. The log file path can also be set explicitly with the `FATHER_HELP_LOG_FILE` environment variable (it is passed to the autoreload child process automatically).

## Updating the Server from GitHub

The "Обновить" button in the top bar brings the project files on the machine running the server up to date with the GitHub repository (`NIKsun/parse_sales`, branch `main`; override with `FATHER_HELP_UPDATE_REPO` / `FATHER_HELP_UPDATE_BRANCH` in `.env`):

1. The ZIP archive of the branch is downloaded (`https://github.com/<repo>/archive/refs/heads/<branch>.zip`) and compared with the project directory; text files are compared ignoring CRLF/LF differences. If nothing differs, the server answers that the files are already up to date and writes nothing.
2. Every file that is about to be replaced or removed is first saved to `backups/father_help_<date>_<time>.zip` (git-ignored). Local data is never touched: `db.sqlite3`, `.env`, `logs/`, `venv/`, `.git/`, IDE folders.
3. The files are replaced; files installed by a previous update that have disappeared from the repository are removed. If models or migrations changed, `python manage.py migrate --noinput` is run (a snapshot of the database is added to the same backup first).
4. A server started with `python manage.py runserver` (autoreload) restarts by itself and the page reloads; without autoreload the button asks you to restart the server.

The update is refused while a parser job is running, because the restart would kill it. The result of the last update (including the list of installed files) is kept in `.father_help_update.json` (git-ignored), so the page can show it after the restart.

On a development checkout with uncommitted edits the button overwrites those files with the GitHub versions — the confirmation dialog warns about it; commit and push first, or don't use the button there.

## Notes & Known Limitations

- Designed for local use (`DEBUG = True`, SQLite, `ALLOWED_HOSTS = ['127.0.0.1']`). Before deploying publicly, move `SECRET_KEY` to an environment variable, set `DEBUG = False`, configure `ALLOWED_HOSTS`, and add authentication/CSRF protection to the action endpoints.
- All three parsers (`BUTB`, `Goszakupki`, `IceTrade`) run asynchronously in background threads (`main/parsers/job_base.py`) using system Chrome/Edge (or Playwright Chromium) with anti-automation flags, `HeadlessChrome` header cleanup via CDP, live progress bars with Start/Stop controls, and incremental SQLite persistence. `IceTrade` additionally supports adaptive ~1-hour pacing, `local`/`server` search modes, and optional `ICETRADE_PROXY` to avoid HosterGuard WAF IP bans.
- `ai_start_butb` is currently a stub (`pass`) and `main/ai_assistent/run_butb.py` contains a benchmark loop rather than an active model call.
