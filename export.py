"""
Stage: export -- the missing final step. Reads the `ranked_suppliers`
view (already sorted by score, defined in db.py) and writes clean CSVs a
human can actually open and act on, plus a draft outreach message per
supplier (per the original brief's Definition of Done -- this was never
implemented by any prior stage).

Output:
  data/ranked/all.csv                -- every supplier, best-to-worst
  data/ranked/<category-slug>.csv    -- one file per category

The outreach message is a template, not personalized copywriting -- it's
meant as a starting point a human edits before sending, per the project's
ground rules ("drafts only, a human always sends").
"""
import csv
import hashlib
import os
import re

from db import connect, init_schema

OUT_DIR = os.path.join("data", "ranked")


MAX_SLUG_LEN = 60
# CHANGED: some Kerix listings have 'category' filled with a full
# description ("AB Location is a Moroccan company specializing in...")
# instead of a short category name. Previously each of these produced
# its OWN file (unique truncated text + hash), burying real category
# files under hundreds of one-supplier files.
#
# FIX v2: rather than dumping every long description into one generic
# bucket (which hid genuinely high-scoring suppliers from the category
# file a commercial user would actually open, e.g. a great textile
# supplier missing from textiles-leather-jute.csv), search the
# description for keywords matching the 22 known categories already
# used for B2BMap (see collect.py CATEGORY_SLUGS) and file the supplier
# under that real category when a keyword match is found. Only
# descriptions that match NO known category fall back to the generic
# bucket -- a much smaller, more honest "genuinely uncategorized" pile.
DESCRIPTION_WORD_THRESHOLD = 8

# category slug -> keywords to look for in a free-text description.
# Slugs match collect.py's CATEGORY_SLUGS (minus "-product-suppliers")
# so B2BMap and Kerix suppliers end up in the same-named files.
CATEGORY_KEYWORDS = {
    "agro-agriculture": ["agriculture", "agricultural", "farming", "crop", "produce"],
    "apparel-fashion": ["apparel", "fashion", "clothing", "garment", "textile wear"],
    "arts-crafts-gifts": ["craft", "handicraft", "artisan", "gift", "souvenir"],
    "automotive-automobile": ["automotive", "automobile", "vehicle", "car parts"],
    "chemicals": ["chemical", "chemicals"],
    "computer-it": ["computer", "software", "it solutions", "information technology"],
    "construction-real-estate": ["construction", "real estate", "building", "civil engineering"],
    "electronics-electrical": ["electronic", "electrical"],
    "energy-power": ["energy", "power", "solar", "renewable"],
    "food-beverage": ["food", "beverage", "olive", "agri-food", "dairy"],
    "furniture-decor": ["furniture", "decor", "interior design"],
    "health-medical": ["health", "medical", "pharmaceutical", "hospital"],
    "home-appliances": ["home appliance", "household appliance"],
    "lights-lighting": ["lighting", "lights"],
    "machinery-industrial": ["machinery", "industrial equipment", "manufacturing"],
    "minerals-raw-materials": ["minerals", "raw material", "mining"],
    "office": ["office supplies", "office equipment"],
    "paper-printing-packaging": ["printing", "packaging", "paper"],
    "rubber-plastic": ["rubber", "plastic"],
    "security-protection": ["security", "surveillance", "protection"],
    "sports-entertainment": ["sports", "entertainment", "leisure"],
    "textiles-leather-jute": ["textile", "leather", "jute", "fabric"],
    "tools-hardware": ["tools", "hardware", "pylons", "metal structures", "telecommunications masts"],
}


def slugify(text):
    text = (text or "uncategorized").strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    text = text or "uncategorized"
    if len(text) > MAX_SLUG_LEN:
        digest = hashlib.md5(text.encode()).hexdigest()[:8]
        text = text[:MAX_SLUG_LEN].rstrip("-") + "-" + digest
    return text


def category_group_key(raw_category):
    """Return the slug used to GROUP suppliers into files. Short,
    clean category names (most B2BMap suppliers, well-filled Kerix
    listings) are slugified directly. Long free-text descriptions
    (common on Kerix) are matched against CATEGORY_KEYWORDS first --
    only genuinely unmatched descriptions fall into the generic
    'kerix-non-classes' bucket. The full/original category text is
    still kept as-is in the CSV content itself; this only affects
    which FILE a row lands in."""
    text = (raw_category or "").strip()
    if not text:
        return "uncategorized"

    word_count = len(text.split())
    if word_count <= DESCRIPTION_WORD_THRESHOLD:
        return slugify(text)

    lower = text.lower()
    for slug, keywords in CATEGORY_KEYWORDS.items():
        if any(kw in lower for kw in keywords):
            return slug

    return "kerix-non-classes"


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
    "name", "category", "location", "website", "contact", "email",
    "price_signal", "score", "source", "b2bmap_url",
    "external_url", "outreach_draft",
]


def fetch_rows():
    init_schema()
    with connect() as c:
        with c.cursor() as cur:
            # CHANGED: exclude rows marked as duplicates by dedup.py --
            # they stay in the DB for review, but shouldn't appear
            # twice in the final export.
            cur.execute(
                "SELECT * FROM ranked_suppliers WHERE duplicate_of_id IS NULL"
            )
            return cur.fetchall()


def to_export_row(row):
    return {
        "name": row.get("name") or "",
        "category": row.get("category") or "",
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
    export_rows = [to_export_row(r) for r in rows]

    all_path = os.path.join(OUT_DIR, "all.csv")
    write_csv(all_path, export_rows)
    print(f"Wrote {len(export_rows)} suppliers to {all_path}")

    by_category = {}
    for r, export_r in zip(rows, export_rows):
        slug = category_group_key(r.get("category"))
        by_category.setdefault(slug, []).append(export_r)

    for slug, cat_rows in by_category.items():
        path = os.path.join(OUT_DIR, f"{slug}.csv")
        write_csv(path, cat_rows)
        print(f"Wrote {len(cat_rows)} suppliers to {path}")

    print(f"\nExport complete: {len(export_rows)} suppliers across "
          f"{len(by_category)} category files, in {OUT_DIR}/")


if __name__ == "__main__":
    main()
