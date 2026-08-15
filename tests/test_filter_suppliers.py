from filter_suppliers import classify_maamora_category, strip_accents


def test_strip_accents_folds_french_diacritics():
    assert strip_accents("vêtements électroménager décoration") == (
        "vetements electromenager decoration"
    )


def test_classify_matches_accented_french_text():
    # CHANGED: regression test for the accent-stripping fix -- these
    # used to return None because the keyword lists were unaccented
    # ("vetement", "electromenager"...) but real B2BMap/Kerix listings
    # are almost always accented French.
    assert classify_maamora_category(
        "Electro Maroc", "Électroménager et informatique", None
    ) == "electronics"
    assert classify_maamora_category(
        "Bijouterie Al Fassi", "Bijoux et montres", None
    ) == "jewelry"
    assert classify_maamora_category(
        "Meubles Déco", "Ameublement et décoration intérieure", None
    ) == "home-decor"


def test_classify_matches_plural_french_forms():
    assert classify_maamora_category("BabyWorld", "Jouets et puériculture", None) == (
        "toys-baby"
    )
    assert classify_maamora_category(
        "GameZone", "Jeux vidéo et manettes", None
    ) == "gaming-accessories"


def test_classify_returns_none_for_unrelated_activity():
    assert classify_maamora_category(
        "Cabinet Juridique X", "Conseil juridique et actuariat", None
    ) is None


def test_classify_still_matches_original_unaccented_keywords():
    # Backward compatibility: the pre-existing unaccented English/French
    # keywords must keep matching after the accent-stripping change.
    assert classify_maamora_category("Acme", "clothing manufacturer", None) == "clothes"
    assert classify_maamora_category("Acme", "car accessories", None) == "cars-accessories"
