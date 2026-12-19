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

The parsers read search queries (one keyword per line, UTF-8) from `main/parsers/keywords.txt`, which is excluded from Git via `.gitignore`.

Create it from the example template before running the server:

```bash
cp main/parsers/keywords.example.txt main/parsers/keywords.txt
```

Then edit `main/parsers/keywords.txt` with the keywords you want to track.

### 4. Configure environment variables (optional, for AI classification)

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
| `/data_butb/`, `/data_zaku/`, `/data_ice/` | BUTB / Goszakupki / IceTrade | Run scraper and import new tenders |
| `/complete_butb/`, `/complete_zaku/`, `/complete_ice/` | BUTB / Goszakupki / IceTrade | Archive selected tenders so they are skipped next time |
| `/complete_all_zaku/`, `/complete_all_ice/` | Goszakupki / IceTrade | Archive all active tenders for the platform |
| `/delete_butb/` | BUTB | Delete selected tenders from active table |
| `/delete_all_butb/`, `/delete_all_zaku/`, `/delete_all_ice/` | BUTB / Goszakupki / IceTrade | Clear all active tenders for the platform |
| `/ai_start/` | Goszakupki | Run AI relevance forecast on active Goszakupki tenders |
| `/admin/` | All | Django Admin interface |

## Notes & Known Limitations

- Designed for local use (`DEBUG = True`, SQLite, `ALLOWED_HOSTS = ['127.0.0.1']`). Before deploying publicly, move `SECRET_KEY` to an environment variable, set `DEBUG = False`, configure `ALLOWED_HOSTS`, and add authentication/CSRF protection to the action endpoints.
- `main/parsers/ice/ice.py` launches Chromium with `headless=False` and includes request delays (`time.sleep`) to avoid rate limiting on `icetrade.by`.
- `ai_start_butb` is currently a stub (`pass`) and `main/ai_assistent/run_butb.py` contains a benchmark loop rather than an active model call.
