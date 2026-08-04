# Code documentation — Maamora Supplier Discovery

A module-by-module, function-by-function walkthrough of the entire codebase.

This is the **implementation reference**. For project background, source rationale and remaining tasks, see [`context.md`](context.md). For a quick start, see the README.

---

## Table of contents

1. [How the whole thing fits together](#1-how-the-whole-thing-fits-together)
2. [Conventions used everywhere](#2-conventions-used-everywhere)
3. [`db.py` — schema and connection](#3-dbpy--schema-and-connection)
4. [`collect.py` — B2BMap scraper](#4-collectpy--b2bmap-scraper)
5. [`kerix_collect.py` — Kerix scraper](#5-kerix_collectpy--kerix-scraper)
6. [`price_signal.py` — price bracket inference](#6-price_signalpy--price-bracket-inference)
7. [`contact_info_collect.py` — B2BMap contact pages](#7-contact_info_collectpy--b2bmap-contact-pages)
8. [`enrich.py` — Google Maps enrichment](#8-enrichpy--google-maps-enrichment)
9. [`dedup.py` — cross-source deduplication](#9-deduppy--cross-source-deduplication)
10. [`rank.py` — ranking summary](#10-rankpy--ranking-summary)
11. [`export.py` — the CSV deliverable](#11-exportpy--the-csv-deliverable)
12. [`email_enrich.py` — standalone email hunter](#12-email_enrichpy--standalone-email-hunter)
13. [`run_all.py` — local orchestrator](#13-run_allpy--local-orchestrator)
14. [Airflow DAG](#14-airflow-dag)
15. [Docker & compose profiles](#15-docker--compose-profiles)
16. [Grafana monitoring](#16-grafana-monitoring)
17. [CI pipeline](#17-ci-pipeline)
18. [Tests](#18-tests)
19. [Diagnostic utilities](#19-diagnostic-utilities)
20. [Troubleshooting](#20-troubleshooting)

---

## 1. How the whole thing fits together

The project is a **batch ETL pipeline**. There is no web server, no API, no message queue. Each stage is a plain Python script that:

1. connects to Postgres,
2. reads rows produced by an earlier stage (or scrapes the web),
3. writes rows back,
4. exits.

State lives **entirely in Postgres**. Scripts share nothing else — no temp files, no in-memory handoff, no globals crossing module boundaries. That's what makes it safe to run a stage alone, re-run one after a crash, or split them into separate CI jobs on separate machines.

```
                    ┌──────────────────────────────────┐
                    │            PostgreSQL            │
                    │  suppliers ── contacts           │
                    │       └─ ranked_suppliers (view) │
                    └──────────────────────────────────┘
                          ▲     ▲      ▲       ▲
        writes rows ──────┘     │      │       └────── reads only
                                │      │
  collect.py ────────┐          │      │
  kerix_collect.py ──┴─ INSERT  │      │
  price_signal.py ───── UPDATE ─┘      │
  contact_info_collect.py ── UPSERT ───┤
  enrich.py ──────────────── UPDATE ───┤
  dedup.py ───────────────── UPDATE ───┘
  rank.py ─────────────────── SELECT
  export.py ───────────────── SELECT ──▶ data/ranked/*.csv
```

### Execution order and why it matters

| # | Stage | Needs | Because |
|---|---|---|---|
| 1a | `collect.py` | — | Seeds `suppliers` from B2BMap |
| 1b | `kerix_collect.py` | — | Seeds `suppliers` from Kerix. Independent of 1a — **can run in parallel** |
| 1c | `price_signal.py` | 1a + 1b | Reads `description`, which only exists after collection |
| 2 | `contact_info_collect.py` | 1a | Needs `b2bmap_url` to build the `/contact-info` URL |
| 3 | `enrich.py` | 1a + 1b | Needs `name` + `location` to search Google Maps |
| 4 | `dedup.py` | 1a + 1b (+2, 3 ideally) | Compares across sources; its completeness tiebreak reads fields the earlier stages fill |
| 5 | `rank.py` | 3 | Ranking is by `score`, filled by enrich |
| 6 | `export.py` | all | Writes the final deliverable |

`dedup.py` runs **after** enrichment on purpose. Its tiebreaker picks whichever duplicate row has more fields filled in — running it before enrichment would compare two mostly-empty rows and pick almost arbitrarily.

---

## 2. Conventions used everywhere

Learning these five patterns once means every module reads quickly.

### 2.1 Idempotent inserts

Both collectors end with the same shape:

```python
INSERT INTO suppliers (...) VALUES (...)
ON CONFLICT (b2bmap_url) DO NOTHING
```

The scraped URL is the **natural key**. Re-running a collector re-fetches pages but inserts nothing new. This is what makes `resume` safe and why a crashed run is recoverable by simply running it again.

`cur.rowcount` after each execute is `1` if the row was inserted, `0` if the conflict clause skipped it — which is how both collectors report `Inserted N/M`.

### 2.2 Resume mode

Any stage that makes **one HTTP request per supplier** supports `resume=True` (the default):

| Stage | Skips rows where… |
|---|---|
| `kerix_collect.scrape` | `external_url` already in `suppliers` |
| `contact_info_collect.main` | the supplier already has a non-empty `contacts.email` |
| `enrich.main` | `score` is already set |
| `email_enrich.main` | the supplier already has an email |

The motivation is concrete: at several hundred Google Maps lookups, hitting a CAPTCHA halfway used to mean losing all progress. With resume, you just run it again and it picks up where it stopped.

Pass `resume=False` to force a full re-run — the right move after fixing a parser bug you want re-applied to already-processed rows.

### 2.3 Randomized politeness delays

```python
DELAY_RANGE = (2.5, 4.5)
time.sleep(random.uniform(*DELAY_RANGE))
```

Every stage sleeps between requests. The ranges are per-site and deliberate:

| Stage | Delay | Why |
|---|---|---|
| `collect.py` | fixed 2 s | Only ~25 requests total; fixed is fine |
| `kerix_collect.py` | 2–3.5 s | One request *per company*, so hundreds |
| `contact_info_collect.py` | 1–2 s | One per B2BMap supplier |
| `enrich.py` | 2.5–4.5 s | Google is the most aggressive about bots |
| `email_enrich.py` | 1.5–3 s | Hitting third-party sites |

They're randomized because a perfectly regular interval is a trivially detectable bot signature.

### 2.4 Fail soft, log, continue

Long-running stages never let one bad row kill the batch:

```python
try:
    if open_place(page, row["name"], row["location"]):
        rating, website, phone = extract(page)
except Exception as e:
    print(f"  ! {row['name']}: {e}")
```

Combined with resume mode, a row that failed this run is simply retried on the next one. Parsers follow the same philosophy — a missing field yields `""`/`None`, never an exception.

### 2.5 Line-based parsing instead of CSS selectors

`contact_info_collect.parse_contact_info`, `kerix_collect.parse_company_page`, and others flatten the page to text and scan **lines**:

```python
lines = [ln.strip() for ln in soup.get_text("\n").splitlines() if ln.strip()]
```

Then they look for a known label and take the next line as the value. This survives a site switching between `<table>`, `<dl>`, and `<div>` layouts — all of which produce the same flattened text. CSS-selector parsers break on that kind of redesign; these don't.

The tradeoff: it depends on *visual adjacency*. If a site puts a label and value far apart in reading order, the parser misses it.

> ⚠️ **The recurring bug in this project** was inferring HTML structure from a browser-rendered copy-paste. Rendered text visually merges elements that are separate in the DOM (and vice versa). Every parser here was eventually rewritten against **actual raw output** dumped by the `debug_*.py` scripts. Do the same before changing one.

---

## 3. `db.py` — schema and connection

The only module every other module imports. ~95 lines, three responsibilities.

### 3.1 Connection string

```python
DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://postgres:postgres@localhost:5432/suppliers",
)
```

Environment-first with a localhost fallback. That single line is why the same code runs unchanged in three environments:

| Environment | `DATABASE_URL` |
|---|---|
| Local dev | (unset → falls back to localhost) |
| Docker compose | `postgresql://postgres:postgres@db:5432/suppliers` |
| GitHub Actions | `postgresql://postgres:postgres@localhost:5432/suppliers` |

### 3.2 `connect()`

```python
def connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)
```

`row_factory=dict_row` is important: every query returns **dicts, not tuples**. That's why the whole codebase writes `row["name"]` rather than `row[1]`, and why adding a column to a `SELECT` never breaks downstream indexing.

Used as a context manager (`with connect() as c:`), psycopg closes the connection on exit. Note it does **not** auto-commit — hence the explicit `c.commit()` calls.

### 3.3 `init_schema()` and the `SCHEMA` string

```python
def init_schema():
    with connect() as c:
        with c.cursor() as cur:
            cur.execute(SCHEMA)
        c.commit()
```

Every stage calls this on startup. It is **idempotent** — safe to run against a fresh database or one with data in it — because every statement is guarded:

- `CREATE TABLE IF NOT EXISTS`
- `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`
- `DROP VIEW IF EXISTS` / `CREATE VIEW`

This is a deliberately lightweight alternative to a migration tool like Alembic. It works because every schema change so far has been **additive**. It would not survive a column rename or a type change — if that day comes, this is where a real migration tool goes.

#### The `suppliers` table

| Column | Type | Written by | Notes |
|---|---|---|---|
| `id` | `SERIAL PRIMARY KEY` | auto | |
| `name` | `TEXT NOT NULL` | collectors | The only non-nullable field |
| `category` | `TEXT` | collectors | B2BMap category name or Kerix "Activities" |
| `location` | `TEXT` | collectors | |
| `website` | `TEXT` | kerix, enrich | |
| `contact` | `TEXT` | kerix, enrich | Phone |
| `price_signal` | `TEXT` | price_signal | `low` / `mid` / `high` |
| `source` | `TEXT` | collectors | `b2bmap.com` or `kerix.net` |
| `score` | `TEXT` | enrich | Google rating, **stored as text** |
| `b2bmap_url` | `TEXT UNIQUE` | collect | Natural key for B2BMap |
| `description` | `TEXT` | collectors | Kerix packs turnover here |
| `external_url` | `TEXT UNIQUE` | kerix_collect | Natural key for Kerix |
| `duplicate_of_id` | `INTEGER REFERENCES suppliers(id)` | dedup | Self-referencing FK |

Three design decisions worth understanding:

**`score` is `TEXT`, not `NUMERIC`.** It holds whatever the scraper read (`"4.5"`), and unset rows are `''` or `NULL`. Every query that sorts numerically casts explicitly: `NULLIF(score,'')::float`. The `NULLIF` is essential — `''::float` raises a Postgres error, `NULL::float` is fine. If you write a new query touching `score`, copy that idiom.

**Two URL columns, not one.** `b2bmap_url` came first. When Kerix was added, `external_url` was introduced as a generic key rather than renaming — renaming would have broken `contact_info_collect.py`, which specifically filters `WHERE b2bmap_url IS NOT NULL` to mean "B2BMap suppliers only". Both are `UNIQUE`, so each source gets its own idempotent-insert key.

**`duplicate_of_id` is a self-referencing FK.** Dedup marks the weaker copy by pointing it at the stronger one. Nothing is ever deleted; `export.py` filters with `WHERE duplicate_of_id IS NULL`. This keeps the dedup decision auditable and reversible (`UPDATE suppliers SET duplicate_of_id = NULL`).

#### The `contacts` table

```sql
supplier_id INTEGER NOT NULL REFERENCES suppliers(id) ON DELETE CASCADE,
...
UNIQUE (supplier_id)
```

A **1-to-0..1** relationship: `UNIQUE(supplier_id)` means at most one contacts row per supplier, and that constraint is what makes `ON CONFLICT (supplier_id) DO UPDATE` work as an upsert. `ON DELETE CASCADE` means deleting a supplier cleans up its contact row automatically — which is what makes `delete_by_source.py` safe.

#### The `ranked_suppliers` view

```sql
CREATE VIEW ranked_suppliers AS
SELECT s.id, s.name, ..., c.contact_person, c.phone AS contact_phone, ...
FROM suppliers s
LEFT JOIN contacts c ON c.supplier_id = s.id
ORDER BY NULLIF(s.score, '')::float DESC NULLS LAST;
```

- **`LEFT JOIN`**, not inner — suppliers with no contacts row still appear, with `NULL` contact fields.
- **`c.phone AS contact_phone`** — renamed to avoid colliding with `s.contact`, which is also a phone. Consumers coalesce the two: `COALESCE(NULLIF(s.contact,''), NULLIF(c.phone,''))`.
- **`NULLS LAST`** — unrated suppliers sink to the bottom instead of floating to the top (Postgres sorts `NULL` first in `DESC` by default).

#### The view-drop dance

```sql
DROP VIEW IF EXISTS ranked_suppliers;
ALTER TABLE suppliers DROP COLUMN IF EXISTS review_count;
CREATE VIEW ranked_suppliers AS ...
```

This looks redundant but is required, and was **found by testing against a real database**, not assumed:

1. `CREATE OR REPLACE VIEW` **cannot remove a column** from an existing view — Postgres errors with `cannot drop columns from view`.
2. A column **cannot be dropped** while a view depends on it.

So the only path is: drop the view → drop the column → recreate the view. The cost is that the view is rebuilt on every `init_schema()` call, which is negligible.

*(Historical context: `review_count` was a column that got abandoned. See [§8.4](#84-why-review_count-was-abandoned).)*

---

## 4. `collect.py` — B2BMap scraper

**Input:** b2bmap.com over HTTP · **Output:** rows in `suppliers` with `source = 'b2bmap.com'`

### 4.1 Why there are two parsers

B2BMap exposes Morocco suppliers through two different page types:

1. **The general listing** — `/morocco/companies`, paginated with `?page=N`, 3 pages total.
2. **Category pages** — `/morocco/<category>-product-suppliers`, 23 of them.

They render differently enough to need separate parsers, hence `parse_general` and `parse_category`.

### 4.2 `fetch(url)`

```python
def fetch(url):
    print(f"GET {url}")
    r = requests.get(url, headers=HEADERS, timeout=10)
    r.raise_for_status()
    return r.text
```

Deliberately thin. It prints every URL (so a stuck run is visible in the log) and raises on any non-2xx via `raise_for_status()`. Callers decide whether to catch.

`HEADERS` sends a realistic desktop Chrome User-Agent. This is **not optional** — B2BMap returned `403 Forbidden` to a bare `Mozilla/5.0`, discovered when the first version of this scraper failed outright.

### 4.3 `parse_general(html, fallback_category="")`

A generator yielding one dict per supplier card.

```python
for card in soup.select("li.member-item"):
    name = card.select_one("a.directory-link span")
    if not name:
        continue
```

`li.member-item` is the card container; the name lives in a `<span>` inside `a.directory-link`. **A card with no name is skipped entirely** — a nameless row is useless downstream, and the `name` column is `NOT NULL`.

**URL absolutization:**

```python
href = link.get("href", "") if link else ""
if href and href.startswith("/"):
    href = f"{BASE}{href}"
```

B2BMap uses root-relative hrefs (`/pimaafrica-distribution`). This must become absolute, because `contact_info_collect.py` later appends `/contact-info` and fetches it directly.

**Category extraction:**

```python
for div in card.select("div.mb-1"):
    if "Business Category" in div.get_text():
        a = div.select_one("a")
        category = a.get_text(strip=True) if a else ""
        break
```

There's no dedicated class for the category, so the code scans all `div.mb-1` siblings for the one whose text contains the label, then takes the `<a>` inside it. The `fallback_category` parameter lets `parse_category` reuse this logic while forcing the category it already knows from the URL.

The yielded dict contains **all** schema fields, with later-stage fields as empty strings:

```python
"website": "", "contact": "", "price_signal": "", "score": "",
```

This keeps the `INSERT` statement in `save()` uniform — no conditional column lists.

### 4.4 `parse = parse_general` — the compatibility alias

```python
parse = parse_general
```

The function was originally named `parse`. Renaming it to `parse_general` (to distinguish it from `parse_category`) would have broken `tests/test_collect.py`, which does `from collect import parse`. The alias keeps both names valid. **Don't delete it** without updating the test.

### 4.5 `parse_category(html, category_name)` and the 7 empty categories

```python
cards = (soup.select("li.member-item")
         or soup.select("div.company-card")
         or soup.select("article"))
if not cards:
    print(f"  (empty) {category_name}: 0 suppliers listed")
    return
```

The `or` chain tries progressively more generic selectors. If none match, it logs and returns nothing rather than raising.

**This was investigated and resolved.** Fetching all 23 category pages showed **16 return cards, 7 return zero**. The 7 failing pages:

`automotive-automobile` · `chemicals` · `electronics-electrical` · `home-appliances` · `minerals-raw-materials` · `paper-printing-packaging` · `tools-hardware`

Evidence that this is **not a selector bug**:

| Signal | Failing pages | Working pages |
|---|---|---|
| HTTP status | 200 | 200 |
| Page size | ~37 KB (all 7 nearly identical) | 39–110 KB |
| `<script>` tags | 8 | 8 |
| Cards under *any* selector | 0 | 1–14 |

Identical script count rules out JS-rendered content; the uniform small size is consistent with full site chrome and no listings. **These categories genuinely have no Morocco suppliers on B2BMap.** The log message was softened from a scary "selectors need updating" warning to a neutral `(empty)` line so nobody re-investigates it.

### 4.6 `scrape_general`, `scrape_categories`, `scrape`

```python
def scrape(pages=3, include_categories=True):
    rows = scrape_general(pages=pages)
    if include_categories:
        rows.extend(scrape_categories())
    return rows
```

`scrape_general` builds page URLs (page 1 has no `?page=` param). `scrape_categories` derives a display name from each slug:

```python
category_name = slug.replace("-product-suppliers", "").replace("-", " ").title()
# "agro-agriculture-product-suppliers" -> "Agro Agriculture"
```

and catches per-URL `RequestException` so one dead category doesn't abort the other 22.

Overlap between the general listing and category pages is **expected and harmless** — `ON CONFLICT DO NOTHING` absorbs it. The only cost is a few redundant requests.

### 4.7 `save(rows)`

```python
def save(rows):
    init_schema()
    inserted = 0
    with connect() as c:
        with c.cursor() as cur:
            for row in rows:
                cur.execute("""INSERT INTO suppliers (...) VALUES (%(name)s, ...)
                               ON CONFLICT (b2bmap_url) DO NOTHING""", row)
                inserted += cur.rowcount
        c.commit()
    print(f"Inserted {inserted}/{len(rows)} suppliers into DB (dupes skipped)")
```

Uses psycopg's **named placeholders** (`%(name)s`), so the scraped dict is passed directly — no positional-argument ordering to get wrong. One `commit()` at the end makes the whole batch atomic.

---

## 5. `kerix_collect.py` — Kerix scraper

**Input:** kerix.net sitemaps + one page per company · **Output:** rows with `source = 'kerix.net'`

The larger source: 30 000+ profiles site-wide.

### 5.1 robots.txt compliance

The module docstring records that robots.txt was checked by hand and is permissive (narrow `Disallow` rules then a blanket `Allow: /`). The disallowed paths are transcribed into code:

```python
DISALLOWED_SUBSTRINGS = [
    "/login", "/addedit", "/inscription", "/editCompanies/",
    "/captcha-handler", "/logos/", "/favicon.ico", "/ads.txt",
    "/app-ads.txt", "/interstitial", "/envoyer-un-devis/",
    "/media/cache/", "KerixEmail.asp",
]

def is_allowed(url):
    if "//annuaire-entreprise" in url.split(BASE, 1)[-1]:
        return False
    return not any(bad in url for bad in DISALLOWED_SUBSTRINGS)
```

The first check handles a **double-slash** disallow pattern in the robots.txt (`/fr/*//*`). Encoding the rules in code rather than a comment means the filter is actually enforced on every URL.

### 5.2 `fetch_sitemap_urls()` — enumeration without guessing

Rather than guessing pagination, this reads the site's own sitemaps:

```python
SITEMAPS = [f"{BASE}/site_map_kerix_01.txt", f"{BASE}/site_map_kerix_02.txt"]
```

Three filters are applied per line:

```python
if not line or "/annuaire-entreprise/" not in line:
    continue                       # not a directory URL at all
if line.endswith(".html"):
    continue                       # taxonomy/category page, not a company
if not is_allowed(line):
    continue                       # robots.txt
```

The `.html` check is the key discriminator: **company pages have no extension, taxonomy pages end in `.html`**.

Then deduplication **by slug**, not by full URL:

```python
slug = u.rsplit("/", 1)[-1]
if slug in seen:
    continue
```

because the site publishes `/en/annuaire-entreprise/<slug>` and `/fr/annuaire-entreprise/<slug>` for the same company. Slug-keying keeps whichever appears first and drops the translation.

### 5.3 `parse_company_page(html, url)` — the hardest parser

This one went through **three rewrites**. Every `CHANGED:` comment in it marks a real bug found by dumping actual page text with `debug_kerix_page.py`.

**Name** — from `<h1>`. If absent, return `None` and the row is dropped.

**Labelled fields** — labels sit alone on their own line ending in `:`, value on the next line:

```python
LABELS = {
    "workforce": "employee_range",
    "turnover": "revenue_range",
    "capital": "capital",
    "trade register": "rc",
    "creation": "creation_year",
    "ice": "ice",
}

for i, line in enumerate(lines):
    key_label = line.strip().rstrip(":").lower()
    if key_label in LABELS and i + 1 < len(lines) and not data[LABELS[key_label]]:
        data[LABELS[key_label]] = lines[i + 1]
```

Three guards: `i + 1 < len(lines)` prevents an index error on a label as the final line; `not data[...]` means **first occurrence wins** if a label repeats; `rstrip(":")` handles the label with or without its colon.

**Phone** — regex for Moroccan numbers, first match wins:

```python
phones = re.findall(r"\+212[\-\s]?\d[\d\-\s]{6,}", soup.get_text(" "))
```

**Website — bug #1.** The original code grabbed any external `http` link, which picked up a **sponsor banner identical on every Kerix page**. Every supplier got the same bogus website. The fix scans only the narrow window between the `Phone number` line and `COMPANY DETAILS`:

```python
phone_idx = next((i for i, l in enumerate(lines)
                  if l.strip().lower() == "phone number"), None)
details_idx = next((i for i, l in enumerate(lines)
                    if l.strip().upper() == "COMPANY DETAILS"), None)
if phone_idx is not None and details_idx is not None:
    for line in lines[phone_idx:details_idx]:
        if line.strip().lower() == "no website":
            break
        if re.match(r"^https?://", line.strip()):
            website = line.strip()
            break
```

The `"no website"` check matters: when a company has none, that spot literally contains the text "No website", and without the guard the scan would fall through and pick up the next unrelated URL.

**Location — bug #2, fixed twice.** The address is split across several lines (street, postal code, city, a stray `-`, "Morocco"), between the **second** occurrence of the company name and an end marker:

```python
location = "Morocco"
name_positions = [i for i, l in enumerate(lines) if l == name]
end_markers = ("asking for a quote", "verified", "unverified")
end_idx = next((i for i, ln in enumerate(lines)
                if ln.strip().lower() in end_markers), None)
if len(name_positions) >= 2 and end_idx is not None:
    second_name_idx = name_positions[1]
    if end_idx > second_name_idx:
        addr_lines = [ln for ln in lines[second_name_idx + 1:end_idx] if ln != "-"]
        if addr_lines:
            location = ", ".join(addr_lines)
```

The **second** name occurrence is used because the name appears once in the header and again after the breadcrumb — the address follows the second. The first fix used `"Verified"` as the end marker; that broke on unverified listings that have no badge line at all. `"asking for a quote"` appeared in every real example, so it became the primary marker with the badges as fallback.

> Rows scraped **before** these fixes still have `location = "Morocco"`. Re-scraping them means `python delete_by_source.py kerix.net` then re-running the collector.

**The `description` field** packs three values into one string:

```python
"description": f"Effectif: {data['employee_range']} | "
               f"CA: {data['revenue_range']} | "
               f"Creation: {data['creation_year']}",
```

This is a pragmatic choice: rather than adding three columns used by one source, the data is stuffed into the existing `description` column. `price_signal.py` parses `CA:` back out of it. The coupling is documented on both sides — **if you change this format, update `price_signal.extract_turnover_dh`**.

### 5.4 `existing_external_urls()` and resume

```python
def existing_external_urls():
    init_schema()
    with connect() as c:
        with c.cursor() as cur:
            cur.execute("SELECT external_url FROM suppliers WHERE external_url IS NOT NULL")
            return {row["external_url"] for row in cur.fetchall()}
```

**One query up front**, returning a set, rather than a per-URL existence check. At 2000 URLs that's the difference between 1 round-trip and 2000.

```python
if resume:
    known = existing_external_urls()
    urls = [u for u in urls if u not in known]
```

Filtering happens **before** `limit` is applied, so `limit=150` means "150 *new* suppliers", not "the first 150 sitemap URLs, most of which I already have". Without this, re-running would make no progress at all.

---

## 6. `price_signal.py` — price bracket inference

**Input:** `suppliers.name/category/description` · **Output:** `suppliers.price_signal` ∈ {`low`, `mid`, `high`}

> ⚠️ **This is a heuristic, not real pricing data.** Neither source exposes unit prices. The module docstring says to flag this explicitly so it isn't mistaken for real pricing in the final export. Worth repeating in any presentation of the results.

### 6.1 The two-tier rule

**Tier 1 — real turnover (Kerix suppliers).** Kerix discloses turnover, which `kerix_collect` stored in `description`. Larger turnover suggests bulk/wholesale scale → lower per-unit pricing:

```python
LOW_THRESHOLD_DH = 50_000_000   # above -> "low"  (bulk/wholesale)
HIGH_THRESHOLD_DH = 5_000_000   # below -> "high" (small/boutique)
```

Round numbers on purpose — easy to explain and adjust in review.

```python
def extract_turnover_dh(description):
    m = re.search(r"CA:\s*([^|]+)", description)
    if not m:
        return None
    numbers = [int(n.replace(",", "")) for n in re.findall(r"[\d,]{4,}", m.group(1))]
    if not numbers:
        return None
    return max(numbers)   # upper bound of the disclosed range
```

- `[^|]+` stops at the `|` separator, isolating the `CA:` segment.
- `[\d,]{4,}` requires ≥4 characters, filtering out stray small numbers.
- `max(numbers)` takes the **upper bound** when the field is a range like `"10,000,000 - 50,000,000"`.

**Tier 2 — keyword fallback** (B2BMap suppliers, or Kerix listings with no turnover):

```python
text = " ".join(filter(None, [name, category, description])).lower()
if any(kw in text for kw in HIGH_KEYWORDS):
    return "high"
if any(kw in text for kw in LOW_KEYWORDS):
    return "low"
return "mid"
```

Keyword lists are bilingual (`wholesale`/`grossiste`, `luxury`/`luxe`). **`HIGH` is checked first** — "artisanal exporter" resolves to `high`, on the reasoning that a specific premium signal outweighs a generic scale signal.

### 6.2 No resume filter — deliberately

```python
cur.execute("SELECT id, name, category, description FROM suppliers")
```

Unlike other stages, this one recomputes **everything** every run. Two reasons: it makes zero external requests (pure local computation, so it's fast), and when the rule changes, previously-computed values are stale and must be recomputed rather than skipped.

Note the `UPDATE` runs per row inside the loop with a single `commit()` after — one transaction for the whole batch.

---

## 7. `contact_info_collect.py` — B2BMap contact pages

**Input:** `<b2bmap_url>/contact-info` · **Output:** rows in `contacts`

**B2BMap only.** Kerix has no equivalent page; the query filters `WHERE s.b2bmap_url IS NOT NULL`.

### 7.1 The masking discovery

This is the most important finding in the module — verified in July 2026 by fetching real pages without a session:

```
phone:    '+212669xxxxx'    ← last digits are literal "x" characters
whatsapp: '+212669xxxxx'
email:    '*'               ← a single asterisk
```

B2BMap **masks contact data for anonymous users**. The danger is that `+212669xxxxx` is shaped exactly like a phone number, so it lands in the database and passes a casual eyeball check — you'd only notice when someone tried to call it.

The filter:

```python
MASK_RE = re.compile(r"x{3,}", re.IGNORECASE)

def _looks_masked(value):
    if not value:
        return True
    v = value.strip()
    return v in ("*", "-", "") or bool(MASK_RE.search(v))
```

Three or more consecutive `x` is the signature. `{3,}` rather than `{1,}` avoids false positives on legitimate values containing an `x`.

Applied at the **end** of parsing, after the email fallbacks have had their chance:

```python
for f in ("phone", "whatsapp", "email"):
    if _looks_masked(data.get(f)):
        data.pop(f, None)
```

Fields are **removed from the dict**, not set to empty — so the upsert's `COALESCE` treats them as "no new information" rather than overwriting a good value with a blank.

**Not masked, and still useful:** `address`, `contact_person`, `city`, `state`, `country`, `zip_code`. That's why the stage is still worth running.

> Rows collected before this filter existed may still hold masked values. Cleanup:
> ```sql
> UPDATE contacts SET phone    = NULL WHERE phone    LIKE '%xxxxx%';
> UPDATE contacts SET whatsapp = NULL WHERE whatsapp LIKE '%xxxxx%';
> UPDATE contacts SET email    = NULL WHERE email    = '*';
> ```

### 7.2 `parse_contact_info(html)`

Handles **two label layouts** in one pass:

```python
for i, line in enumerate(lines):
    low = line.lower().rstrip(":").strip()
    # Layout A: label alone on a line, value on the next
    if low in CONTACT_LABELS and i + 1 < len(lines):
        data[CONTACT_LABELS[low]] = lines[i + 1]
        continue
    # Layout B: "Label: value" on one line
    m = re.match(r"([A-Za-z ]+?)\s*:\s*(.+)", line)
    if m:
        label = m.group(1).strip().lower()
        if label in CONTACT_LABELS:
            data[CONTACT_LABELS[label]] = m.group(2).strip()
```

The regex uses `+?` (non-greedy) so `"Contact Person: Mr. X (Engineer)"` splits at the **first** colon, not a later one. `CONTACT_LABELS` maps both `"email"` and `"e-mail"` to the same column.

**Email fallback chain** — three attempts in order of reliability:

```python
if not data.get("email") or _looks_masked(data.get("email")):
    data.pop("email", None)
    mailto = soup.select_one('a[href^="mailto:"]')       # 2. mailto: link
    if mailto:
        data["email"] = mailto.get("href", "").replace("mailto:", "").split("?")[0].strip()
if not data.get("email"):
    m = EMAIL_RE.search(soup.get_text(" "))              # 3. regex over text
    if m:
        data["email"] = m.group(0)
```

`.split("?")[0]` strips `?subject=...` query parameters from mailto hrefs.

### 7.3 The upsert

```sql
INSERT INTO contacts (supplier_id, contact_person, phone, ...)
VALUES (%(supplier_id)s, ...)
ON CONFLICT (supplier_id) DO UPDATE SET
    contact_person = COALESCE(EXCLUDED.contact_person, contacts.contact_person),
    phone          = COALESCE(EXCLUDED.phone, contacts.phone),
    ...
```

**`COALESCE(EXCLUDED.x, contacts.x)` is the critical detail.** `EXCLUDED` is the row that *would* have been inserted. Coalescing means: use the new value if there is one, otherwise **keep what's already stored**.

Without this, re-running the stage after a partial failure would wipe good data with `NULL`s. It also means `email_enrich.py` can fill in an email later without this stage clobbering it on a subsequent run.

This is why the Python side converts empties to `None`:

```python
params[col] = info.get(col) or None
```

`COALESCE` only treats `NULL` as absent — an empty string would overwrite.

---

## 8. `enrich.py` — Google Maps enrichment

**Input:** Google Maps via headless Chromium · **Output:** `suppliers.score`, `.website`, `.contact`

The slowest and most fragile stage — the only one needing a real browser.

### 8.1 Why Playwright

Google Maps renders results with JavaScript. `requests` + BeautifulSoup returns an empty shell. Playwright drives real Chromium, so the DOM is fully rendered before parsing.

### 8.2 `open_place(page, name, location)`

```python
query = quote_plus(f"{name} {location}")
page.goto(MAPS_URL.format(q=query), timeout=30000)
try:
    page.wait_for_selector('div[role="feed"], div[role="main"]', timeout=10000)
except Exception:
    return False
```

`hl=en` in `MAPS_URL` forces English, keeping the DOM stable regardless of the runner's locale.

The wait accepts **either** selector because Maps behaves differently depending on match confidence:

- `div[role="feed"]` — a **list** of results (ambiguous query)
- `div[role="main"]` — a **single place panel** (Maps was confident)

If a list came back, click the first card:

```python
first = page.query_selector('div[role="feed"] a.hfpxzc')
if first:
    first.click()
    try:
        page.wait_for_selector(
            'button[data-item-id="phone:tel:"], a[data-item-id="authority"], div.F7nice',
            timeout=8000)
    except Exception:
        pass
```

The second wait lists **three** selectors because not every business has all three (no phone, no website, no rating). Waiting for any one of them is enough to know the panel rendered. The bare `except: pass` is intentional — a timeout here just means the panel is sparse, and `extract()` handles missing elements gracefully.

### 8.3 `extract(page)`

```python
node = page.query_selector('div.F7nice')
if node:
    m = re.search(r"([\d.,]+)", node.inner_text() or "")
    if m:
        rating = m.group(1).replace(",", ".")
```

`div.F7nice` holds the rating. `.replace(",", ".")` normalizes European decimal commas (`4,5` → `4.5`).

```python
site = page.query_selector('a[data-item-id="authority"]')      # website
tel  = page.query_selector('button[data-item-id^="phone:tel:"]')  # phone
phone = item_id.replace("phone:tel:", "").strip()
```

These use `data-item-id` attributes rather than CSS classes. Google's class names are **obfuscated and rotate** (`F7nice` is a build artifact); `data-item-id` values are semantic and far more stable. `F7nice` is the fragile one — **if a run returns all-empty scores, check that selector first.**

Note the phone is read from the *attribute*, not the button text — the attribute holds a clean number without display formatting.

### 8.4 Why `review_count` was abandoned

`review_count` was originally a column here. It was removed after investigation with `debug_maps_place_v3.py`, tested against listings guaranteed to have thousands of reviews (Marjane). The count is **genuinely not present** in `div.F7nice`, its ancestors, or the panel's visible/aria-label text at scrape time.

This was not a regex bug — the data isn't in the DOM to extract. The column was dropped from the schema (which is what forced the view-drop dance in [§3.3](#33-init_schema-and-the-schema-string)).

There's a subtle follow-on bug worth knowing about. The resume clause used to read:

```python
WHERE (score IS NULL OR score = '') OR review_count IS NULL   # ← old, broken
```

Once `review_count` was never populated, `review_count IS NULL` was **always true**, so resume mode silently degraded into a full re-run every time. The current clause is:

```python
WHERE score IS NULL OR score = ''
```

*Lesson: when you drop a field, grep for it in resume/filter conditions.*

### 8.5 The update loop

```python
updates = {}
if rating:
    updates["score"] = rating
if website and not row["website"]:
    updates["website"] = website
if phone and not row["contact"]:
    updates["contact"] = phone

if updates:
    sets = ", ".join(f"{k} = %({k})s" for k in updates)
    cur.execute(f"UPDATE suppliers SET {sets} WHERE id = %(id)s", {**updates, "id": row["id"]})
```

**Only non-empty values are written**, and `website`/`contact` are written only if currently empty — Kerix already supplies those, and Kerix's version comes from the company's own listing, so it's treated as more authoritative than a Maps guess. `score` always overwrites, since Maps is the only source for it.

The `SET` clause is built dynamically to avoid writing columns that have no new value. Note the f-string only interpolates **column names derived from our own dict keys**, never user data — the values go through `%(...)s` placeholders, so this isn't an injection vector.

`c.commit()` runs **per row**, not per batch. That's deliberate: at 100+ minutes per run, a crash at row 400 should not roll back rows 1–399.

---

## 9. `dedup.py` — cross-source deduplication

**Input:** all suppliers · **Output:** `suppliers.duplicate_of_id` on the weaker copy

`ON CONFLICT (url) DO NOTHING` prevents **technical** duplicates (same URL twice). It cannot catch **business** duplicates — the same real company listed on both B2BMap and Kerix under different URLs. That's this stage.

### 9.1 `normalize_name(name)`

```python
text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
text = text.lower()
text = re.sub(r"[^a-z0-9\s]", " ", text)
words = [w for w in text.split() if w not in LEGAL_SUFFIXES]
return " ".join(words).strip()
```

Four steps:

1. **NFKD + ASCII fold** — `"Société"` → `"Societe"`. NFKD splits accented characters into base + combining mark; `encode("ascii", "ignore")` drops the marks.
2. **Lowercase.**
3. **Punctuation → space** — then `split()` collapses the resulting runs of whitespace.
4. **Drop legal/filler tokens:**

```python
LEGAL_SUFFIXES = ["sarl", "au", "sasu", "sas", "sa", "ste", "societe", "société",
                  "trading", "maroc", "morocco", "group", "groupe"]
```

So `"Société ATLAS TRADING S.A.R.L. AU"` and `"Atlas Trading Maroc"` both normalize to `"atlas"`.

> ⚠️ That aggressiveness is a real risk: `"maroc"`, `"group"`, and `"trading"` are common enough that two genuinely different companies can collapse to the same string. This is precisely why fuzzy matches are **not** auto-applied — see below.

### 9.2 Exact pass — auto-marked

```python
seen = {}
for r in rows:
    key = r["_norm"]
    if key in seen:
        other = seen[key]
        if other["source"] != r["source"]:      # cross-source only
            ...mark_duplicate(loser["id"], winner["id"])
    else:
        seen[key] = r
```

**Only cross-source pairs are marked.** Two same-source rows with identical normalized names are more likely two real branches of one company than a scraping artifact — and merging them would silently hide data.

Winner selection:

```python
def completeness_score(row):
    fields = ["category", "location", "website", "contact", "price_signal", "score", "email"]
    return sum(1 for f in fields if row.get(f))
```

Count of non-empty fields. On a tie, **kerix.net wins** — its rows carry turnover, employee range, and creation year, which B2BMap doesn't have.

### 9.3 Fuzzy pass — reported only, never applied

```python
ratio = SequenceMatcher(None, a["_norm"], b["_norm"]).ratio()
if ratio >= FUZZY_THRESHOLD and ratio < 1.0:
    fuzzy_candidates.append((ratio, a, b))
```

`< 1.0` excludes exact matches already handled. Results are **printed for human review, never auto-marked** — the docstring's example says it best: `"Atlas Trading"` vs `"Atlas Textile"` score high on character similarity but are different companies. Auto-merging on similarity destroys data silently; printing a list costs nothing.

> **Complexity note:** the fuzzy pass is `O(n²)` over all pairs. At ~250 suppliers that's ~31 000 comparisons — instant. At the 2000-supplier target it's ~2 million, which is still tolerable but noticeable. Beyond that, blocking (e.g. compare only within the same city or first letter) would be needed.

---

## 10. `rank.py` — ranking summary

**Input:** `ranked_suppliers` view + `suppliers` · **Output:** stdout only

The lightest stage. It **writes nothing** — the ordering already lives in the view, so this is a human-readable check that the pipeline produced sane data.

```python
cur.execute("SELECT name, category, score FROM ranked_suppliers LIMIT 10")
```

No `ORDER BY` needed — the view carries it.

Top-3-per-category uses a window function:

```sql
SELECT category, name, score FROM (
    SELECT category, name, score,
           ROW_NUMBER() OVER (
               PARTITION BY category
               ORDER BY NULLIF(score,'')::float DESC NULLS LAST
           ) AS rn
    FROM suppliers
    WHERE category IS NOT NULL AND category <> ''
) t
WHERE rn <= 3
ORDER BY category, rn
```

`ROW_NUMBER() OVER (PARTITION BY category ORDER BY ...)` numbers rows 1, 2, 3… restarting at each category. The subquery is required because **window functions can't be used in `WHERE`** — they're evaluated after it. Filtering `rn <= 3` has to happen one level up.

Printing tracks the previous category to insert a header only on change:

```python
if row["category"] != current:
    current = row["category"]
    print(f"\n  {current}")
```

This works because the SQL already sorted by category — rows of the same category are guaranteed contiguous.

---

## 11. `export.py` — the CSV deliverable

**Input:** `ranked_suppliers` · **Output:** `data/ranked/all.csv` + one CSV per category

The Definition-of-Done artifact from the original brief.

### 11.1 `fetch_rows()`

```python
cur.execute("SELECT * FROM ranked_suppliers WHERE duplicate_of_id IS NULL")
```

The `WHERE` is what makes dedup meaningful — flagged rows stay in the database for review but never reach the deliverable.

### 11.2 `draft_outreach(row)`

Builds a French outreach template per supplier:

```python
contact_person = row.get("contact_person")
greeting = f"Bonjour {contact_person}," if contact_person else "Bonjour,"
```

Personalized when a contact name exists, generic otherwise. Fallbacks throughout (`name or "there"`, `category or "your products"`) guarantee a sentence that reads correctly even on a sparse row.

> This is a **draft**, per the project's ground rules: the tool never sends anything. A human reviews and sends.

### 11.3 `to_export_row(row)`

Flattens the view into the CSV shape, with one notable merge:

```python
"contact": row.get("contact") or row.get("contact_phone") or "",
```

`contact` is the Maps phone, `contact_phone` the B2BMap one (renamed in the view to avoid the collision). The export prefers Maps, falls back to B2BMap. Every field uses `or ""` so `None` never renders as the literal string `"None"`.

### 11.4 `write_csv(path, rows)`

```python
os.makedirs(os.path.dirname(path), exist_ok=True)
with open(path, "w", newline="", encoding="utf-8-sig") as f:
```

Two details that matter:

- **`newline=""`** — required by the `csv` module on Windows. Without it, every row is separated by a blank line, because Python's newline translation and `csv`'s own `\r\n` both apply.
- **`encoding="utf-8-sig"`** — writes a UTF-8 BOM. Excel assumes the legacy system codepage for a BOM-less UTF-8 file, mangling accented characters (`Société` → `SociÃ©tÃ©`). The BOM makes Excel read it correctly. Since the deliverable is opened in Excel by non-technical users, this is the right default.

### 11.5 Category splitting

```python
by_category = {}
for r, export_r in zip(rows, export_rows):
    slug = slugify(r.get("category"))
    by_category.setdefault(slug, []).append(export_r)
```

`zip` pairs raw rows with formatted ones so grouping reads the original category while writing the export shape.

```python
def slugify(text):
    text = (text or "uncategorized").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text or "uncategorized"
```

`"Machinery & Industrial Supplies"` → `"machinery-industrial-supplies"`. The trailing `.strip("-")` removes leading/trailing hyphens from punctuation at the edges; the final `or "uncategorized"` catches a category that was *entirely* punctuation and reduced to an empty string — which would otherwise produce a file named `.csv`.

---

## 12. `email_enrich.py` — standalone email hunter

**Not part of `run_all.py`.** Run manually: `python email_enrich.py`

Excluded from the automatic sequence because it makes **up to 7 requests per supplier** — roughly 20–30 minutes at 500 suppliers, far more at full volume. That cost isn't justified on every pipeline run.

### 12.1 Scope limits

```python
CONTACT_PATHS = ["", "contact", "contact-us", "contactez-nous",
                 "mentions-legales", "about", "a-propos"]
```

Homepage plus six common contact paths (French and English). **This is not a crawler** — it never follows links, only tries this fixed list, and stops at the first email found.

The docstring is explicit about why: robots.txt can't be checked up front for every individual company site (unlike b2bmap.com and kerix.net, checked once each). Staying shallow keeps the footprint equivalent to what a human would check by hand.

### 12.2 `extract_email(html)`

```python
JUNK_DOMAINS = ("example.com", "sentry.io", "wixpress.com", "godaddy.com")
```

Filters addresses that come from site infrastructure rather than the business — error trackers, site builders, and placeholder domains that leak into page text via JS/CSS.

`mailto:` links are tried first (an explicit, intentional address), then a regex over visible text.

### 12.3 `find_email_on_site(base_url)`

```python
parsed = urlparse(base_url if "://" in base_url else f"https://{base_url}")
root = f"{parsed.scheme}://{parsed.netloc}"
```

Handles stored websites with or without a scheme. Rebuilding from `scheme` + `netloc` discards any path, so paths are always joined onto the domain root.

```python
if r.status_code != 200:
    continue
```

Note it does **not** use `raise_for_status()` here — a 404 on `/contact` is expected and should quietly move to the next candidate path.

### 12.4 The write

```sql
INSERT INTO contacts (supplier_id, email) VALUES (%s, %s)
ON CONFLICT (supplier_id) DO UPDATE SET
    email = COALESCE(contacts.email, EXCLUDED.email)
```

Note the argument order versus [§7.3](#73-the-upsert): here it's `COALESCE(contacts.email, EXCLUDED.email)` — **existing value first**. This stage never overwrites an email already found by a more authoritative source; it only fills genuine blanks.

---

## 13. `run_all.py` — local orchestrator

```python
def stage(name, fn):
    print(f"\n=== {name} ===")
    t0 = time.time()
    fn()
    print(f"=== {name} done in {time.time() - t0:.1f}s ===")
```

A thin wrapper adding a banner and timing to each stage. No error handling — **any exception aborts the run**, which is correct: later stages read what earlier ones wrote, so continuing past a failure produces garbage.

```python
stage("collect (b2bmap)", lambda: collect.save(collect.scrape(pages=3, include_categories=True)))
stage("collect (kerix)", lambda: kerix_collect.save(kerix_collect.scrape(limit=1950)))
stage("price_signal", price_signal.main)
stage("contact-info", lambda: contact_info_collect.main(resume=True))
stage("enrich", lambda: enrich.main(resume=True))
stage("rank", rank.main)
stage("dedup", dedup.main)
stage("export", export.main)
```

Stages taking arguments are wrapped in `lambda`; the rest pass `main` directly. `limit=1950` is the local Kerix ceiling (CI uses 150 — see [§17](#17-ci-pipeline)).

---

## 14. Airflow DAG

`airflow/dags/supplier_pipeline.py` reproduces `run_all.py` as a DAG, adding retries, per-task logs, execution history, and a UI trigger.

```
collect_b2bmap ─┐
                ├──▶ price_signal ──▶ contact_info ──▶ enrich ──▶ dedup ──▶ rank ──▶ export
collect_kerix  ─┘
```

### 14.1 Dependency syntax

```python
[t_collect_b2bmap, t_collect_kerix] >> t_price_signal
t_price_signal >> t_contact_info >> t_enrich >> t_dedup >> t_rank >> t_export
```

`>>` sets downstream dependency. A **list** on the left means both must succeed before the next task starts — which is how the two collectors fan out in parallel.

**Parallel collection is safe** because the two collectors write disjoint natural keys (`b2bmap_url` vs `external_url`) and both use `ON CONFLICT DO NOTHING`. Concurrent inserts can't corrupt each other.

### 14.2 DAG-level settings

```python
schedule=None,          # manual trigger only
catchup=False,
max_active_runs=1,
```

- **`schedule=None`** — the pipeline hits real websites and takes 1–2 h at full volume. It should not run on a cron without someone deciding to. Change to `'@weekly'` if that becomes desirable.
- **`max_active_runs=1`** — two concurrent runs would mean two enrich tasks hammering Google Maps simultaneously, which is a near-guaranteed CAPTCHA.
- **`catchup=False`** — no backfilling of missed intervals. This pipeline scrapes *current* state; there is no historical run to reconstruct.

```python
default_args = {"retries": 1, "retry_delay": timedelta(minutes=5)}
```

One retry, because the common failure here is transient (timeout, rate limit). Combined with each stage's own resume logic, a retry resumes rather than restarting.

### 14.3 Per-task timeouts

```python
execution_timeout=timedelta(minutes=15)    # collect_b2bmap
execution_timeout=timedelta(minutes=60)    # collect_kerix
execution_timeout=timedelta(minutes=20)    # contact_info
execution_timeout=timedelta(minutes=120)   # enrich
execution_timeout=timedelta(minutes=5)     # price_signal, dedup, rank, export
```

Sized to each stage's real cost — mirroring the CI job budgets. A stage exceeding its budget is a symptom (CAPTCHA loop, hung request), not just slowness.

### 14.4 Module-level constants

```python
KERIX_LIMIT = 1950
COLLECT_PAGES = 3

def _collect_b2bmap():
    collect.save(collect.scrape(pages=COLLECT_PAGES, include_categories=True))
```

Named functions rather than `lambda`s, and constants outside `default_args`. Airflow **re-parses the DAG file constantly**, so anything closing over parse-time state is a subtle bug source. Plain module-level functions avoid that.

---

## 15. Docker & compose profiles

### 15.1 `Dockerfile` (the `app` service)

```dockerfile
FROM mcr.microsoft.com/playwright/python:v1.48.0-jammy
```

Microsoft's official Playwright image — Chromium and all its system libraries pre-installed. Building from `python:3.12-slim` would mean hand-installing ~20 shared libraries.

```dockerfile
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
```

`requirements.txt` is copied and installed **before** the rest of the code. Docker caches layers: editing a `.py` file invalidates only the final `COPY`, so dependencies aren't reinstalled on every code change.

### 15.2 `airflow/Dockerfile`

```dockerfile
FROM apache/airflow:2.10.4-python3.12
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libnss3 libnspr4 ...
USER airflow
RUN pip install --no-cache-dir -r /tmp/requirements.txt && playwright install chromium
```

The inverse of the `app` image: Airflow is the base, and Playwright is added. `USER root` for `apt-get`, then **back to `airflow`** — Airflow refuses to run as root, and pip installs must land in the airflow user's environment.

```dockerfile
COPY --chown=airflow:root collect.py contact_info_collect.py ... /opt/airflow/project/
ENV PYTHONPATH=/opt/airflow/project
```

Only pipeline modules are copied (not tests/docs/data), and `PYTHONPATH` makes them importable from any DAG. The DAG files themselves are **mounted at runtime**, so editing a DAG doesn't require an image rebuild.

### 15.3 Compose profiles

| Command | Services |
|---|---|
| `docker compose up` | `db` + `app` |
| `docker compose --profile airflow up` | `db` + `airflow-db` + `airflow` |
| `docker compose --profile monitoring up` | `db` + `grafana` |
| `docker compose --profile airflow --profile monitoring up` | everything |

Services with a `profiles:` key start **only** when that profile is requested. `db` and `app` have none, so they're the default.

**Health-gated startup:**

```yaml
depends_on:
  db:
    condition: service_healthy
```

with

```yaml
healthcheck:
  test: ["CMD-SHELL", "pg_isready -U postgres -d suppliers"]
  interval: 3s
  retries: 20
```

Plain `depends_on` waits only for the container to *start*, not for Postgres to accept connections — a classic race where the app crashes on connection refused. `condition: service_healthy` waits for `pg_isready` to actually pass.

**Separate databases:** Airflow gets its own `airflow-db`. Mixing Airflow's metadata tables into the suppliers database would make both harder to reason about, back up, and reset.

**Named volumes** (`pgdata`, `airflow_pgdata`, `grafana_data`) persist data across `docker compose down`. Use `down -v` to wipe.

---

## 16. Grafana monitoring

`docker compose --profile monitoring up` → http://localhost:3000 (admin/admin)

Everything is **provisioned from files** — no manual UI setup, and the config is version-controlled.

### 16.1 Provisioning

`grafana/provisioning/datasources/postgres.yml` declares the datasource (`uid: suppliers-pg`) pointing at `db:5432`. Postgres support is built into Grafana; no plugin needed.

`grafana/provisioning/dashboards/dashboards.yml` tells Grafana to load any JSON in `/var/lib/grafana/dashboards`, mounted read-only from `./grafana/dashboards`.

The fixed `uid` matters: every panel references `{"type": "postgres", "uid": "suppliers-pg"}`. Without a pinned uid Grafana generates a random one and the dashboard's references break.

### 16.2 What the dashboard shows

The dashboard answers **"is the data any good?"**, not "is the service up" — this is a batch pipeline, so coverage and composition are the meaningful signals.

| Panels | Content |
|---|---|
| 4 stat tiles | Total deduplicated, per-source counts, duplicates flagged |
| 4 gauges | Website / email / phone / score coverage % |
| 2 bar gauges | Top-15 categories, rating distribution |
| 2 tables | Coverage by source, top-25 rated |

Every panel except the duplicates tile filters `duplicate_of_id IS NULL`, so the numbers match what actually reaches the export.

The **coverage by source** table is the most diagnostically useful: the gauges tell you a rate is low, that table tells you *which source* is responsible.

### 16.3 Color choices — please don't undo these

- **Source colors** are categorical slots: blue `#3987e5`, orange `#d95926`. Validated at **ΔE 26.8 under protanopia** against Grafana's dark panel surface (`#181b1f`) — comfortably above the ΔE 8 threshold.
- **Gauge thresholds** use the reserved status palette: `#d03b3b` (critical) / `#fab219` (warning) / `#0ca30c` (good), at 40% and 70%. All clear 3:1 contrast on that surface.
- **Single-series panels use one hue**, never a rainbow.

Two rules if you add a panel: keep the source→color mapping **stable** (a filter that repaints the surviving series makes the dashboard actively misleading), and don't reuse status colors for a data series.

### 16.4 A note on the SQL

Every query casts defensively, because `score` is `TEXT`:

```sql
NULLIF(score, '')::float
ROUND(100.0 * COUNT(*) FILTER (WHERE ...) / NULLIF(COUNT(*), 0), 1)
```

- `NULLIF(score,'')` prevents `''::float` errors.
- `NULLIF(COUNT(*), 0)` prevents division by zero on an empty database — yielding `NULL` (renders as "No data") instead of a failed panel.
- `100.0` (not `100`) forces numeric division; integer division would truncate every percentage to 0 or 100.
- `COUNT(*) FILTER (WHERE ...)` is Postgres's conditional aggregate — cleaner than `SUM(CASE WHEN ... THEN 1 ELSE 0 END)`.

---

## 17. CI pipeline

`.github/workflows/ci.yml`, on every push to `master` and every PR.

### 17.1 Why it's a DAG

The pipeline originally ran as **one job with a 20-minute timeout**. Enrichment alone takes 90+ minutes against real Google Maps, so the job timed out on essentially every run.

It's now split so each stage gets a budget sized to its real cost:

```
airflow-dag-check   (independent, parallel)
lint-and-test       (fast gate)
     ▼
collect       b2bmap + kerix + price_signal      60 min
     ▼
contact-info                                     20 min
     ▼
enrich        Playwright — the heavy one        120 min
     ▼
finalize      dedup + rank + export              15 min
```

### 17.2 Chaining database state between jobs

Each job gets a **fresh** Postgres service container — GitHub Actions services don't persist across jobs. State is passed explicitly:

```yaml
- name: Dump DB
  if: always()
  run: pg_dump -h localhost -U postgres suppliers > suppliers.sql
- name: Upload DB snapshot
  if: always()
  uses: actions/upload-artifact@v4
  with:
    name: db-after-collect
    path: suppliers.sql
```

and in the next job:

```yaml
- name: Restore previous DB snapshot
  uses: actions/download-artifact@v4
  with:
    name: db-after-contact-info
- name: psql restore
  run: psql -h localhost -U postgres -d suppliers -f suppliers.sql
```

**`if: always()`** on the dump steps is deliberate — when a stage fails, the partial state is exactly what you need to debug it, so the artifact uploads regardless.

**Why serialized, not parallel:** `contact-info` and `enrich` mutate the same database (different tables). Running them in parallel would produce two divergent `pg_dump` files with no clean way to merge them. Serial keeps it simple. This is also why splitting `collect` into two parallel jobs isn't trivial despite the two collectors being logically independent — they'd both need to write into the same restored snapshot.

### 17.3 `KERIX_CI_LIMIT`

```yaml
env:
  KERIX_CI_LIMIT: "150"
```

150 instead of the local 1950. Enough to exercise the pipeline end-to-end without paying a 30-minute scrape on every PR.

### 17.4 `airflow-dag-check`

```python
from airflow.models.dagbag import DagBag
bag = DagBag(dag_folder="airflow/dags", include_examples=False)
if bag.import_errors:
    ...
    raise SystemExit("DAG import errors")
if not bag.dags:
    raise SystemExit("No DAGs found under airflow/dags/")
```

A real `DagBag` parse — catching import errors, syntax errors, and circular dependencies. The `not bag.dags` check catches a wrong `dag_folder` path, which would otherwise pass vacuously.

Deliberately **independent** (no `needs:`): a broken DAG shouldn't block the scraping pipeline, and a scraping failure shouldn't hide a DAG error. Airflow is installed only in this job (~200 MB of wheels) to keep `lint-and-test` fast.

### 17.5 Config validation

A step in `lint-and-test` checks structure with **no extra dependencies**: expected compose services exist, all provisioning YAML parses, every dashboard panel has a title, SQL parens balance, and every panel's datasource `uid` actually exists in the provisioned datasources. That last check catches the most likely silent breakage — a renamed datasource leaving panels pointing at nothing.

### 17.6 The pytest exit-code-5 handler

```bash
set +e
pytest -q
code=$?
if [ $code -eq 5 ]; then exit 0; fi
exit $code
```

Pytest exits **5** for "no tests collected". Early in the project that was a legitimate state, and a bare `pytest` would fail the build. Real test failures still propagate.

---

## 18. Tests

`pytest -q` — currently 10 tests, all pure-function parser tests.

| File | Covers |
|---|---|
| `tests/test_collect.py` | `parse()` on synthetic HTML: schema shape, nameless cards skipped, location fallback, URL absolutization |
| `tests/test_contact_info_collect.py` | `parse_contact_info()` on `<table>` and `<dl>` layouts, email fallbacks, mask filtering, HTTP-error handling |

### 18.1 What is and isn't tested — and why

Tested: **pure parsers.** Given HTML, produce a dict. No network, no database, no browser — fast and deterministic.

Not unit-tested: Playwright interaction and database code. Both need real infrastructure; the CI `pipeline` jobs exercise them end-to-end against a real Postgres and a real browser. Mocking them would mostly assert that the mocks were called.

### 18.2 `conftest.py`

```python
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
```

Adds the repo root to `sys.path` so tests can `import collect` while living in `tests/`.

### 18.3 The masking regression test

```python
def test_parse_contact_info_drops_masked_phone_whatsapp_email():
    data = parse_contact_info(MASKED_HTML)
    assert "phone" not in data
    assert "whatsapp" not in data
    assert "email" not in data
    assert data["contact_person"] == "Mr. X"      # non-masked fields survive
    assert data["address"] == "293 Boulevard, Casablanca"
```

Locks in the B2BMap masking behavior from [§7.1](#71-the-masking-discovery). It asserts both halves: masked fields are dropped **and** clean fields are preserved. Without the second half, a bug that dropped everything would still pass.

---

## 19. Diagnostic utilities

Not part of the pipeline. Built to answer specific questions during development.

| Script | Use |
|---|---|
| `delete_by_source.py <source>` | Delete all suppliers from one source. `ON DELETE CASCADE` cleans up their contacts rows. Use before re-scraping after a parser fix. |
| `list_by_source.py <source>` | Print a few suppliers with key fields, for eyeballing data quality. |
| `count_suppliers.py` | Row counts per source. |
| `debug_kerix_page.py <url>` | Dump a Kerix page line by line with `repr()`, revealing invisible characters. |
| `debug_maps_place.py "<name>" "<place>"` | Dump HTML around the Google Maps rating block. |

**Use these before changing a parser.** Every parser bug in this project came from guessing at structure instead of dumping it. `repr()` in `debug_kerix_page.py` exists specifically because non-breaking spaces and zero-width characters are invisible in normal output and silently break string comparisons.

---

## 20. Troubleshooting

### Enrichment returns empty scores for everything

Two likely causes, in order:

1. **Google served CAPTCHAs.** Common from GitHub-runner IPs. Symptom: consistently empty across all rows, often with timeout messages.
2. **The `div.F7nice` selector changed.** Google's class names are build artifacts and do rotate. Verify with `debug_maps_place.py "Marjane" "Casablanca"` — a business certain to have a rating.

Because resume mode skips rows that already have a score, re-running after a CAPTCHA-hit run picks up where it stopped.

### A B2BMap category logs `(empty)`

Expected for 7 of 23 categories. See [§4.5](#45-parse_categoryhtml-category_name-and-the-7-empty-categories) — investigated and confirmed genuinely empty, not a selector bug.

### Kerix suppliers all have `location = "Morocco"`

Those rows were scraped before the location parser was fixed. `"Morocco"` is the fallback default. Fix:

```bash
python delete_by_source.py kerix.net
python kerix_collect.py
```

### Phone numbers ending in `xxxxx`

B2BMap's anonymous-user mask ([§7.1](#71-the-masking-discovery)). Current code filters them; rows collected earlier may still hold them. Clean with the `UPDATE` statements in that section.

### `cannot drop columns from view`

You tried `CREATE OR REPLACE VIEW` while removing a column. Drop the view first, then the column, then recreate — see [§3.3](#33-init_schema-and-the-schema-string).

### A stage times out in CI

Check whether it's genuinely slow or stuck. `enrich` at 120 minutes usually means CAPTCHA retry loops, not real work. Lower `KERIX_CI_LIMIT` or raise the job's `timeout-minutes`.

### `docker compose up` says connection refused

Postgres wasn't ready. The `condition: service_healthy` gate should prevent this — verify the `healthcheck` block is present on `db` and that the app service actually declares `depends_on` with that condition.

### Excel shows `SociÃ©tÃ©` in the CSV

The BOM is missing. `export.py` writes `encoding="utf-8-sig"` for exactly this reason — check that it hasn't been changed to plain `utf-8`.
