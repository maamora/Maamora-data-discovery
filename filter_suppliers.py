"""
Stage: filter_suppliers -- fills suppliers.suitable_supplier (TRUE/FALSE)
and suppliers.maamora_category, answering "can Maamora realistically
contact and work with this supplier, and does it even sell something
Maamora's catalog needs?" rather than just "does this company exist on
a directory?".

Feedback from the encadrant after the first demo, two distinct points:
  (a) The export contained large multinational corporations (BMW,
      Mercedes...) alongside real SME prospects -- not actionable,
      since Maamora can't realistically approach a multinational the
      way it could a local SME/wholesaler.
  (b) The export also contained companies with NO relation to what
      Maamora sells -- law firms, insurers, actuaries, industrial
      machinery suppliers, etc. -- because B2BMap/Kerix are generic
      B2B directories, not scoped to Maamora's actual catalog.

Maamora (maamora.ma) is a Moroccan group-buying marketplace selling
consumer goods. Its own site lists these exact categories: Books, Toys
& Baby, Clothes, Electronics, Home Decor, Pets, Health & Beauty,
Sports, Jewelry, Gaming Accessories, Food, Cars (accessories). Its
site metadata also explicitly targets "wholesale/manufacturer FMCG/
distribution" in Morocco -- i.e. it wants manufacturers, wholesalers,
and distributors of consumer goods in those verticals, not B2B service
providers (legal, insurance, actuarial, consulting) or heavy industrial
suppliers (machinery, minerals, chemicals-for-industry).

Four criteria, ALL of which must pass for a supplier to be marked
suitable:

  1. RELEVANCE (new): the supplier's activity must match one of
     Maamora's actual product verticals (keyword-matched against
     name/category/description). No match -> excluded outright,
     regardless of size or contactability -- a perfectly reachable,
     SME-sized law firm is still not a useful "supplier" for a
     consumer-goods marketplace.
  2. SIZE (Kerix only, real data): workforce or turnover above an SME
     threshold -> too large to be a realistic outreach target.
     Thresholds are a judgment call, not a legal definition -- flagged
     for the encadrant to adjust if needed.
  3. KNOWN LARGE BRAND (fallback for B2BMap, which has no size data):
     name matches a short list of well-known multinational brands.
     This list is necessarily incomplete -- a heuristic safety net,
     not a real database of company sizes.
  4. CONTACTABILITY: no phone AND no email on file -- unreachable
     regardless of relevance/size, so not actionable either way.

Usage:
    python filter_suppliers.py
"""
import re
import unicodedata

from db import connect, init_schema

# SME cutoff, loosely aligned with the EU/common definition of a
# "large enterprise" (250+ employees). Deliberately a round, defensible
# number -- same spirit as price_signal.py's thresholds.
MAX_EMPLOYEES = 250
MAX_TURNOVER_DH = 200_000_000  # 200 million Dh

# CHANGED: known-large-brand fallback for B2BMap, which never
# discloses workforce/turnover. This list is intentionally short and
# will miss many multinationals -- it's a safety net for the most
# obvious cases (car makers, global FMCG brands...), not a complete
# filter. Expand as more false positives are found.
KNOWN_LARGE_BRANDS = [
    "bmw", "mercedes", "mercedes-benz", "audi", "volkswagen", "toyota",
    "renault", "peugeot", "citroen", "ford", "nissan", "hyundai", "kia",
    "coca-cola", "coca cola", "pepsi", "nestle", "danone", "unilever",
    "loreal", "l'oreal", "samsung", "lg electronics", "sony", "apple",
    "microsoft", "ikea", "carrefour", "decathlon", "zara", "h&m",
]

# CHANGED: new -- Maamora's actual product verticals, taken directly
# from the category menu on maamora.ma (screenshot confirmed by the
# person, not guessed). Keyword lists are deliberately broad-ish
# (catches "toy", "toys", "jouet" style variants) but still a heuristic
# -- some genuinely relevant suppliers with unusual phrasing will be
# missed, and this is flagged as a known limitation, same spirit as
# CATEGORY_KEYWORDS in export.py.
#
# CHANGED: broadened each list with plural forms and French synonyms.
# B2BMap/Kerix listings are overwhelmingly in French, but the original
# lists were mostly English + a handful of unaccented French words, so
# accented listings ("vêtements", "électroménager", "bébé"...) and
# plain French plurals ("jouets", "bijoux"...) were silently missed --
# not "not relevant", just never matched. classify_maamora_category()
# strips accents off both the supplier text and these keywords before
# matching (see strip_accents()), so entries below are written
# unaccented on purpose -- e.g. "electromenager" also matches
# "électroménager" in the raw text.
MAAMORA_CATEGORY_KEYWORDS = {
    "books": [
        "book", "books", "livre", "livres", "livret", "edition", "editions",
        "publishing", "publisher", "librairie",
    ],
    "toys-baby": [
        "toy", "toys", "jouet", "jouets", "baby", "babies", "bebe", "bebes",
        "children's product", "kids product", "puericulture", "poussette",
        "poussettes",
    ],
    "clothes": [
        "clothing", "apparel", "fashion", "garment", "garments",
        "textile wear", "vetement", "vetements", "confection",
        "pret-a-porter", "chaussure", "chaussures", "mode",
    ],
    "electronics": [
        "electronic", "electronics", "electronique", "gadget", "gadgets",
        "smartphone", "smartphones", "computer", "ordinateur",
        "ordinateurs", "informatique", "appliance", "appliances",
        "electromenager",
    ],
    "home-decor": [
        "home decor", "decor", "decoration", "furniture", "meuble",
        "meubles", "ameublement", "interior design", "luminaire",
        "luminaires",
    ],
    "pets": [
        "pet", "pets", "animal feed", "petfood", "pet food", "veterinary",
        "veterinaire", "animalerie", "animaux domestiques",
        "aliment pour animaux", "aliments pour animaux",
    ],
    "health-beauty": [
        "cosmetic", "cosmetics", "cosmetique", "cosmetiques", "beauty",
        "skincare", "health product", "wellness", "parfum", "parfums",
        "parfumerie", "hygiene",
    ],
    "sports": [
        "sport", "sports", "fitness", "sportswear", "outdoor equipment",
        "equipement sportif", "musculation",
    ],
    "jewelry": [
        "jewelry", "jewellery", "bijou", "bijoux", "bijouterie", "watch",
        "watches", "montre", "montres", "horlogerie",
    ],
    "gaming-accessories": [
        "gaming", "video game", "video games", "jeu video", "jeux video",
        "console", "consoles", "esport", "manette", "manettes",
    ],
    "food": [
        "food", "foods", "beverage", "beverages", "olive", "olives",
        "agri-food", "agroalimentaire", "dairy", "laitier", "snack",
        "snacks", "grocery", "epicerie", "alimentaire", "alimentation",
        "boisson", "boissons",
    ],
    "cars-accessories": [
        "car accessory", "car accessories", "auto parts", "car care",
        "vehicle accessory", "vehicle accessories", "piece auto",
        "pieces auto", "pieces automobiles", "accessoire auto",
        "accessoires auto", "accessoires automobiles",
    ],
}


def strip_accents(text):
    """Fold accented characters to their plain-ASCII equivalent (é->e,
    ê->e, ô->o...) so accented French listings ("vêtements",
    "électroménager") match unaccented keywords ("vetement",
    "electromenager") without having to spell out every accented
    variant by hand."""
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch))


def parse_employee_upper(description):
    """Extract the upper bound of the disclosed workforce range from
    our own generated description text (see kerix_collect.py), e.g.
    'Effectif: between 100 and 200 | CA: ... ' -> 200. Returns None if
    no workforce info is present (B2BMap, or an undisclosed Kerix
    listing)."""
    if not description:
        return None
    m = re.search(r"Effectif:\s*([^|]+)", description)
    if not m:
        return None
    numbers = [int(n.replace(",", "")) for n in re.findall(r"[\d,]{2,}", m.group(1))]
    if not numbers:
        return None
    return max(numbers)


def parse_turnover_upper(description):
    """Same idea as price_signal.py's extract_turnover_dh -- duplicated
    here rather than imported to keep this stage standalone and avoid
    coupling two independently-evolving rules."""
    if not description:
        return None
    m = re.search(r"CA:\s*([^|]+)", description)
    if not m:
        return None
    numbers = [int(n.replace(",", "")) for n in re.findall(r"[\d,]{4,}", m.group(1))]
    if not numbers:
        return None
    return max(numbers)


def contains_keyword(text, keyword):
    """Whole-word/phrase match, not substring containment. Fixes real
    false positives found in production: naive 'kw in text' matched
    "book" inside "Facebook", and would equally match "ford" inside
    "affordable", "car" inside "care"/"card", etc. \\b enforces a real
    word boundary on both sides of the keyword (works for multi-word
    keywords too, since the boundary just applies to the first/last
    word of the phrase)."""
    pattern = r"\b" + re.escape(keyword) + r"\b"
    return re.search(pattern, text) is not None


def matches_known_large_brand(name):
    if not name:
        return False
    lower = name.lower()
    return any(contains_keyword(lower, brand) for brand in KNOWN_LARGE_BRANDS)


def classify_maamora_category(name, category, description):
    """Return the matched Maamora vertical slug, or None if nothing
    matches. Searches name + category + description together so a
    supplier is caught whichever field happens to carry the useful
    signal (B2BMap vs Kerix fill these differently). Accents are
    stripped before matching so accented French text lines up with the
    unaccented keywords in MAAMORA_CATEGORY_KEYWORDS."""
    text = strip_accents(" ".join(filter(None, [name, category, description])).lower())
    for slug, keywords in MAAMORA_CATEGORY_KEYWORDS.items():
        if any(contains_keyword(text, kw) for kw in keywords):
            return slug
    return None


def is_suitable(name, category, description, phone, email):
    # Criterion 1: relevance to Maamora's actual catalog -- checked
    # first since it's the cheapest disqualifier and the one that
    # answers the encadrant's core complaint (law firms, insurers...).
    maamora_category = classify_maamora_category(name, category, description)
    if maamora_category is None:
        return False, "not relevant to maamora catalog", None

    # Criterion 2: size, when we have real Kerix data for it.
    employees = parse_employee_upper(description)
    if employees is not None and employees > MAX_EMPLOYEES:
        return False, "too large (workforce)", maamora_category
    turnover = parse_turnover_upper(description)
    if turnover is not None and turnover > MAX_TURNOVER_DH:
        return False, "too large (turnover)", maamora_category

    # Criterion 3: known-brand fallback (mainly for B2BMap).
    if matches_known_large_brand(name):
        return False, "known large brand", maamora_category

    # Criterion 4: contactability, regardless of relevance/size.
    if not (phone or "").strip() and not (email or "").strip():
        return False, "no contact info", maamora_category

    return True, "ok", maamora_category


def main():
    init_schema()
    with connect() as c:
        with c.cursor() as cur:
            cur.execute(
                """
                SELECT s.id, s.name, s.category, s.description, s.contact, c.email
                FROM suppliers s
                LEFT JOIN contacts c ON c.supplier_id = s.id
                """
            )
            rows = cur.fetchall()

        print(f"{len(rows)} suppliers to evaluate")
        excluded_reasons = {}
        matched_categories = {}
        for row in rows:
            suitable, reason, maamora_category = is_suitable(
                row["name"], row["category"], row["description"],
                row["contact"], row["email"],
            )
            with c.cursor() as cur:
                cur.execute(
                    """
                    UPDATE suppliers
                    SET suitable_supplier = %s, maamora_category = %s
                    WHERE id = %s
                    """,
                    (suitable, maamora_category, row["id"]),
                )
            if not suitable:
                excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1
            elif maamora_category:
                matched_categories[maamora_category] = (
                    matched_categories.get(maamora_category, 0) + 1
                )
        c.commit()

    total_excluded = sum(excluded_reasons.values())
    print(f"\n{len(rows) - total_excluded}/{len(rows)} marked suitable")
    print(f"{total_excluded} excluded, by reason:")
    for reason, count in sorted(excluded_reasons.items(), key=lambda x: -x[1]):
        print(f"  {reason}: {count}")
    print("\nSuitable suppliers, by Maamora vertical:")
    for slug, count in sorted(matched_categories.items(), key=lambda x: -x[1]):
        print(f"  {slug}: {count}")


if __name__ == "__main__":
    main()
