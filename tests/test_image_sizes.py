"""生图尺寸校验与比例换算的纯函数测试。"""

from __future__ import annotations

import pytest

from app import media_gen


def _assert_usable(value: str, ratio: tuple[int, int] | None = None) -> None:
    parsed = media_gen.parse_image_size(value)
    assert parsed is not None, value
    width, height = parsed
    assert width * height >= media_gen.IMAGE_MIN_AREA
    assert width % 2 == 0 and height % 2 == 0
    assert width <= media_gen.IMAGE_MAX_SIDE
    assert height <= media_gen.IMAGE_MAX_SIDE
    if ratio is not None:
        assert abs(width / height - ratio[0] / ratio[1]) < 0.01


@pytest.mark.parametrize(
    "value", ["", "auto", "AUTO", " 1024x1024 ", "1024×1024"]
)
def test_image_size_error_accepts_special_values(value: str) -> None:
    assert media_gen.image_size_error(value) == ""


@pytest.mark.parametrize("value", ["1024x768", "1234x567"])
def test_image_size_error_rejects_small_area(value: str) -> None:
    message = media_gen.image_size_error(value)
    assert "3,686,400" in message


@pytest.mark.parametrize(
    "value", ["2400x1600", "1320x2868", "1320×2868", "2560x1440", "4096x4096"]
)
def test_image_size_error_accepts_large_area(value: str) -> None:
    assert media_gen.image_size_error(value) == ""


def test_image_size_error_rejects_long_side() -> None:
    message = media_gen.image_size_error("5000x5000")
    assert str(media_gen.IMAGE_MAX_SIDE) in message


@pytest.mark.parametrize(
    "value", ["abnormal", "1024*1024", "0x2048", "2048x", "2048x2048x2"]
)
def test_image_size_error_rejects_invalid_format(value: str) -> None:
    assert media_gen.image_size_error(value)


def test_parse_image_size_normalizes() -> None:
    assert media_gen.parse_image_size("1320×2868") == (1320, 2868)
    assert media_gen.parse_image_size(" 1320 X 2868 ") == (1320, 2868)
    assert media_gen.parse_image_size("2048x2048") == (2048, 2048)


@pytest.mark.parametrize(
    "value", ["", "auto", "abnormal", "1024", "1024x", "x1024", "0x1024"]
)
def test_parse_image_size_rejects_invalid(value: str) -> None:
    assert media_gen.parse_image_size(value) is None


@pytest.mark.parametrize("ratio", media_gen.IMAGE_RATIOS)
def test_size_for_ratio_meets_limits(ratio: str) -> None:
    raw_width, raw_height = (int(part) for part in ratio.split(":"))
    _assert_usable(media_gen.size_for_ratio(ratio), (raw_width, raw_height))


@pytest.mark.parametrize("ratio", ["", "weird", "0:1", "a:b"])
def test_size_for_ratio_falls_back(ratio: str) -> None:
    assert media_gen.size_for_ratio(ratio) == "2048x2048"


def test_size_for_ratio_known_values() -> None:
    assert media_gen.size_for_ratio("16:9") == "2560x1440"
    assert media_gen.size_for_ratio("1:1") == "1920x1920"


def test_size_for_reference_keeps_ratio() -> None:
    _assert_usable(media_gen.size_for_reference(1320, 2868), (1320, 2868))


def test_size_for_reference_keeps_small_image_ratio() -> None:
    # 小于下限的小图要等比放大到满足面积
    _assert_usable(media_gen.size_for_reference(300, 200), (300, 200))


def test_size_for_reference_falls_back() -> None:
    assert media_gen.size_for_reference(0, 100) == "2048x2048"
    assert media_gen.size_for_reference(-10, 100) == "2048x2048"
    assert media_gen.size_for_reference("abc", 100) == "2048x2048"
