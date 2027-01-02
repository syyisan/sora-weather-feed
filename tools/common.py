"""天気と風の両方で使う、値の確かめと丸め。"""

import math

# 取りに行く時の名乗り(User-Agent)。設定はこの1行だけ。
# このリポジトリを写して自分で動かす人は、必ず自分の物(アプリ名/版 と、連絡先が分かる URL)に変えること。
# MET Norway の決まりで、他人の名乗りや架空の名乗りは永久に遮断される。
USER_AGENT = "sora-weather-feed/2.0 github.com/syyisan/sora-weather-feed"

# ワールドは src を画面に出す(160字まで、最初の1文は90字まで、英数字と記号だけ)。
SOURCE_TEXT = ("Data from MET Norway (CC BY 4.0). Modified: converted to 9 weather types. "
               "License: creativecommons.org/licenses/by/4.0. Wind, fog: NOAA GFS and MET Norway.")
SOURCE_URL = "https://api.met.no/"
WIND_SOURCE_TEXT = ("Upper winds: NOAA GFS (public domain); fallback from MET Norway data (CC BY 4.0). "
                    "Modified: accumulated for cloud motion.")
WIND_SOURCE_URL = "https://registry.opendata.aws/noaa-gfs-bdp-pds/"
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
