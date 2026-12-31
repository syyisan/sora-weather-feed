"""weather.json の読み方の見本。ゲーム側(Udon など)へ移す時の基準で、検査もこれで行う。"""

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
            weather, temp, cloud = fw[i], fc[i], None  # 雲量の予報は配らない

    first = max(int((now - f0) // STEP_SEC) + 1, 0)
    slots = [(f0 + i * STEP_SEC, fw[i], fc[i])
             for i in range(first, len(fw), SHOW_EVERY)][:SHOW_COUNT]
    # 風は (速さ m/s, 吹いてくる方角)。上空の値は無い事があるので、下の高さで代える。
    surface = (best["ws"], best["wd"])
    low = (best["ls"], best["ld"]) if "ls" in best else surface
    high = (best["hs"], best["hd"]) if "hs" in best else low
    return {"id": best["id"], "km": best_km, "weather": weather, "temp": temp,
            "cloud": cloud, "forecast": slots, "wind": surface, "wind_low": low, "wind_high": high}
