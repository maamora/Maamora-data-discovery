"""
Stage: export -- the missing final step. Reads the `ranked_suppliers`
view (already sorted by score, defined in db.py) and writes clean CSVs a
human can actually open and act on, plus a draft outreach message per
supplier (per the original brief's Definition of Done -- this was never
implemented by any prior stage).

Output:
  data/ranked/all.csv                    -- every supplier, best-to-worst
  data/ranked/<maamora_category>.csv     -- one file per Maamora vertical
                                             (Books, Toys & Baby, Clothes,
                                             Electronics... computed by
                                             filter_suppliers.py, run that
                                             stage first)

The outreach message is a template, not personalized copywriting -- it's
meant as a starting point a human edits before sending, per the project's
ground rules ("drafts only, a human always sends").
"""
import csv
import os

from db import connect, init_schema

OUT_DIR = os.path.join("data", "ranked")


def draft_outreach(row):
    name = row.get("name") or "there"
    category = row.get("category") or "your products"
    contact_person = row.get("contact_person")
    greeting = f"Bonjour {contact_person}," if contact_person else "Bonjour,"
    return (
        f"{greeting}\n\n"
        f"Nous avons trouvé {name} en recherchant des fournisseurs pour "
        f"{category}, et votre profil correspond à ce que nous recherchons.\n\n"
        f"Seriez-vous disponible pour échanger sur une éventuelle "
        f"collaboration ? Nous serions ravis d'en savoir plus sur vos "
        f"produits/services et vos conditions.\n\n"
        f"Cordialement,"
    )


FIELDNAMES = [
    "name", "category", "maamora_category", "location",
    "website", "contact", "email", "price_signal", "score", "source",
    "b2bmap_url", "external_url", "outreach_draft",
]


def fetch_rows():
    init_schema()
    with connect() as c:
        with c.cursor() as cur:
            # CHANGED: exclude rows marked as duplicates by dedup.py,
            # and suppliers explicitly marked unsuitable by
            # filter_suppliers.py (too large, known big brand, or
            # unreachable). COALESCE(..., TRUE) means rows not yet
            # evaluated (NULL) are kept rather than silently dropped
            # if filter_suppliers.py hasn't been run yet.
            cur.execute(
                """
                SELECT * FROM ranked_suppliers
                WHERE duplicate_of_id IS NULL
                  AND COALESCE(suitable_supplier, TRUE) = TRUE
                """
            )
            return cur.fetchall()


def to_export_row(row):
    return {
        "name": row.get("name") or "",
        "category": row.get("category") or "",
        # CHANGED: added -- makes the filtering decision auditable
        # directly in the CSV, instead of being invisible/only checkable
        # in pgAdmin. Answers "why is this supplier in this file?".
        "maamora_category": row.get("maamora_category") or "",
        "location": row.get("location") or "",
        "website": row.get("website") or "",
        "contact": row.get("contact") or row.get("contact_phone") or "",
        "email": row.get("email") or "",
        "price_signal": row.get("price_signal") or "",
        "score": row.get("score") or "",
        "source": row.get("source") or "",
        "b2bmap_url": row.get("b2bmap_url") or "",
        "external_url": row.get("external_url") or "",
        "outreach_draft": draft_outreach(row),
    }


def write_csv(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)


def main():
    rows = fetch_rows()

    # CHANGED: explicit, impossible-to-miss warning if filter_suppliers.py
    # was never run (or run on stale data) -- prevents silently exporting
    # everyone unfiltered via the COALESCE safety net in fetch_rows()
    # without the person realizing it. This was reported as "nothing got
    # filtered" -- most likely cause: this stage ran out of order.
    unevaluated = sum(1 for r in rows if r.get("suitable_supplier") is None)
    if unevaluated > 0:
        print(f"\n{'!' * 60}")
        print(f"WARNING: {unevaluated}/{len(rows)} suppliers have never been "
              f"evaluated by filter_suppliers.py (suitable_supplier is NULL).")
        print("They are being INCLUDED UNFILTERED in this export.")
        print("Run 'python filter_suppliers.py' BEFORE export.py, then re-run "
              "export.py, to apply the size/relevance/contactability filter.")
        print(f"{'!' * 60}\n")

    export_rows = [to_export_row(r) for r in rows]

    all_path = os.path.join(OUT_DIR, "all.csv")
    write_csv(all_path, export_rows)
    print(f"Wrote {len(export_rows)} suppliers to {all_path}")

    by_category = {}
    for r, export_r in zip(rows, export_rows):
        # CHANGED: use maamora_category directly -- it's already computed
        # by filter_suppliers.py and stored in the DB, scoped to
        # Maamora's actual 12 product verticals (Books, Toys & Baby,
        # Clothes, Electronics...). Previously this called
        # category_group_key(r.get("category")), a SEPARATE, never-
        # synced classifier based on B2BMap's old 22 generic B2B
        # categories -- the two systems disagreed, and the fallback to
        # slugify() on raw text produced one file per unique short
        # category string (dozens of one-supplier files).
        # suitable_supplier=TRUE guarantees maamora_category is set (see
        # filter_suppliers.py's is_suitable()); the "uncategorized"
        # fallback only fires for rows filter_suppliers.py never
        # evaluated (kept in the export via the COALESCE safety net in
        # fetch_rows()).
        slug = r.get("maamora_category") or "uncategorized-not-yet-filtered"
        by_category.setdefault(slug, []).append(export_r)

    for slug, cat_rows in by_category.items():
        path = os.path.join(OUT_DIR, f"{slug}.csv")
        write_csv(path, cat_rows)
        print(f"Wrote {len(cat_rows)} suppliers to {path}")

    print(f"\nExport complete: {len(export_rows)} suppliers across "
          f"{len(by_category)} category files, in {OUT_DIR}/")


if __name__ == "__main__":
    main()
