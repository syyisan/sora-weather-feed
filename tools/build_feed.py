#!/usr/bin/env python3
"""Open-Meteo から各地点の天気と風を取り、配信用の weather.json と wind.json を作る。

標準ライブラリだけで動く。取れなかった地点は前に配った値を残し、
配れる物が足りない時は何も書かない(前の配信がそのまま残る)。
天気と風は別々に扱い、片方が作れなくても、もう片方は配る。
"""

import argparse
import datetime
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import convert
import state
import wind
from common import (Invalid, MAX_DISTANCE_KM, SOURCE_TEXT, SOURCE_URL, integer as _integer,
                    number as _number, round_half_up as _round_half_up, short as _short)

FORMAT_VERSION = 1
API_URL = "https://api.open-meteo.com/v1/forecast"
USER_AGENT = "sora-weather-feed/1"

# Open-Meteo は地点ごとに max(1, 変数の数/10) 回と数える。ここは 15 変数なので 1.5 回。
# 雨の量は precipitation(雨+雪の水の量)から雪の分を引いて出し、変数を節約する。
# 850hPa は上空およそ1.5km(低い雲)、400hPa はおよそ7km(高い雲)の風。
# 上空の風は毎時の値だけを取り、「今」は一番近い時刻の値を使う。
CURRENT_VARS = ("temperature_2m", "weather_code", "cloud_cover", "precipitation", "snowfall",
                "wind_speed_10m", "wind_direction_10m")
WEATHER_HOURLY_VARS = ("weather_code", "temperature_2m", "precipitation", "snowfall")
HOURLY_VARS = WEATHER_HOURLY_VARS + tuple(
    "wind_%s_%s" % (kind, level) for _, level in wind.LAYERS for kind in ("speed", "direction"))

# これより高い土地は 850hPa の面が地面の下か、すぐ上になるので、weather.json では低い雲の風を省く。
LOW_WIND_MAX_ELEVATION_M = 1200
# 上空の風。項目の名前(速さ, 向き)と、元の変数の高さ。どちらも無くてよい項目。
UPPER_WINDS = (("ls", "ld", "850hPa"), ("hs", "hd", "400hPa"))
MAX_WIND_MS = wind.MAX_SPEED

CHUNK_SIZE = 50
FORECAST_SLOTS = 16          # 1時間ごと。読む側が 3時間おきに 4つ選ぶ。
REQUEST_HOURS = max(FORECAST_SLOTS + 2, wind.FORECAST_HOURS)
MAX_AGE_SEC = 6 * 3600       # これより古い地点の値は使わない。
ALERT_AGE_SEC = 3 * 3600     # 全部失敗した時、前の配信がこれより古ければ異常終了する。
UPSTREAM_MAX_SKEW_SEC = 3 * 3600
MIN_USABLE_RATIO = 0.6       # 使える地点がこの割合より少なければ配らない。
MAX_FEED_BYTES = 100_000
MAX_RESPONSE_BYTES = 8_000_000
MAX_PREVIOUS_BYTES = 1_000_000
RETRY_WAITS = (5, 20)
MINUTE_LIMIT_WAIT = 65
# 地磁気の Kp 指数(実測と3日先までの予報)。NOAA SWPC の物は米国政府の公有。
KP_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json"
KP_STEP = 3 * 3600
KP_PAST, KP_SLOTS = 8, 24    # 今の1日前から2日先まで

_ID_PATTERN = re.compile(r"[a-z0-9_]{1,32}")


class QuotaExhausted(RuntimeError):
    """1時間・1日の上限に達した。今回はこれ以上問い合わせない。"""


# ---- 地点の一覧 ----

def load_places(path):
    with open(path, encoding="utf-8") as f:
        places = json.load(f)
    if not isinstance(places, list) or not places:
        raise Invalid("地点の一覧が空です")
    seen = set()
    for p in places:
        pid = p.get("id") if isinstance(p, dict) else None
        if not isinstance(pid, str) or not _ID_PATTERN.fullmatch(pid):
            raise Invalid("地点の id が不正です: %r" % (pid,))
        if pid in seen:
            raise Invalid("地点の id が重なっています: " + pid)
        seen.add(pid)
        _number(p.get("lat"), -90, 90, pid + " の lat")
        _number(p.get("lon"), -180, 180, pid + " の lon")
    return places


# ---- 値の確かめ ----

def _weather(code, precipitation, snowfall_cm, per_hour, label):
    code = _integer(code, 0, 99, label + " weather_code")
    total = _number(precipitation, 0, 1000, label + " precipitation")
    snowfall_cm = _number(snowfall_cm, 0, 1000, label + " snowfall")
    solid = snowfall_cm * convert.SNOW_CM_TO_WATER_MM
    liquid = total - solid
    if liquid < 0.099:  # 量は 0.1mm 刻み。引き算の丸めの残りは雨と数えない。
        liquid = 0.0
    weather = convert.classify(code, liquid * per_hour, solid * per_hour)
    return weather, max(total, solid) * per_hour


def _wind(cur, speed_key, dir_key, label, max_speed=150):
    speed = _number(cur.get(speed_key), 0, max_speed, label + " " + speed_key)
    direction = _number(cur.get(dir_key), 0, 360, label + " " + dir_key)
    return _short(speed), _round_half_up(direction) % 360


def check_item(data, place):
    """応答の1件が、この地点の物か確かめる。"""
    label = place["id"]
    if not isinstance(data, dict):
        raise Invalid(label + ": 応答の形が違います")
    # 返る座標は計算の格子の点。大きくずれていたら並びの取り違えと見る。
    lat = _number(data.get("latitude"), -90, 90, label + " latitude")
    lon = _number(data.get("longitude"), -180, 180, label + " longitude")
    if distance_km(lat, lon, place["lat"], place["lon"]) > 100:
        raise Invalid(label + ": 別の場所の応答です")


def parse_location(data, place, now):
    """Open-Meteo の1地点の応答を、天気の配信の1地点にする。使えなければ Invalid。"""
    label = place["id"]
    check_item(data, place)
    cur = data.get("current")
    hourly = data.get("hourly")
    if not isinstance(cur, dict) or not isinstance(hourly, dict):
        raise Invalid(label + ": current か hourly がありません")

    t = _integer(cur.get("time"), 0, 1 << 40, label + " time")
    if abs(now - t) > UPSTREAM_MAX_SKEW_SEC:
        raise Invalid(label + ": 元の時刻がずれています")
    interval = _integer(cur.get("interval"), 60, 3600, label + " interval")
    weather, intensity = _weather(cur.get("weather_code"), cur.get("precipitation"),
                                  cur.get("snowfall"), 3600 / interval, label)
    if weather == convert.UNKNOWN:
        raise Invalid(label + ": 知らない天気コードです")

    times = hourly.get("time")
    columns = [hourly.get(name) for name in WEATHER_HOURLY_VARS]
    if not isinstance(times, list) or any(not isinstance(c, list) or len(c) != len(times) for c in columns):
        raise Invalid(label + ": hourly の長さが合いません")
    start = next((i for i, x in enumerate(times) if isinstance(x, int) and x > t), None)
    if start is None or start + FORECAST_SLOTS > len(times):
        raise Invalid(label + ": 予報が足りません")
    first = _integer(times[start], t + 1, t + 3600, label + " 予報の始まり")
    codes, temps = [], []
    w_code, w_temp, w_precip, w_snow = columns
    for n in range(FORECAST_SLOTS):
        i = start + n
        if times[i] != first + n * 3600:
            raise Invalid(label + ": 予報の時刻が1時間おきではありません")
        code, _ = _weather(w_code[i], w_precip[i], w_snow[i], 1, label)
        codes.append(code)
        temps.append(_round_half_up(_number(w_temp[i], -100, 70, label + " 予報の気温")))

    wind_speed, wind_dir = _wind(cur, "wind_speed_10m", "wind_direction_10m", label)
    entry = {
        "id": place["id"],
        "la": _short(place["lat"], 2),
        "lo": _short(place["lon"], 2),
        "t": t,
        "w": weather,
        "c": _round_half_up(_number(cur.get("cloud_cover"), 0, 100, label + " cloud_cover")),
        "p": _short(intensity),
        "tc": _short(_number(cur.get("temperature_2m"), -100, 70, label + " temperature_2m")),
        "ws": wind_speed,
        "wd": wind_dir,
        "f0": first,
        "fw": codes,
        "fc": temps,
    }
    elevation = data.get("elevation")
    hour = _round_half_up((t - times[0]) / 3600) if isinstance(times[0], int) else -1
    for speed_key, dir_key, level in UPPER_WINDS:
        if level == "850hPa" and not (isinstance(elevation, (int, float)) and elevation <= LOW_WIND_MAX_ELEVATION_M):
            continue
        try:  # 上空の風が欠けても、地点は捨てない。
            keys = ("wind_speed_" + level, "wind_direction_" + level)
            values = {k: hourly[k][hour] for k in keys} if hour >= 0 else {}
            entry[speed_key], entry[dir_key] = _wind(values, keys[0], keys[1], label, MAX_WIND_MS)
        except (Invalid, LookupError, TypeError):
            pass
    return entry


# ---- 取得 ----

def request_url(places):
    query = {
        "latitude": ",".join("%.2f" % p["lat"] for p in places),
        "longitude": ",".join("%.2f" % p["lon"] for p in places),
        "current": ",".join(CURRENT_VARS),
        "hourly": ",".join(HOURLY_VARS),
        "forecast_hours": str(REQUEST_HOURS),
        "timeformat": "unixtime",
        "wind_speed_unit": "ms",
    }
    return API_URL + "?" + urllib.parse.urlencode(query, safe=",")


def http_get(url, limit):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as res:
        body = res.read(limit + 1)
    if len(body) > limit:
        raise Invalid("応答が大きすぎます")
    return body


def fetch_chunk(places, get=http_get, sleep=time.sleep):
    """まとめて取り、地点と同じ順の一覧を返す。だめなら例外。"""
    url = request_url(places)
    waits = list(RETRY_WAITS)
    waited_for_minute = False
    while True:
        try:
            data = json.loads(get(url, MAX_RESPONSE_BYTES))
            if isinstance(data, dict) and len(places) == 1:
                data = [data]
            if not isinstance(data, list) or len(data) != len(places):
                raise Invalid("応答の地点の数が合いません")
            return data
        except urllib.error.HTTPError as e:
            reason = _error_reason(e) if e.code == 429 else ""
            e.close()
            if e.code == 429:
                if "Hourly" in reason or "Daily" in reason or "Monthly" in reason:
                    raise QuotaExhausted(reason) from e
                if waited_for_minute:
                    raise
                waited_for_minute = True
                sleep(MINUTE_LIMIT_WAIT)
                continue
            if e.code < 500 or not waits:
                raise
        except (OSError, ValueError, http.client.HTTPException):
            # 通信の失敗、途中で切れた JSON、数の違い。
            if not waits:
                raise
        sleep(waits.pop(0))


def _error_reason(error):
    try:
        return str(json.loads(error.read(2000)).get("reason", ""))
    except Exception:
        return ""


def fetch_all(places, get=http_get, sleep=time.sleep, log=print):
    """id → 応答の1件。取れなかったまとまりの地点は入らない。"""
    result = {}
    for start in range(0, len(places), CHUNK_SIZE):
        chunk = places[start:start + CHUNK_SIZE]
        label = "%d-%d番目" % (start + 1, start + len(chunk))
        try:
            data = fetch_chunk(chunk, get, sleep)
        except QuotaExhausted as e:
            log("上限に達したので中止: %s" % e)
            break
        except Exception as e:  # このまとまりだけあきらめて、次へ進む。
            log("%s の取得に失敗: %s" % (label, type(e).__name__))
            continue
        for place, item in zip(chunk, data):
            result[place["id"]] = item
    return result


def parse_each(places, items, parse, log):
    """id → parse(応答, 地点)。こわれた地点があっても全体を止めない。"""
    result = {}
    for place in places:
        if place["id"] not in items:
            continue
        try:
            check_item(items[place["id"]], place)
            result[place["id"]] = parse(items[place["id"]], place)
        except Exception as e:
            log("%s を飛ばします: %s" % (place["id"], e))
    return result


# ---- 地磁気(オーロラの見え方に使う) ----

def parse_kp(raw, now):
    """SWPC の一覧を、3時間おきの短い並びにする。無い枠は -1。"""
    values = {}
    for row in json.loads(raw):
        t = datetime.datetime.strptime(row["time_tag"], "%Y-%m-%dT%H:%M:%S")
        t = int(t.replace(tzinfo=datetime.timezone.utc).timestamp())
        values[t] = _number(row["kp"], 0, 9, "kp")
    first = int(now) // KP_STEP * KP_STEP - KP_PAST * KP_STEP
    k = [values.get(first + n * KP_STEP) for n in range(KP_SLOTS)]
    if all(v is None for v in k):
        raise Invalid("今の Kp がありません")
    return {"t0": first, "step": KP_STEP, "k": [-1 if v is None else _short(v, 2) for v in k]}


def check_kp(kp):
    if not isinstance(kp, dict) or not isinstance(kp.get("k"), list) or not 0 < len(kp["k"]) <= 64:
        raise Invalid("kp の形が違います")
    _integer(kp.get("t0"), 0, 1 << 40, "kp t0")
    _integer(kp.get("step"), KP_STEP, KP_STEP, "kp step")
    for v in kp["k"]:
        _number(v, -1, 9, "kp 値")


def fetch_kp(kp_get, previous, now, log):
    """今回の Kp。取れなければ前の配信の物を、今をまだ含んでいる間だけ使う。"""
    if kp_get is not None:
        try:
            return parse_kp(kp_get(KP_URL, MAX_PREVIOUS_BYTES), now)
        except Exception as e:  # 天気は Kp が無くても配る。
            log("Kp を取れません: %s: %s" % (type(e).__name__, e))
    old = previous.get("kp") if previous else None
    if old and old["t0"] <= now < old["t0"] + old["step"] * len(old["k"]):
        return old
    return None


# ---- 配信の組み立て ----

def check_entry(e):
    """配信の1地点が約束どおりか確かめる(前の配信を引き継ぐ前にも使う)。"""
    if not isinstance(e, dict) or not isinstance(e.get("id"), str):
        raise Invalid("地点の形が違います")
    label = e["id"]
    _number(e.get("la"), -90, 90, label + " la")
    _number(e.get("lo"), -180, 180, label + " lo")
    _integer(e.get("t"), 0, 1 << 40, label + " t")
    _integer(e.get("w"), 1, convert.SNOW, label + " w")
    _integer(e.get("c"), 0, 100, label + " c")
    _number(e.get("p"), 0, 10000, label + " p")
    _number(e.get("tc"), -100, 70, label + " tc")
    _number(e.get("ws"), 0, 150, label + " ws")
    _integer(e.get("wd"), 0, 359, label + " wd")
    for speed_key, dir_key, _ in UPPER_WINDS:
        if speed_key in e or dir_key in e:
            _number(e.get(speed_key), 0, MAX_WIND_MS, label + " " + speed_key)
            _integer(e.get(dir_key), 0, 359, label + " " + dir_key)
    _integer(e.get("f0"), 0, 1 << 40, label + " f0")
    fw, fc = e.get("fw"), e.get("fc")
    if not isinstance(fw, list) or not isinstance(fc, list) or len(fw) != FORECAST_SLOTS or len(fc) != FORECAST_SLOTS:
        raise Invalid(label + ": 予報の数が違います")
    for w in fw:
        _integer(w, 0, convert.SNOW, label + " fw")
    for c in fc:
        _integer(c, -100, 70, label + " fc")


def parse_previous(raw, log=print):
    """前の配信を読む。読めなければ None。こわれた地点は捨てる。"""
    if raw is None:
        return None
    try:
        feed = json.loads(raw)
        if feed.get("v") != FORMAT_VERSION:
            raise Invalid("形の版が違います")
        made = _integer(feed.get("made"), 0, 1 << 40, "made")
        entries = {}
        for e in feed["places"]:
            try:
                check_entry(e)
                entries[e["id"]] = e
            except Invalid as err:
                log("前の配信の地点を捨てます: %s" % err)
        result = {"made": made, "places": entries}
        if "kp" in feed:
            try:
                check_kp(feed["kp"])
                result["kp"] = feed["kp"]
            except Invalid as err:
                log("前の配信の Kp を捨てます: %s" % err)
        return result
    except Exception as e:
        log("前の配信は使えません: %s" % e)
        return None


def merge(places, fresh, previous, now):
    """今回の値を優先し、無い地点は前の値を引き継ぐ。古すぎる値は落とす。"""
    entries, carried, missing = [], 0, 0
    old = previous["places"] if previous else {}
    for p in places:
        e = fresh.get(p["id"])
        if e is None:
            e = old.get(p["id"])
            moved = e is not None and (e["la"] != _short(p["lat"], 2) or e["lo"] != _short(p["lon"], 2))
            if e is None or moved or not -UPSTREAM_MAX_SKEW_SEC <= now - e["t"] < MAX_AGE_SEC:
                missing += 1
                continue
            carried += 1
        entries.append(e)
    return entries, carried, missing


def make_feed(entries, now, kp=None):
    feed = {
        "v": FORMAT_VERSION,
        "made": int(now),
        "src": SOURCE_TEXT,
        "url": SOURCE_URL,
        "maxKm": MAX_DISTANCE_KM,
        "maxAge": MAX_AGE_SEC,
        "places": entries,
    }
    if kp:
        feed["kp"] = kp
    return feed


def encode_feed(feed):
    """書き出す前に全部確かめて、バイト列にする。"""
    for e in feed["places"]:
        check_entry(e)
    if "kp" in feed:
        check_kp(feed["kp"])
    raw = json.dumps(feed, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    if len(raw) > MAX_FEED_BYTES:
        raise Invalid("配信が大きすぎます: %d バイト" % len(raw))
    return raw


ABSENT = ("absent", None)


class Outcome:
    def __init__(self, status):
        self.status = status       # "publish" / "skip" / "fail"
        self.files = {}            # 配る時に置くファイル
        self.fresh = self.carried = self.missing = 0
        self.wind = "none"         # "first" / "new" / "kept" / "broken" / "none"
        self.wind_places = 0
        self.alert = False         # 配れても、持ち主に知らせる(実行を赤くする)


def build_wind(out, places, items, state_source, published_source, now, reset, log):
    """wind.json の中身を返す(無ければ None)。out.wind に何をしたかを書く。"""
    if reset:
        kind, previous, previous_raw = "first", None, None
    else:
        kind, previous, previous_raw = wind.choose_previous(state_source, published_source, log)
    if kind == "broken":
        log("前の風の配信が読めないので、作りません(0 から積み直さない)")
        out.wind, out.alert = "broken", True
        return None

    fresh = parse_each(places, items, lambda item, place: wind.series(item), log)
    keep = "kept" if previous else "none"
    if not fresh or (previous is None and len(fresh) < len(places) * wind.MIN_FIRST_RATIO):
        out.wind = keep
        out.wind_places = len(previous["places"]) if previous else 0
        return previous_raw
    try:
        doc = wind.advance(previous, places, fresh, now)
        raw = wind.encode(doc)
    except Exception as e:  # 風の失敗で、天気を止めない。
        log("風の配信を作れません: %s: %s" % (type(e).__name__, e))
        out.wind, out.alert = "broken", True
        return previous_raw
    out.wind = "new" if previous else "first"
    out.wind_places = len(doc["places"])
    return raw


def build(places, weather=ABSENT, wind_published=ABSENT, wind_state=ABSENT, now_fn=time.time,
          get=http_get, sleep=time.sleep, min_age=0, force=False, reset_wind=False, log=print,
          kp_get=None):
    """weather, wind_published, wind_state は前の物の (status, raw)。"""
    status, weather_raw = weather
    previous = parse_previous(weather_raw, log) if status == "found" else None
    age = now_fn() - previous["made"] if previous else None
    if not force and not reset_wind and age is not None and 0 <= age < min_age:
        log("前の配信がまだ新しい(%d 秒)ので、取りに行きません" % age)
        return Outcome("skip")
    recent = age is not None and age < ALERT_AGE_SEC

    out = Outcome("skip")
    items = fetch_all(places, get, sleep, log)
    now = now_fn()

    fresh = parse_each(places, items, lambda item, place: parse_location(item, place, now), log)
    entries, out.carried, out.missing = merge(places, fresh, previous, now)
    out.fresh = len(fresh)
    new_weather = None
    if fresh and len(entries) >= len(places) * MIN_USABLE_RATIO:
        new_weather = encode_feed(make_feed(entries, now, fetch_kp(kp_get, previous, now, log)))
    else:
        log("配れる地点が足りません(今回 %d、引き継ぎ %d、欠け %d)。前の天気を残します"
            % (out.fresh, out.carried, out.missing))
        out.alert = not recent

    wind_raw = build_wind(out, places, items, wind_state, wind_published, now, reset_wind, log)

    # Pages は丸ごと置き換わるので、作れなかった方は前の物をそのまま入れる。
    weather_file = new_weather or (weather_raw if previous else None)
    if weather_file is None or (new_weather is None and out.wind not in ("first", "new")):
        out.status = "skip" if recent else "fail"
        return out
    out.status = "publish"
    out.files["weather.json"] = weather_file
    if wind_raw is None and wind_published[0] == "found":
        try:  # 続きは作れなくても、公開中の正しい物は消さない
            wind.parse(wind_published[1])
            wind_raw = wind_published[1]
        except Invalid:
            pass
    if wind_raw is not None:
        out.files["wind.json"] = wind_raw
    out.files["index.html"] = INDEX_HTML.encode("utf-8")
    return out


def distance_km(lat1, lon1, lat2, lon2):
    a1, o1, a2, o2 = map(math.radians, (lat1, lon1, lat2, lon2))
    h = math.sin((a2 - a1) / 2) ** 2 + math.cos(a1) * math.cos(a2) * math.sin((o2 - o1) / 2) ** 2
    return 2 * 6371.0 * math.asin(min(1.0, math.sqrt(h)))


# ---- 実行 ----

INDEX_HTML = """<!doctype html>
<meta charset="utf-8">
<title>sora-weather-feed</title>
<p><a href="weather.json">weather.json</a> <a href="wind.json">wind.json</a></p>
<p><a href="https://open-meteo.com/">Weather data by Open-Meteo.com</a>
(<a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>).
Modified: converted to 9 weather types; winds accumulated for cloud motion.</p>
<p>Geomagnetic Kp: NOAA Space Weather Prediction Center (public domain).</p>
"""


def read_source(source, log=print):
    """前の物を読む。(status, raw)。"absent" は確かに無い時(404・ファイルが無い)だけ。"""
    if not source:
        return ABSENT
    try:
        if source.startswith(("https://", "http://")):
            sep = "&" if "?" in source else "?"  # 古いキャッシュを避ける
            return "found", http_get("%s%st=%d" % (source, sep, time.time()), MAX_PREVIOUS_BYTES)
        with open(source, "rb") as f:
            return "found", f.read(MAX_PREVIOUS_BYTES + 1)
    except urllib.error.HTTPError as e:
        e.close()
        log("%s: HTTP %d" % (source, e.code))
        return ABSENT if e.code == 404 else ("error", None)
    except FileNotFoundError:
        return ABSENT
    except Exception as e:
        log("前の配信を読めません: %s" % e)
        return "error", None


def write_file(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def set_output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s=%s\n" % (name, value))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--places", default="places.json")
    ap.add_argument("--out", default="_site")
    ap.add_argument("--previous", default="", help="公開中の配信の置き場(URL かフォルダー)")
    ap.add_argument("--state-remote", default="", help="風の状態の枝があるリモート(例: origin)")
    ap.add_argument("--min-age", type=int, default=0, help="前の配信がこの秒数より新しければ何もしない")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--reset-wind", action="store_true", help="風の積み上げを 0 から作り直す")
    args = ap.parse_args(argv)

    places = load_places(args.places)
    base = args.previous.rstrip("/")
    out = build(
        places,
        weather=read_source(base + "/weather.json" if base else ""),
        wind_published=read_source(base + "/wind.json" if base else ""),
        wind_state=state.load(args.state_remote) if args.state_remote else ABSENT,
        min_age=args.min_age, force=args.force, reset_wind=args.reset_wind, kp_get=http_get)

    set_output("publish", "true" if out.status == "publish" else "false")
    set_output("alert", "true" if out.alert else "false")
    set_output("wind", "true" if "wind.json" in out.files else "false")
    if out.status == "publish":
        os.makedirs(args.out, exist_ok=True)
        for name, data in out.files.items():
            write_file(os.path.join(args.out, name), data)
        line = "%s 天気 %d(今回 %d、引き継ぎ %d、欠け %d)%d バイト / 風 %s %d 地点 %d バイト" % (
            datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
            out.fresh + out.carried, out.fresh, out.carried, out.missing,
            len(out.files["weather.json"]), out.wind, out.wind_places,
            len(out.files.get("wind.json", b"")))
        print(line)
        set_output("summary", line)
    return 1 if out.status == "fail" else 0


if __name__ == "__main__":
    sys.exit(main())
