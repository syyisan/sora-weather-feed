"""WMO の天気コードと雨・雪の量から、9種類の天候番号を決める。

番号は配信の約束なので変えない。増やす時は 10 以降を足す。0 は「不明」。
"""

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

# 大雨にする雨の強さ(mm/時)。WMO コード 65・82 の下限と同じ。
HEAVY_RAIN_MM_H = 7.6
# 霙・雪の判定で「降っている」と見なす量(水に直した mm/時)。
TRACE_MM_H = 0.1
# Open-Meteo の降雪量は cm。7cm が水 10mm にあたる。
SNOW_CM_TO_WATER_MM = 10.0 / 7.0

_NO_PRECIP = {0: SUNNY, 1: SUNNY, 2: PARTLY_CLOUDY, 3: CLOUDY, 45: FOG, 48: FOG}
_DRIZZLE_RAIN = {51, 53, 55, 61, 63, 65, 80, 81, 82}
_FREEZING = {56, 57, 66, 67}
_SNOW = {71, 73, 75, 77, 85, 86}
_THUNDER = {95, 96, 97, 99}
_HEAVY_CODES = {65, 82}


def classify(wmo_code, rain_mm_h, snow_water_mm_h):
    """天候番号を返す。知らないコードは UNKNOWN。

    rain_mm_h は雨(rain + showers)の強さ、snow_water_mm_h は雪を水に直した強さ。
    """
    if wmo_code in _THUNDER:
        return THUNDER
    if wmo_code in _NO_PRECIP:
        return _NO_PRECIP[wmo_code]
    if wmo_code in _FREEZING:
        # 着氷性の雨は9種類に無いので、冷たい雨として霙にする。
        return SLEET
    if wmo_code not in _DRIZZLE_RAIN and wmo_code not in _SNOW:
        return UNKNOWN
    raining = rain_mm_h >= TRACE_MM_H
    snowing = snow_water_mm_h >= TRACE_MM_H
    if raining and snowing:
        return SLEET
    if wmo_code in _SNOW or (snowing and not raining):
        return SNOW
    if wmo_code in _HEAVY_CODES or rain_mm_h >= HEAVY_RAIN_MM_H:
        return HEAVY_RAIN
    return LIGHT_RAIN
