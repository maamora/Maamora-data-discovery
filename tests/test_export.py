from export import slugify


def test_slugify_bounds_long_filenames():
    text = (
        "AB Location is a Moroccan company specializing in the rental, "
        "transport, and handling of construction equipment and materials. "
        "It offers a wide range of equipment such as mobile cranes, forklifts, "
        "aerial work platforms, generators, and equipment carriers."
    )
    slug = slugify(text)
    assert len(slug) <= 120
    assert "-" in slug


def test_slugify_uses_hash_suffix_for_unique_truncation():
    prefix = "a" * 130
    slug_one = slugify(prefix + "x")
    slug_two = slugify(prefix + "y")
    assert slug_one != slug_two
    assert len(slug_one) <= 120
    assert len(slug_two) <= 120
