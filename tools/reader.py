"""weather.json と wind.json の読み方の見本。ゲーム側(Udon など)へ移す時の基準で、検査もこれで行う。"""

import math

from build_feed import distance_km

CURRENT_MAX_AGE_SEC = 90 * 60   # これより古い時は、「今」を予報から取る。
FUTURE_TOLERANCE_SEC = 3 * 3600
STEP_SEC = 3600
SHOW_EVERY = 3                  # 予報は 3時間おきに
SHOW_COUNT = 4                  # 4つ出す


def pick(feed, lat, lon, now):
    """場所と時刻(UTC の秒)から、出す天気を返す。出せる物が無ければ None。"""
    if feed.get("v") != 1:
        return None
    best, best_km = None, None
    for p in feed["places"]:
        age = now - p["t"]
        if not -FUTURE_TOLERANCE_SEC <= age < feed["maxAge"]:
            continue
        km = distance_km(lat, lon, p["la"], p["lo"])
        if best is None or km < best_km:
            best, best_km = p, km
    if best is None or best_km > feed["maxKm"]:
        return None

    fw, fc, f0 = best["fw"], best["fc"], best["f0"]
    weather, temp, cloud = best["w"], best["tc"], best["c"]
    if now - best["t"] >= CURRENT_MAX_AGE_SEC:
        i = min(max(int((now - f0 + STEP_SEC // 2) // STEP_SEC), 0), len(fw) - 1)
        if fw[i] != 0:
            fcc = best.get("fcc", [])          # 予報の雲の量は先の3時間だけ。その先は xs の10分量
            weather, temp, cloud = fw[i], fc[i], fcc[i] if i < len(fcc) else None

    # 相対湿度(%)。無ければ None。古い時は、予報の3時間おきの一番近い値
    humidity = best.get("rh")
    if now - best["t"] >= CURRENT_MAX_AGE_SEC and "rh3" in best:
        k = int((now - f0 + 3 * STEP_SEC // 2) // (3 * STEP_SEC))
        humidity = best["rh3"][min(max(k, 0), len(best["rh3"]) - 1)]

    first = max(int((now - f0) // STEP_SEC) + 1, 0)
    slots = [(f0 + i * STEP_SEC, fw[i], fc[i])
             for i in range(first, len(fw), SHOW_EVERY)][:SHOW_COUNT]
    # 風は (速さ m/s, 吹いてくる方角)。上空の値は無い事があるので、下の高さで代える。
    surface = (best["ws"], best["wd"])
    low = (best["ls"], best["ld"]) if "ls" in best else surface
    high = (best["hs"], best["hd"]) if "hs" in best else low
    return {"id": best["id"], "km": best_km, "weather": weather, "temp": temp,
            "cloud": cloud, "humidity": humidity, "forecast": slots, "wind": surface, "wind_low": low, "wind_high": high}


# ---- 過ぎた1枠と先の枠(3時間ごと) ----

def first_index(now, f0, utc_offset_hours):
    """今より後で、その土地の時計が 0・3…21 時になる最初の予報の番号(RealSoraRules.FirstForecastIndex と同じ)。"""
    i = max(int((now - f0) // STEP_SEC) + 1, 0)
    for k in range(3):
        local = f0 + (i + k) * STEP_SEC + utc_offset_hours * 3600
        if int(local // 3600) % 24 % 3 == 0:
            return i + k
    return i


def past_value(place, t):
    """時刻 t に配った「今」の値 (天候, 気温, 降水か None)。無ければ None。

    t を含む時(UTC)の値。その時の配信がまだ無ければ、1時間前の値。
    """
    pw = place.get("pw")
    if not pw:
        return None
    hour = int(t // 3600)
    for h in (hour, hour - 1):
        k = len(pw) - 1 + h - place["t"] // 3600
        if 0 <= k < len(pw) and pw[k] != 0:
            return pw[k], place["pc"][k], place["pp"][k] if "pp" in place else None
    return None


def timeline(place, now, utc_offset_hours, ahead=6):
    """過ぎた1枠と先の枠。{"past": (時刻, 天候, 気温) か (時刻, None, None), "ahead": [(時刻, 天候, 気温)…]}。

    予報は fw に fw2 を続けて読む(fw2 が無い配信は、先の枠が少なくなる)。過ぎた枠は予報から作らない。
    """
    fw = place["fw"] + place.get("fw2", [])
    fc = place["fc"] + place.get("fc2", [])
    f0 = place["f0"]
    first = first_index(now, f0, utc_offset_hours)
    slots = [(f0 + i * STEP_SEC, fw[i], fc[i]) for i in range(first, len(fw), SHOW_EVERY)][:ahead]
    before = f0 + (first - SHOW_EVERY) * STEP_SEC
    value = past_value(place, before)
    return {"past": (before, value[0], value[1]) if value else (before, None, None), "ahead": slots}

# ---- 空の値(weather.json の xs・gs) ----
# 枠の番号: 0〜3 = 過ぎた4時間(pw と同じ枠)、4 = 今、5〜 = fw に fw2 を続けた物。

SKY_NOW = 4


def forecast_slot(place, t):
    """予報の枠の時刻 t(f0 から1時間おき)の枠の番号。無ければ None。"""
    i = int((t - place["f0"]) // STEP_SEC)
    return SKY_NOW + 1 + i if 0 <= i < len(place["fw"]) + len(place.get("fw2", [])) else None


def _slot_weather(place, k):
    if k < SKY_NOW:
        return place["pw"][k] if "pw" in place else 0
    if k == SKY_NOW:
        return place["w"]
    return (place["fw"] + place.get("fw2", []))[k - SKY_NOW - 1]


def sky(place, k):
    """枠 k の (雲量 0〜10, 降る物 0なし 1雨 2霙 3雪, 雷 0/1)。値が無ければ None(天候番号から作る)。"""
    xs = place.get("xs")
    if not xs or xs[k] == "!":
        return None
    n = ord(xs[k])
    if n > 92:  # 配る側は \ を飛ばしている
        n -= 1
    q, cloud = divmod(n - 35, 11)
    return cloud, q % 4, q // 4


def fog(place, k):
    """枠 k の霧の段 0〜8。gs が無い時は、霧の天候だけ 4。"""
    gs = place.get("gs")
    if gs:
        return int(gs[k])
    return 4 if _slot_weather(place, k) == 4 else 0


# ---- 予報と過ぎた時の地上の風(weather.json の fwind・pwind) ----

def surface_code(code):
    """(速さ m/s, 吹いて来る方角)。無風は (0, None)。欄や値が無い時は None。"""
    if code is None:
        return None
    speed, direction = divmod(int(code), 16)
    return (speed, direction * 22.5) if speed else (0, None)


def forecast_wind(place, t):
    """予報の枠の時刻 t(f0 から1時間おき)の風。無ければ None。番号は fw に fw2 を続けた物と同じ。"""
    v = place.get("fwind")
    i = int((t - place["f0"]) // STEP_SEC)
    return surface_code(v[i]) if v and 0 <= i < len(v) else None


def past_wind(place, t):
    """時刻 t に配った風。枠の選び方は past_value と同じ(天候のある時の風)。無ければ None。"""
    pw, v = place.get("pw"), place.get("pwind")
    if not pw or not v:
        return None
    hour = int(t // 3600)
    for h in (hour, hour - 1):
        k = len(pw) - 1 + h - place["t"] // 3600
        if 0 <= k < len(pw) and pw[k] != 0:
            return surface_code(v[k])
    return None


# ---- 風(wind.json) ----

# 風速の区切り(wind.json の knots)ごとの、雲の速さ(m/s)。ここは配信ではなく読む側の定数。
# 真上で見て 0.1〜0.6度/秒 に収める値(低い雲 1.5km、高い雲 7km)。全員が同じ値を使うこと。
CLOUD_SPEEDS = {"l": [2.6, 3.0, 8.0, 15.7, 15.7], "h": [12.2, 12.2, 24.0, 48.0, 73.3]}


def wind_nearest(doc, lat, lon):
    """一番近い風の地点。古さは見ない(古くても同じ式で進め続ける)。遠すぎれば None。"""
    if doc.get("v") != 1 or not doc.get("places"):
        return None
    best = min(doc["places"], key=lambda e: distance_km(lat, lon, e["la"], e["lo"]))
    return best if distance_km(lat, lon, best["la"], best["lo"]) <= doc["maxKm"] else None


def cloud_speed(knots, speeds, wind_speed):
    """区切りの間は直線。最後の区切りより速い所は一定。"""
    for i in range(len(knots) - 1):
        if wind_speed < knots[i + 1]:
            f = (wind_speed - knots[i]) / (knots[i + 1] - knots[i])
            return speeds[i] + (speeds[i + 1] - speeds[i]) * f
    return speeds[-1]


def wind_path(doc, place, layer, speeds=None):
    """点ごとの位置 p(km)と速度 v(km/s)。それぞれ (東, 北) の一覧。読み込んだ時に1回作る。"""
    speeds = speeds or CLOUD_SPEEDS[layer]
    knots, data, step = doc["knots"][layer], place[layer], doc["step"]
    v = []
    for s, d in zip(data["s"], data["d"]):
        a = math.radians(d)  # d は吹いてくる方角なので、流れる向きは反対
        c = cloud_speed(knots, speeds, s) / 1000.0
        v.append((-math.sin(a) * c, -math.cos(a) * c))
    east = sum(g * x for g, x in zip(speeds, data["x"])) / 1000.0
    north = sum(g * y for g, y in zip(speeds, data["y"])) / 1000.0
    p = [(east, north)]
    for i in range(1, len(v)):
        east += (v[i - 1][0] + v[i][0]) * step / 2.0
        north += (v[i - 1][1] + v[i][1]) * step / 2.0
        p.append((east, north))
    return p, v


def path(t, t0, step, p, v):
    """時刻 t の位置(1つの軸)。点の間は速度がまっすぐ変わり、外は端の速度でまっすぐ進む。"""
    n = len(p)
    x = (t - t0) / step
    if x <= 0:
        return p[0] + v[0] * (t - t0)
    if x >= n - 1:
        return p[n - 1] + v[n - 1] * (t - t0 - step * (n - 1))
    i = int(x)
    tau = t - t0 - step * i
    return p[i] + v[i] * tau + (v[i + 1] - v[i]) * tau * tau / (2.0 * step)


def wind_position(doc, lat, lon, t, speeds=None):
    """時刻 t に雲が流れた距離(km)。{"key": …, "l": (東, 北), "h": (東, 北)}。無ければ None。

    key(配信の世代, 地点, 積み始め)が前と変わったら、位置がつながらないので、
    雲をいったん薄めて入れ替える。
    """
    place = wind_nearest(doc, lat, lon)
    if place is None:
        return None
    result = {"key": (doc["gen"], place["id"], place["b"])}
    for layer in ("l", "h"):
        p, v = wind_path(doc, place, layer, speeds and speeds[layer])
        result[layer] = tuple(
            path(t, doc["t0"], doc["step"], [q[k] for q in p], [q[k] for q in v]) for k in (0, 1))
    return result
