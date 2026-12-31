"""天気と風の両方で使う、値の確かめと丸め。"""

import math

SOURCE_TEXT = "Weather data by Open-Meteo.com (CC BY 4.0). Modified: converted to 9 weather types."
SOURCE_URL = "https://open-meteo.com/"
MAX_DISTANCE_KM = 500        # これより遠い地点しか無い時、読む側は使わない。


class Invalid(ValueError):
    """受け取った値が使えない。"""


def number(value, low, high, label):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Invalid("%s が数ではありません: %r" % (label, value))
    if not math.isfinite(value) or value < low or value > high:
        raise Invalid("%s が範囲外です: %r" % (label, value))
    return value


def integer(value, low, high, label):
    number(value, low, high, label)
    if value != int(value):
        raise Invalid("%s が整数ではありません: %r" % (label, value))
    return int(value)


def round_half_up(value):
    return math.floor(value + 0.5)


def short(value, digits=1):
    """小数を丸め、整数になるものは整数にして JSON を短くする。"""
    scale = 10 ** digits
    r = round_half_up(value * scale) / scale
    return int(r) if r == int(r) else r
