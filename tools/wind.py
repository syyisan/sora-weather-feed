"""雲を流すための風の配信(wind.json)。風で流れた距離を、配信の側で積み上げ続ける。

決まり
- 点は UTC の 3時間ごと。1点は (実際の風速 m/s, 吹いてくる方角)
- 雲の速さは読む側が決める: 風速の区切り(KNOTS)ごとの速さ g を折れ線でつないだ f(s)。
  距離は g について足し算になるので、区切りごとの積み上げ x, y(秒)を配れば、
  g を後から変えても全員が同じ位置になる。
    位置(t0) = Σ g[k] * (x[k], y[k])   [m]
    点の間は、点の速度 flow(d) * f(s) がまっすぐ変わる
- 今から 3時間先より後の最初の点までは、前の配信の値を変えない(飛ばない)
- 前の配信が無いのは初回だけ。読めないだけの時は作らない(0 から積み直さない)
"""

import json
import math

from common import (Invalid, MAX_DISTANCE_KM, SOURCE_TEXT, SOURCE_URL, integer, number,
                    round_half_up, short)

VERSION = 1
STEP_SEC = 3 * 3600
KEEP_PAST_SEC = 3 * 3600     # 今より前は、これだけ点を残す
HORIZON_SEC = 36 * 3600      # 今から先は、これだけ点を置く
FREEZE_SEC = 3 * 3600        # ここまでは前の配信から変えない
# 風を取る時に要る予報の長さ(時間)。今の時刻の切り捨てから、最後の点までを覆う。
FORECAST_HOURS = (HORIZON_SEC + STEP_SEC) // 3600 + 3
# 層の名前と、元の変数の高さ。l=低い雲(約1.5km)、h=高い雲(約7km)。
LAYERS = (("l", "850hPa"), ("h", "400hPa"))
# 風速の区切り(m/s)。変える時は積み上げが続かないので、--reset-wind で作り直す。
KNOTS = {"l": [0, 3, 8, 16, 32], "h": [0, 12, 24, 48, 72]}
MAX_SPEED = 200
MAX_ANCHOR = 1e11
MAX_BYTES = 150_000          # 目安は 100KB 以下。超えたら作りを見直す。
MIN_FIRST_RATIO = 0.6        # 初回は、これだけの地点の風が取れた時だけ作る


def floor_step(t):
    return int(t) - int(t) % STEP_SEC


def ceil_step(t):
    return floor_step(int(t) + STEP_SEC - 1)


def weights(knots, speed):
    """f(speed) = Σ weights[k] * g[k] となる重み。最後の区切りより速い所は一定。"""
    w = [0.0] * len(knots)
    if speed >= knots[-1]:
        w[-1] = 1.0
        return w
    for i in range(len(knots) - 1):
        a, b = knots[i], knots[i + 1]
        if a <= speed <= b:
            f = (speed - a) / (b - a)
            w[i], w[i + 1] = 1.0 - f, f
            break
    return w


def flow(direction_from):
    """吹いてくる方角(北=0、東=90)から、流れる向き(東, 北)。"""
    a = math.radians(direction_from)
    return -math.sin(a), -math.cos(a)


def add_segment(x, y, knots, a, b):
    """点 a から次の点 b までの距離を、区切りごとの積み上げに足す。"""
    half = STEP_SEC / 2
    for speed, direction in (a, b):
        east, north = flow(direction)
        for k, w in enumerate(weights(knots, speed)):
            x[k] += half * east * w
            y[k] += half * north * w


def series(data):
    """Open-Meteo の1地点の応答 → {層: {時刻: (風速, 方角)}}。どれかの層が空なら Invalid。"""
    hourly = data.get("hourly") if isinstance(data, dict) else None
    if not isinstance(hourly, dict) or not isinstance(hourly.get("time"), list):
        raise Invalid("風の時刻がありません")
    times = hourly["time"]
    result = {}
    for key, level in LAYERS:
        speeds = hourly.get("wind_speed_" + level)
        directions = hourly.get("wind_direction_" + level)
        if not isinstance(speeds, list) or not isinstance(directions, list) \
                or len(speeds) != len(times) or len(directions) != len(times):
            raise Invalid("風の長さが合いません: " + level)
        values = {}
        for t, s, d in zip(times, speeds, directions):
            if not isinstance(t, int) or t % STEP_SEC:
                continue
            try:
                number(s, 0, MAX_SPEED, "風速")
                number(d, 0, 360, "風向")
            except Invalid:
                continue
            values[t] = (round_half_up(s), round_half_up(d) % 360)
        if not values:
            raise Invalid("風の値がありません: " + level)
        result[key] = values
    return result


def node(layer, t0, t):
    """前の配信の時刻 t の点。最後の点より先は、最後の値のまま(読む側の延ばし方と同じ)。"""
    i = min((t - t0) // STEP_SEC, len(layer["s"]) - 1)
    return layer["s"][i], layer["d"][i]


def advance(previous, places, fresh, now):
    """前の配信と、今回取れた風(id → series)から、次の配信を作る。previous が None なら初回。"""
    now = int(now)
    if previous:  # 時計が戻っても、「変えない範囲」が縮まないようにする
        now = max(now, previous["made"] + 1)
    t0 = floor_step(now - KEEP_PAST_SEC)
    if previous:
        t0 = max(t0, previous["t0"])
    end = max(ceil_step(now + HORIZON_SEC), t0 + STEP_SEC)
    frozen_until = ceil_step(now + FREEZE_SEC)
    grid = range(t0, end + 1, STEP_SEC)
    old_places = previous["places"] if previous else {}

    entries = []
    for p in places:
        old = old_places.get(p["id"])
        new = fresh.get(p["id"])
        if old is None and new is None:
            continue  # まだ一度も取れていない地点は、取れてから載せる
        entry = {"id": p["id"], "la": short(p["lat"], 2), "lo": short(p["lon"], 2),
                 "b": old["b"] if old else now}
        for key, _ in LAYERS:
            knots = KNOTS[key]
            x = list(old[key]["x"]) if old else [0.0] * len(knots)
            y = list(old[key]["y"]) if old else [0.0] * len(knots)
            if old:  # 捨てる点の分を、積み上げへ移す
                p0 = previous["t0"]
                for t in range(p0, t0, STEP_SEC):
                    add_segment(x, y, knots, node(old[key], p0, t), node(old[key], p0, t + STEP_SEC))
            speeds, directions, last = [], [], None
            for t in grid:
                if old and (new is None or t <= frozen_until):
                    value = node(old[key], previous["t0"], t)
                else:
                    value = new[key].get(t) or last or \
                        (node(old[key], previous["t0"], t) if old else new[key][min(new[key])])
                last = value
                speeds.append(value[0])
                directions.append(value[1])
            entry[key] = {"s": speeds, "d": directions,
                          "x": [short(v) for v in x], "y": [short(v) for v in y]}
        entries.append(entry)

    return {
        "v": VERSION,
        "made": now,
        "gen": previous["gen"] if previous else now,
        "step": STEP_SEC,
        "t0": t0,
        "knots": KNOTS,
        "src": SOURCE_TEXT,
        "url": SOURCE_URL,
        "maxKm": MAX_DISTANCE_KM,
        "places": entries,
    }


def parse(raw):
    """wind.json を全部確かめて読む。少しでもおかしければ Invalid(一部だけ使うと位置がずれる)。

    返る物は配信と同じ形で、places だけ id をキーにした辞書。
    """
    try:
        doc = json.loads(raw)
        if doc.get("v") != VERSION or doc.get("step") != STEP_SEC or doc.get("knots") != KNOTS:
            raise Invalid("風の形の版・間隔・区切りが違います")
        integer(doc.get("made"), 0, 1 << 40, "made")
        integer(doc.get("gen"), 0, 1 << 40, "gen")
        if integer(doc.get("t0"), 0, 1 << 40, "t0") % STEP_SEC:
            raise Invalid("t0 が区切りの時刻ではありません")
        places, count = {}, None
        for e in doc["places"]:
            label = e["id"]
            if not isinstance(label, str) or label in places:
                raise Invalid("地点の id がおかしい")
            number(e.get("la"), -90, 90, label + " la")
            number(e.get("lo"), -180, 180, label + " lo")
            integer(e.get("b"), 0, 1 << 40, label + " b")
            for key, _ in LAYERS:
                layer = e[key]
                if count is None:
                    count = len(layer["s"])
                if count < 2 or len(layer["s"]) != count or len(layer["d"]) != count:
                    raise Invalid(label + ": 点の数が合いません")
                for s in layer["s"]:
                    integer(s, 0, MAX_SPEED, label + " s")
                for d in layer["d"]:
                    integer(d, 0, 359, label + " d")
                for axis in ("x", "y"):
                    if len(layer[axis]) != len(KNOTS[key]):
                        raise Invalid(label + ": 積み上げの数が違います")
                    for v in layer[axis]:
                        number(v, -MAX_ANCHOR, MAX_ANCHOR, label + " " + axis)
            places[label] = e
        if not places:
            raise Invalid("風の地点がありません")
        doc["places"] = places
        return doc
    except Invalid:
        raise
    except Exception as e:
        raise Invalid("風の配信が読めません: %s" % type(e).__name__) from e


def encode(doc):
    raw = json.dumps(doc, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    parse(raw)
    if len(raw) > MAX_BYTES:
        raise Invalid("風の配信が大きすぎます: %d バイト" % len(raw))
    return raw


def choose_previous(state, published, log=print):
    """続きを作る元を選ぶ。state と published は (status, raw)。

    返すのは ("use", doc, raw) / ("first", None, None) / ("broken", None, None)。
    "first" は、両方とも「確かに無い」時だけ。読めない・こわれているは "broken"。
    """
    found = []
    for name, (status, raw) in (("保存した状態", state), ("公開中の配信", published)):
        if status != "found":
            continue
        try:
            found.append((parse(raw), raw))
        except Invalid as e:
            log("%sは使えません: %s" % (name, e))
    if found:  # 保存の失敗や古いキャッシュに備えて、新しい方を使う
        doc, raw = max(found, key=lambda f: (f[0]["gen"], f[0]["made"]))
        return "use", doc, raw
    if state[0] == "absent" and published[0] == "absent":
        return "first", None, None
    return "broken", None, None
