from app.services.aspect import (
    ASPECT_VALUES,
    DEFAULT_ASPECT,
    aspect_to_size,
    normalize_aspect,
    parse_aspect,
)


def test_normalize_aspect_canonical_values():
    for value in ASPECT_VALUES:
        assert normalize_aspect(value) == value


def test_normalize_aspect_equivalent_writings():
    assert normalize_aspect("16/9") == "16:9"
    assert normalize_aspect(" 16 : 9 ") == "16:9"
    assert normalize_aspect("16：9") == "16:9"  # 全角冒号
    assert normalize_aspect("16X9") == "16:9"
    assert normalize_aspect("9 / 16") == "9:16"
    assert normalize_aspect(" 4:3 ") == "4:3"


def test_normalize_aspect_none_and_invalid_fallback():
    assert DEFAULT_ASPECT == "9:16"
    assert normalize_aspect(None) == "9:16"
    assert normalize_aspect("") == "9:16"
    assert normalize_aspect("21:9") == "9:16"
    assert normalize_aspect("横屏") == "9:16"


def test_parse_aspect_invalid_returns_none():
    assert parse_aspect("16:9") == "16:9"
    assert parse_aspect("16/9") == "16:9"
    assert parse_aspect(None) is None
    assert parse_aspect("21:9") is None
    assert parse_aspect("") is None


def test_aspect_to_size_mappings():
    assert aspect_to_size("9:16") == (1080, 1920)
    assert aspect_to_size("16:9") == (1920, 1080)
    assert aspect_to_size("1:1") == (1080, 1080)
    assert aspect_to_size("4:3") == (1440, 1080)


def test_aspect_to_size_invalid_falls_back_to_default():
    assert aspect_to_size(None) == (1080, 1920)
    assert aspect_to_size("21:9") == (1080, 1920)
