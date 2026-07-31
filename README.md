# Supplier Discovery Service

A backend service that **discovers potential suppliers online**, enriches them with useful details, scores them, and exposes the results through a clean REST API. A human reviews the ranked output and sends outreach — the service never contacts anyone automatically.

> **Team:** Data / Backend Engineering — Adam (lead) & Abdelhamid
> **Duration:** ~6 weeks · **Status:** Kickoff
> **Scope:** This is a **pure backend project.** No frontend. You build the API, the database, the workers, and the pipeline. The "UI" is the auto-generated API docs and a CSV export.

---

## What you're building

A pipeline exposed as a service. Data comes in messy from public sources and comes out clean, enriched, ranked, and queryable over an API.

```
  Collect  ─▶  Enrich  ─▶  Score  ─▶  Serve / Export
 (scraper)   (services)   (rules)    (REST API + CSV)
```

Each stage is a **service module** triggered by an **API endpoint** and run in a **background worker** so long scrapes don't block requests. Build the stages one at a time — get Collect fully working and stored in the database before touching Enrich.

---

## Tech stack

This is a standard, industry-normal backend stack. Learning it well is half the point of the project.

| Layer | Choice | Why |
|---|---|---|
| Language | **Python 3.11+** | Team is comfortable here |
| API framework | **FastAPI** | Async, typed, auto OpenAPI docs at `/docs` |
| Database | **PostgreSQL** | Real relational DB, not a CSV |
| ORM | **SQLAlchemy 2.x** | Models, queries, relationships |
| Migrations | **Alembic** | Version-controlled schema changes |
| Validation | **Pydantic v2** | Request/response schemas |
| Scraping | **httpx + BeautifulSoup** | Fetch + parse public pages |
| Background jobs | **Celery + Redis** | Run scrapes/enrichment off the request thread |
| Local dev | **Docker Compose** | One command spins up API + DB + Redis + worker |
| Tests | **pytest** | Test services and endpoints |
| Deps | **uv** (or pip + venv) | Fast, reproducible installs |

> Rule of thumb: pick the simplest thing that works and get it running end to end before making it clever. A working scrape stored in Postgres beats a perfect scraper that never ships.

---

## Architecture

Keep the layers separated. The **API layer never scrapes or scores directly** — it calls services. Services hold the business logic. Workers run the slow ones.

```
app/
├── main.py                # FastAPI app entrypoint
├── core/
│   ├── config.py          # Settings loaded from env vars
│   └── logging.py
├── db/
│   ├── session.py         # SQLAlchemy engine + session
│   └── base.py
├── models/                # SQLAlchemy ORM models (DB tables)
│   ├── supplier.py
│   └── scrape_job.py
├── schemas/               # Pydantic schemas (API in/out)
│   ├── supplier.py
│   └── scrape_job.py
├── api/
│   └── routes/
│       ├── suppliers.py   # /suppliers endpoints
│       └── scrape_jobs.py # /scrape-jobs endpoints
├── services/              # Business logic — the core of the project
│   ├── scraper.py         # Collect: fetch + parse public sources
│   ├── enrichment.py      # Enrich: fill in missing fields
│   ├── scoring.py         # Rank: apply scoring rules
│   └── outreach.py        # Draft (never send) outreach messages
├── workers/
│   ├── celery_app.py
│   └── tasks.py           # Celery tasks wrapping the services
└── tests/
alembic/                   # Migrations
docker-compose.yml
pyproject.toml
.env.example
```

---

## Data model

Two core tables. Every supplier is one row; every scrape run is tracked so you can see what produced what.

**`suppliers`**

| Column | Type | Notes |
|---|---|---|
| `id` | UUID / int PK | |
| `name` | text | Supplier / company name |
| `category` | text, nullable | electronics, home, beauty… |
| `website` | text, nullable | Store or site URL |
| `contact` | text, nullable | Public phone / email / WhatsApp |
| `location` | text, nullable | City / region |
| `price_signal` | enum, nullable | `low` / `mid` / `high` |
| `source` | text | Which site it came from |
| `score` | float, nullable | Set by the scoring service |
| `status` | enum | `raw` → `enriched` → `scored` |
| `raw_data` | JSONB | Whatever was scraped, kept for debugging |
| `created_at` / `updated_at` | timestamptz | |

**`scrape_jobs`**

| Column | Type | Notes |
|---|---|---|
| `id` | UUID / int PK | |
| `source` | text | Site being scraped |
| `status` | enum | `pending` / `running` / `done` / `failed` |
| `suppliers_found` | int | |
| `started_at` / `finished_at` | timestamptz | |
| `error` | text, nullable | If it failed, why |

> Any change to these tables goes through an **Alembic migration** — never edit the DB by hand.

---

## API endpoints

The whole pipeline is driven through the API. FastAPI auto-generates interactive docs at `/docs`.

| Method | Path | Does |
|---|---|---|
| `GET` | `/health` | Liveness check |
| `POST` | `/scrape-jobs` | Start a scrape of a source (async → returns job id) |
| `GET` | `/scrape-jobs/{id}` | Check a scrape job's status |
| `GET` | `/scrape-jobs` | List scrape jobs |
| `GET` | `/suppliers` | List suppliers — filter by `category`, `min_score`, `status`; paginated |
| `GET` | `/suppliers/{id}` | One supplier's full detail |
| `POST` | `/suppliers/enrich` | Kick off enrichment for `raw` suppliers (async) |
| `POST` | `/suppliers/score` | Run scoring across all enriched suppliers |
| `GET` | `/suppliers/{id}/outreach` | Get the drafted outreach message (draft only) |
| `GET` | `/suppliers/export` | Export ranked suppliers as CSV |

**Typical flow:** `POST /scrape-jobs` → poll `GET /scrape-jobs/{id}` → `POST /suppliers/enrich` → `POST /suppliers/score` → `GET /suppliers?min_score=...` or `GET /suppliers/export`.

---

## Getting started

**Prerequisites:** Docker + Docker Compose installed. That's it — the DB, Redis, and worker all run in containers.

```bash
# 1. Clone and enter
git clone <repo-url> && cd supplier-discovery-service

# 2. Copy env template and fill it in
cp .env.example .env

# 3. Bring up API + Postgres + Redis + Celery worker
docker compose up --build

# 4. Apply database migrations
docker compose exec api alembic upgrade head

# 5. Open the interactive API docs
# → http://localhost:8000/docs
```

Run without Docker (if you prefer local):

```bash
uv sync                       # or: python -m venv .venv && pip install -e .
alembic upgrade head
uvicorn app.main:app --reload         # API
celery -A app.workers.celery_app worker --loglevel=info   # worker (separate terminal)
```

---

## Environment variables

Everything configurable lives in `.env` — **never hardcode secrets or commit `.env`.** See `.env.example`.

```
DATABASE_URL=postgresql+psycopg://user:pass@db:5432/suppliers
REDIS_URL=redis://redis:6379/0
SCRAPE_DELAY_SECONDS=2          # politeness delay between requests
SCRAPE_USER_AGENT=SupplierDiscoveryBot/1.0
LOG_LEVEL=INFO
```

---

## Background jobs

Slow work (scraping, enrichment) runs as Celery tasks so the API stays responsive.

- `tasks.scrape_source(source)` — fetch + parse a source, write `raw` suppliers
- `tasks.enrich_supplier(supplier_id)` — fill missing fields, set status `enriched`
- `tasks.score_all()` — apply scoring rules, set status `scored`

An endpoint enqueues the task and returns immediately with a job/id; the client polls for status. Keep tasks **idempotent** — running one twice shouldn't create duplicates.

---

## Testing

```bash
docker compose exec api pytest
```

Aim for: unit tests on each service (scraper parsing, scoring rules, enrichment logic) and a couple of endpoint tests hitting a test database. You don't need 100% coverage — cover the logic that would silently break.

---

## Roadmap (6 weeks, 2 devs)

| Week | Goal |
|---|---|
| **1** | Foundations: repo, Docker Compose (API + Postgres + Redis + worker), FastAPI skeleton, SQLAlchemy models, first Alembic migration, `/health` green. |
| **2** | **Collect.** Scraper service + `POST /scrape-jobs` + Celery task that scrapes one source and stores ~50 `raw` suppliers. `GET /suppliers` lists them. |
| **3** | **Enrich (part 1).** Enrichment service + task; fill `category`, `location`, `website`. Add filtering + pagination to `GET /suppliers`. |
| **4** | **Enrich (part 2) + robustness.** Fill `contact`, `price_signal`. Add retries, rate limiting (`SCRAPE_DELAY_SECONDS`), and error handling on failed pages. |
| **5** | **Score.** Scoring service + `POST /suppliers/score`. Ranking reflected in `GET /suppliers?min_score=...`. |
| **6** | **Serve / Output.** `GET /suppliers/export` (CSV), outreach-draft service + endpoint, tests, polish, finalize this README + `/docs`. |

---

## Definition of done

- [ ] `docker compose up` brings the whole service up; migrations apply cleanly.
- [ ] Hitting the endpoints runs the full pipeline: scrape → enrich → score.
- [ ] `GET /suppliers` returns filtered, paginated, ranked results.
- [ ] `GET /suppliers/export` returns a clean CSV of ranked suppliers.
- [ ] Each supplier has a drafted outreach message available (draft only, never sent).
- [ ] At least **50 real suppliers** in the database, enriched and scored.
- [ ] Core services have tests; API docs render at `/docs`.
- [ ] This README lets a new dev run the project from scratch.

---

## Suggested split (2 backend devs)

Decide between yourselves, but a clean division:

- **Adam (lead)** — API layer + database: FastAPI routes, SQLAlchemy models, Alembic migrations, query/filtering/pagination, scoring service. Owns the service's shape and coordinates.
- **Abdelhamid** — Pipeline internals: scraper + enrichment services, Celery tasks, rate limiting, retries, robustness. Owns the part that touches the messy outside world.

You meet in the middle where endpoints enqueue tasks and tasks write to the DB.

---

## Ground rules

- **Public data only.** Respect each site's `robots.txt` and terms of use.
- **Be polite.** Honor `SCRAPE_DELAY_SECONDS`; don't hammer any site.
- **Drafts only.** The service drafts outreach; it never sends. A human always sends.
- **Migrations for every schema change.** Never edit the database by hand.
- **No secrets in git.** Config comes from `.env`; commit `.env.example` only.
- **Services stay decoupled from the API.** An endpoint calls a service; it doesn't scrape inline.

## When you get stuck

This project is yours to own. Read the FastAPI / SQLAlchemy / Celery docs — they're excellent — search the error, and try a smaller reproduction first. Talk to each other before escalating; two backend devs means someone probably already hit it. The goal is for you to solve it. That's the whole point of owning it.

---

# Abdelhamid's edit

The section above describes the originally planned FastAPI/Postgres/Celery service. What actually shipped is a Python pipeline of small scripts writing to a dockerized Postgres — no FastAPI, no Celery, no HTTP API. The full brief with the current DB schema, per-source notes and remaining tasks lives in [`docs/context.md`](docs/context.md). What's below is enough to get a new dev running it.

## Sources and pipeline

Two active sources; a third (europages.fr) was rejected because its `robots.txt` blocks generic bots (`Disallow: /`).

| Source | robots.txt | Notes |
|---|---|---|
| b2bmap.com | permissive | ~60 Morocco suppliers, list + 22 category pages (7 genuinely empty) |
| kerix.net | permissive | 30k+ profiles, enumerated via the site's official sitemap |

```
lint-and-test
     ▼
collect          collect.py (B2BMap) + kerix_collect.py + price_signal.py
     ▼
contact-info     contact_info_collect.py  (B2BMap /contact-info only)
     ▼
enrich           enrich.py  (Google Maps via headless Chromium / Playwright)
     ▼
finalize         dedup.py + rank.py + export.py
                            ▼
                    data/ranked/*.csv  (deliverable)
```

- **`collect.py`** — B2BMap: general listing + 22 category pages, `requests` + BeautifulSoup. Idempotent via `ON CONFLICT (b2bmap_url) DO NOTHING`.
- **`kerix_collect.py`** — Kerix, sitemap-driven. `resume=True` default skips already-scraped URLs. `limit=1950` locally, `limit=150` in CI.
- **`price_signal.py`** — fills `price_signal` (low/mid/high). Primary rule uses Kerix's real turnover; keyword heuristic as fallback. Heuristic, not real pricing.
- **`contact_info_collect.py`** — GET `<b2bmap_url>/contact-info`, layout-agnostic label parser. Filters B2BMap's anon-user masks (phone/whatsapp end in `xxxxx`, email = `*`) so garbage never lands in the DB.
- **`enrich.py`** — searches Google Maps for `"{name} {location}"`, back-fills `score`, `website`, `contact` (phone). `resume=True` default; per-row try/except so one CAPTCHA doesn't kill the run. `review_count` was tried and abandoned — confirmed absent from the DOM at scrape time on high-review listings (Marjane).
- **`dedup.py`** — marks cross-source duplicates (same real company on b2bmap.com AND kerix.net) via `suppliers.duplicate_of_id`. Non-destructive: rows stay, `export.py` excludes them. Rule = normalized-name exact match cross-source; fuzzy matches (≥0.88) printed for manual review only.
- **`rank.py`** — ensures the `ranked_suppliers` view exists and prints a top-10 + top-3-per-category summary.
- **`export.py`** — writes `data/ranked/all.csv` + one CSV per category, with a drafted French outreach message per supplier (the Definition-of-Done deliverable from the original brief).
- **`run_all.py`** — orchestrator for local `docker compose up` runs. In CI each stage is its own job.
- **`email_enrich.py`** — standalone (not in `run_all.py`): visits each supplier's `website` for an email. Slow (up to 7 requests/supplier), run by hand when needed.

## Storage (Postgres 16, dockerized)

- **`suppliers`** — main table. `id`, `name`, `category`, `location`, `website`, `contact`, `price_signal`, `source`, `score`, `b2bmap_url` (UNIQUE), `description`, `external_url` (UNIQUE), `duplicate_of_id` (FK → suppliers.id).
- **`contacts`** — one row per supplier, FK `supplier_id` (UNIQUE, `ON DELETE CASCADE`). Fields: `contact_person`, `phone`, `whatsapp`, `email`, `address`, `zip_code`, `state`, `city`, `country`.
- **`ranked_suppliers`** — view, `suppliers LEFT JOIN contacts`, ordered by `score` DESC NULLS LAST.

Migrations in `db.py` are `ADD COLUMN IF NOT EXISTS` / `DROP COLUMN IF EXISTS` — safe to re-apply. The view is dropped and recreated on each `init_schema()` because Postgres refuses `CREATE OR REPLACE VIEW` when a column is removed.

## How to run

**Fully dockerized (recommended):**

```bash
docker compose up --build
```

Postgres 16 comes up first, the app container waits for it to be healthy, runs `run_all.py`, and exits. DB data persists in the `pgdata` volume.

**Local against a running Postgres:**

```bash
pip install -r requirements.txt
python -m playwright install chromium
export DATABASE_URL=postgresql://postgres:postgres@localhost:5432/suppliers
python run_all.py
# or stage by stage:
python collect.py
python kerix_collect.py
python price_signal.py
python contact_info_collect.py
python enrich.py
python dedup.py
python rank.py
python export.py
```

## Tests

```bash
pytest -q
```

`tests/test_collect.py` and `tests/test_contact_info_collect.py` cover the pure parsers (schema, layout-agnostic label parsing, mask filtering, HTTP-error paths). Playwright and DB code are exercised by the CI `enrich` job (real browser, real Postgres service).

## Continuous integration — DAG, one job per stage

`.github/workflows/ci.yml` used to run the whole pipeline in a single job with a 20-min ceiling, which timed out on enrich almost every run. It's now split into a serialized DAG so each stage has its own timeout budget:

| Job | Depends on | Timeout | Runs |
|---|---|---|---|
| `lint-and-test` | — | default | flake8 + pytest |
| `collect` | lint-and-test | 60 min | b2bmap + kerix (`KERIX_CI_LIMIT=150`) + price_signal |
| `contact-info` | collect | 20 min | contact_info_collect |
| `enrich` | contact-info | 120 min | Playwright + enrich.py |
| `finalize` | enrich | 15 min | dedup + rank + export |

Each job has its own postgres:16-alpine service; DB state is chained between jobs via `pg_dump` on an uploaded artifact that the next job restores with `psql -f`. Every job dumps `if: always()` so a partial state is downloadable even after a failure. Final artifact = `pipeline-output` (`suppliers-final.sql` + `data/`).

The pipeline hits real websites, so it's slow and can break when a site changes its HTML. Google Maps sometimes serves CAPTCHAs to GitHub-runner IPs — if enrichment returns empty scores, that's the first thing to check.

## Repo layout

```
collect.py                B2BMap scraper (list + 22 categories)
kerix_collect.py          Kerix scraper (sitemap-driven)
contact_info_collect.py   B2BMap /contact-info scraper
enrich.py                 Google Maps enrichment (Playwright)
price_signal.py           Fills price_signal (heuristic)
dedup.py                  Cross-source duplicate marker
rank.py                   Prints top-N summary from ranked_suppliers view
export.py                 Writes data/ranked/*.csv + outreach draft
email_enrich.py           Standalone email hunter (not in run_all)
run_all.py                Local orchestrator
db.py                     Postgres schema + connection

Dockerfile                Playwright + Python image
docker-compose.yml        db + app services
requirements.txt

tests/                    pytest suite (parsers only)
docs/context.md           Full project brief (current state)
.github/workflows/ci.yml  DAG CI: lint → collect → contact-info → enrich → finalize
```

## Ground rules (what's actually enforced)

- Public data only — `robots.txt` checked before every new source (Europages rejected on this basis).
- Politeness delays: 1–2 s (B2BMap contact-info), 2 s (B2BMap listing), 2.5–4.5 s (Google Maps), all randomized where it matters. A fixed delay at volume is easy to fingerprint.
- The tool drafts outreach; a human sends. Never automated.
- Non-destructive dedup: duplicates are flagged, not deleted, so the encadrant can review the rule.
