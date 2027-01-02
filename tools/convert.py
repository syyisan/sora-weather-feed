"""MET Norway の天気の記号(symbol_code)と雨の量から、9種類の天候番号を決める。

番号は配信の約束なので変えない。増やす時は 10 以降を足す。0 は「不明」。
記号の一覧: https://github.com/metno/weathericons/blob/main/weather/legend.csv
"""

import re

UNKNOWN = 0
SUNNY = 1          # 晴れ
PARTLY_CLOUDY = 2  # 晴れ時々曇り
CLOUDY = 3         # 曇り
FOG = 4            # 霧
LIGHT_RAIN = 5     # しとしと雨
HEAVY_RAIN = 6     # 大雨
THUNDER = 7        # 雷雨
SLEET = 8          # 霙
SNOW = 9           # 雪

# 降る物の種類(天候番号と別。雷の時も、雨か霙か雪かが分かる)。配信の xs に入れる約束。
NO_FALL, RAINFALL, SLEETFALL, SNOWFALL = 0, 1, 2, 3
_FALLS = {"rain": RAINFALL, "sleet": SLEETFALL, "snow": SNOWFALL}

# 大雨にする雨の強さ(mm/時)。MET の heavyrain は 1mm/時ほどから付くので、記号の heavy は使わず量で分ける。
HEAVY_RAIN_MM_H = 7.6

_NO_PRECIP = {"clearsky": SUNNY, "fair": SUNNY, "partlycloudy": PARTLY_CLOUDY,
              "cloudy": CLOUDY, "fog": FOG}
# 公式の一覧には lightssleet…andthunder のように s が重なった綴りがあるので、lights? で受ける。
_PRECIP = re.compile(r"(?:lights?|heavy)?(rain|sleet|snow)(showers)?(andthunder)?")
_VARIANTS = ("day", "night", "polartwilight")


def _name(symbol_code):
    """記号から昼夜の区別を外した名前。形が違えば None。"""
    if not isinstance(symbol_code, str):
        return None
    name, _, variant = symbol_code.partition("_")
    if variant and variant not in _VARIANTS:
        return None
    return name


def precipitation(symbol_code):
    """(降る物の種類, 雷があるか)。知らない記号は None。"""
    name = _name(symbol_code)
    if name in _NO_PRECIP:
        return NO_FALL, False
    m = _PRECIP.fullmatch(name) if name else None
    if not m:
        return None
    return _FALLS[m.group(1)], bool(m.group(3))


def classify(symbol_code, precipitation_mm_h):
    """天候番号を返す。知らない記号は UNKNOWN。"""
    name = _name(symbol_code)
    if name is None:
        return UNKNOWN
    if name in _NO_PRECIP:
        return _NO_PRECIP[name]
    m = _PRECIP.fullmatch(name)
    if not m:
        return UNKNOWN
    kind, _, thunder = m.groups()
    if thunder:
        return THUNDER
    if kind == "sleet":
        return SLEET
    if kind == "snow":
        return SNOW
    if precipitation_mm_h >= HEAVY_RAIN_MM_H:
        return HEAVY_RAIN
    return LIGHT_RAIN
