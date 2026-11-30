import pytest

from .uniform_colour import hex_to_hsv, hsv_range, normalise_hex, uniform_config


def test_hex_is_validated_and_upper_cased():
    assert normalise_hex(" #1a2b3c ") == "#1A2B3C"
    for bad in ("", None, "1A2B3C", "#12345", "#GGGGGG", "red", "#1A2B3C4D"):
        with pytest.raises(ValueError):
            normalise_hex(bad)


def test_yellow_bib_matches_the_default_range():
    # the shipped default is hue 20-40: a bib yellow sits inside it
    lower, upper = hsv_range("#FFD400")
    assert lower[0] <= 30 <= upper[0] and lower[1] == 70 and upper[1:] == (255, 255)


def test_hue_band_is_clipped_at_the_ends():
    lower, upper = hsv_range("#FF0000")  # hue 0: the band cannot go below 0
    assert lower[0] == 0 and upper[0] == 10
    lower, upper = hsv_range("#FF0010")  # hue near 179
    assert upper[0] == 179 and lower[0] > 150


def test_dark_and_light_uniforms_use_brightness_not_hue():
    for colour, v in (("#101010", 16), ("#F5F5F5", 245), ("#808080", 128)):
        lower, upper = hsv_range(colour)
        assert (lower[0], upper[0]) == (0, 179) and upper[1] < 70
        assert lower[2] <= v <= upper[2]
    assert hsv_range("#000000")[0] == (0, 0, 0)
    assert hsv_range("#FFFFFF")[1][2] == 255


def test_uniform_config_has_the_two_config_fields():
    config = uniform_config("#1E64C8")  # blue
    assert set(config) == {"bib_hsv_lower", "bib_hsv_upper"}
    assert all(isinstance(x, int) for x in config["bib_hsv_lower"] + config["bib_hsv_upper"])
    h = hex_to_hsv("#1E64C8")[0]
    assert config["bib_hsv_lower"][0] <= h <= config["bib_hsv_upper"][0]
