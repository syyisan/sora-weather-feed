#!/usr/bin/env python3
"""各地点の天気(MET Norway)と風・視程(NOAA GFS)を取り、配信用の weather.json と wind.json を作る。

標準ライブラリだけで動く。取れなかった地点は前に配った値を残し、
配れる物が足りない時は何も書かない(前の配信がそのまま残る)。
天気と風は別々に扱い、片方が作れなくても、もう片方は配る。
"""

import argparse
import datetime
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request

import gfs
import metno

import convert
import ovation
import state
import wind
from common import (Invalid, MAX_DISTANCE_KM, SOURCE_TEXT, SOURCE_URL, USER_AGENT, integer as _integer,
                    number as _number, round_half_up as _round_half_up, short as _short)

FORMAT_VERSION = 1
# これより高い土地は 850hPa の面が地面の下か、すぐ上になるので、weather.json では低い雲の風を省く。
LOW_WIND_MAX_ELEVATION_M = 1200
# 上空の風。項目の名前(速さ, 向き)と、元の変数の高さ。どちらも無くてよい項目。
UPPER_WINDS = (("ls", "ld", "850hPa"), ("hs", "hd", "400hPa"))
MAX_WIND_MS = wind.MAX_SPEED

MET_WIND_FACTOR = 0.7        # MET の地上の風は実測より強く出るので、この倍率で使う(実測に合わせた値)
# 予報と過ぎた時の地上の風(fwind・pwind)は、速さと向きを1つの数にする: 速さ(m/s の整数)×16 + 16方位。
# 0 は無風(0.5m/s 未満)で、向きは無い。向きは wd と同じ吹いて来る方角(0=北、4=東、8=南、12=西)。
WIND_DIRECTIONS = 16
MAX_WIND_STEP = 99
MAX_WIND_CODE = MAX_WIND_STEP * WIND_DIRECTIONS + WIND_DIRECTIONS - 1
NOW_STEP_SEC = 900           # 「今」の値の時刻の刻み。前後の1時間の値から寄せる。
MAX_PLACE_ERROR_KM = 10      # 応答の座標は、聞いた座標とほぼ同じになる
FORECAST_SLOTS = 16          # 1時間ごと。読む側が 3時間おきに 4つ選ぶ。
# 後で足した欄。fw2・fc2・fp2 は予報の続き(f0 の16時間後から8個)で、読む側が先の6枠を、
# 配信が古くても(6時間まで)埋められる長さ。pw・pc・pp は過ぎた時の「今」の値(1時間ごとに4つ)。
MORE_SLOTS = 8
PAST_HOURS = 4
# 湿度。rh は今、rh3 は予報の f0 から3時間おきの4個(f0 の9時間後まで)。
# 予報の湿度を読むのは配信が古い時だけで、6時間より古い配信は使わないので、これで足りる。
HUMID_SLOTS, HUMID_STEP = 4, 3
# 予報の雲の量 fcc は、f0 から1時間おきの3個。今のワールドの読み口が使うのは、先の2つの節目ぶん
# (f0 と f0+1時間の平均、f0+1時間と f0+2時間の平均)だけ。先の雲の量は xs にある。
FCC_SLOTS = 3
MAX_AGE_SEC = 6 * 3600       # これより古い地点の値は使わない。
ALERT_AGE_SEC = 3 * 3600     # 全部失敗した時、前の配信がこれより古ければ異常終了する。
UPSTREAM_MAX_SKEW_SEC = 3 * 3600
MIN_USABLE_RATIO = 0.6       # 使える地点がこの割合より少なければ配らない。
MAX_FEED_BYTES = 340_000     # 362地点で約210KB(雨や雪が多いと増える)。超えたら作りを見直す
# xs は1時間1字で、雲量(0〜10)と、降る物の種類(0〜3)と、雷の有無。gs は同じ並びの霧の段(0〜8)。
# 並びは 過ぎた4時間(pw と同じ枠)、今、fw、fw2。
SKY_NOW = PAST_HOURS
NO_SKY = "!"                 # xs の「値が無い」枠。読む側は pw・w・fw から作る
NO_FOG = "0"
# 霧の段の境目(視程 m)。これより短いものの数が段になる: 10km 以上は 0、1km 未満は 4 以上、50m 未満は 8。
FOG_LIMITS_M = (10000, 5000, 2000, 1000, 500, 200, 100, 50)
FOG_LEVEL_OF_SYMBOL = 4      # MET の記号が霧の時は、少なくともこの段(1km 未満)
FOG_DRY_MM_H = 0.1           # これ以上の雨や雪がある時の視程の落ちは、霧にしない
FOG_HUMIDITY = 90            # 記号が霧でない時は、湿度がこれ以上の時だけ霧にする
MAX_PREVIOUS_BYTES = 1_000_000
# 地磁気の Kp 指数(実測と3日先までの予報)。NOAA SWPC の物は米国政府の公有。
KP_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json"
KP_STEP = 3 * 3600
KP_PAST, KP_SLOTS = 8, 24    # 今の1日前から2日先まで

# オーロラの分布の短時間予報(OVATION)。NOAA SWPC の物は米国政府の公有。
OVATION_URL = "https://services.swpc.noaa.gov/json/ovation_aurora_latest.json"
MAX_OVATION_BYTES = 3_000_000      # 今は約0.9MB
OVATION_SECONDS = 60               # 取り終えるまでの全体の時間切れ

_ID_PATTERN = re.compile(r"[a-z0-9_]{1,32}")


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
        if "alt" in p:
            _integer(p["alt"], -500, 9000, pid + " の alt")
    return places


# ---- 地上の風 ----

def surface_wind(met_speed, met_from, ground):
    """(速さ m/s, 吹いて来る方角)。速さは、GFS(陸の点)と弱めた MET の平均(どちらか片方より実測に近い)。

    向きは GFS。ground(GFS の東と北の成分)が無い時は、弱めた MET だけを使う。
    """
    met_speed *= MET_WIND_FACTOR
    if not ground:
        return met_speed, met_from
    gfs_speed, wind_from = wind.from_uv(*ground)
    return (gfs_speed + met_speed) / 2, wind_from


def wind_code(speed, wind_from):
    step = min(_round_half_up(speed), MAX_WIND_STEP)
    if step <= 0:
        return 0
    return step * WIND_DIRECTIONS + _round_half_up(wind_from * WIND_DIRECTIONS / 360) % WIND_DIRECTIONS


# ---- 空の値(雲量・降る物・雷・霧) ----

def sky_char(cloud_percent, fall, thunder):
    """xs の1字。値 = 雲量(10分量) + 11 ×(種類 + 4 × 雷)を 35 に足す。JSON で逃がす \\ は飛ばす。"""
    tenths = _round_half_up(min(max(cloud_percent, 0), 100) / 10)
    code = 35 + tenths + 11 * (fall + 4 * int(thunder))
    return chr(code if code < ord("\\") else code + 1)


SKY_CHARS = frozenset(sky_char(c * 10, f, t) for c in range(11) for f in range(4) for t in (0, 1)) | {NO_SKY}
FOG_CHARS = frozenset("012345678")


def fog_level(fog_symbol, precipitation, humidity, visibility):
    """霧の段 0〜8。visibility(m)と humidity は、無ければ None。"""
    band = 0 if visibility is None else sum(visibility < limit for limit in FOG_LIMITS_M)
    if fog_symbol:
        return max(band, FOG_LEVEL_OF_SYMBOL)
    if precipitation < FOG_DRY_MM_H and humidity is not None and humidity >= FOG_HUMIDITY:
        return band
    return 0


def sky_slot(symbol, precipitation, cloud, humidity, visibility):
    """1つの時刻の (xs の字, gs の字)。知らない記号は値なし。"""
    weather = convert.classify(symbol, precipitation)
    if weather == convert.UNKNOWN:
        return NO_SKY, NO_FOG
    fog = fog_level(weather == convert.FOG, precipitation, humidity, visibility)
    return sky_char(cloud, *convert.precipitation(symbol)), str(fog)


# ---- 値の確かめ ----

def check_item(record, place):
    """記録の1件が、この地点の物か確かめる。"""
    label = place["id"]
    if not isinstance(record, dict):
        raise Invalid(label + ": 応答の形が違います")
    lat = _number(record.get("lat"), -90, 90, label + " lat")
    lon = _number(record.get("lon"), -180, 180, label + " lon")
    if distance_km(lat, lon, place["lat"], place["lon"]) > MAX_PLACE_ERROR_KM:
        raise Invalid(label + ": 別の場所の応答です")


def parse_location(record, place, now, upper=None, surface=None, sight=None):
    """MET の1地点の記録(metno.extract)を、天気の配信の1地点にする。使えなければ Invalid。"""
    label = place["id"]
    check_item(record, place)
    hours = record["hours"]
    t = int(now) - int(now) % NOW_STEP_SEC
    i = next((i for i, h in enumerate(hours) if h[metno.T] <= t < h[metno.T] + 3600), None)
    if i is None or i + FORECAST_SLOTS >= len(hours):
        raise Invalid(label + ": 予報が今の時刻から足りません(古いデータ)")
    here, after = hours[i], hours[i + 1]
    weather = convert.classify(here[metno.SYMBOL], here[metno.PRECIP])
    if weather == convert.UNKNOWN:
        raise Invalid(label + ": 知らない天気の記号です: %r" % (here[metno.SYMBOL],))

    codes, temps, rains, winds, clouds = [], [], [], [], []
    ahead = hours[i + 1:i + 1 + FORECAST_SLOTS + MORE_SLOTS]
    if len(ahead) < FORECAST_SLOTS + MORE_SLOTS:  # 続きがそろわない時は、続きを出さない
        ahead = ahead[:FORECAST_SLOTS]
    for n, row in enumerate(ahead, 1):
        if row[metno.T] != here[metno.T] + n * 3600:
            raise Invalid(label + ": 予報の時刻が1時間おきではありません")
        codes.append(convert.classify(row[metno.SYMBOL], row[metno.PRECIP]))
        temps.append(_round_half_up(_number(row[metno.TEMP], -100, 70, label + " 予報の気温")))
        rains.append(_short(row[metno.PRECIP]))
        clouds.append(_round_half_up(row[metno.CLOUD]))
        winds.append(wind_code(*surface_wind(row[metno.SPEED], row[metno.FROM],
                                             surface.at(label, row[metno.T]) if surface else None)))

    f = (t - here[metno.T]) / 3600

    def between(column):
        return here[column] + (after[column] - here[column]) * f

    turn = (after[metno.FROM] - here[metno.FROM] + 180) % 360 - 180  # 近い方へ回す
    wind_speed, wind_from = surface_wind(between(metno.SPEED), here[metno.FROM] + turn * f,
                                         surface.at(label, t) if surface else None)
    humidity = record.get("rh")
    if not isinstance(humidity, list) or len(humidity) != len(hours):
        humidity = None

    def visibility(at):
        value = sight.at(label, at) if sight else None
        return None if value is None else math.exp(value[0])

    sky = [sky_slot(here[metno.SYMBOL], here[metno.PRECIP], between(metno.CLOUD),
                    humidity[i] + (humidity[i + 1] - humidity[i]) * f if humidity else None, visibility(t))]
    for n, row in enumerate(ahead, 1):
        sky.append(sky_slot(row[metno.SYMBOL], row[metno.PRECIP], row[metno.CLOUD],
                            humidity[i + n] if humidity else None, visibility(row[metno.T])))

    entry = {
        "id": place["id"],
        "la": _short(place["lat"], 2),
        "lo": _short(place["lon"], 2),
        "t": t,
        "w": weather,
        "c": _round_half_up(between(metno.CLOUD)),
        "p": _short(here[metno.PRECIP]),
        "tc": _short(between(metno.TEMP)),
        "ws": _short(wind_speed),
        "wd": _round_half_up(wind_from) % 360,
        "f0": after[metno.T],
        "fw": codes[:FORECAST_SLOTS],
        "fc": temps[:FORECAST_SLOTS],
        "fp": rains[:FORECAST_SLOTS],
        "fcc": clouds[:FCC_SLOTS],
        "fwind": winds,  # fw に fw2 を続けた物と同じ並び・同じ数
        "xs": NO_SKY * PAST_HOURS + "".join(x for x, _ in sky),  # 過ぎた枠は add_past が入れる
    }
    fog = NO_FOG * PAST_HOURS + "".join(g for _, g in sky)
    if fog.strip(NO_FOG):  # 霧がどこにも無い地点は出さない
        entry["gs"] = fog
    if len(codes) > FORECAST_SLOTS:
        entry["fw2"], entry["fc2"] = codes[FORECAST_SLOTS:], temps[FORECAST_SLOTS:]
        # 雪と大雪を分ける時と、降る量がある時に要る(無い欄は 0 と読む)
        if convert.SNOW in entry["fw2"] or any(rains[FORECAST_SLOTS:]):
            entry["fp2"] = rains[FORECAST_SLOTS:]
    add_humidity(entry, record, i, f)
    uv = upper.at(label, t) if upper else None
    if uv:  # 上空の風が無くても、地点は捨てない(読む側は地上の風で代える)
        elevation = record.get("alt")
        for n, (speed_key, dir_key, level) in enumerate(UPPER_WINDS):
            if level == "850hPa" and not (elevation is not None and elevation <= LOW_WIND_MAX_ELEVATION_M):
                continue
            speed, direction = wind.from_uv(uv[2 * n], uv[2 * n + 1])
            if speed <= MAX_WIND_MS:
                entry[speed_key], entry[dir_key] = _short(speed), _round_half_up(direction) % 360
    check_entry(entry)
    return entry


def add_humidity(entry, record, i, f):
    """rh(今。前後の1時間の値から寄せる)と rh3(予報の3時間おき)を足す。無い時は欄を出さない。"""
    humidity = record.get("rh")
    if not isinstance(humidity, list) or len(humidity) != len(record["hours"]):
        return
    entry["rh"] = _round_half_up(humidity[i] + (humidity[i + 1] - humidity[i]) * f)
    # f0 = hours[i + 1]。hours は1時間おき(metno.extract が切れ目で打ち切る)
    ahead = humidity[i + 1:i + 1 + HUMID_SLOTS * HUMID_STEP:HUMID_STEP]
    entry["rh3"] = [_round_half_up(v) for v in ahead]


# ---- 取得(天気は metno.py、上空の風は gfs.py。ここは前の配信と NOAA SWPC) ----

def http_get(url, limit):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as res:
        body = res.read(limit + 1)
    if len(body) > limit:
        raise Invalid("応答が大きすぎます")
    return body


def http_get_within(url, limit, seconds=OVATION_SECONDS, opener=urllib.request.urlopen, clock=time.monotonic):
    """http_get と同じだが、少しずつ送られ続けても、全体の時間で打ち切る。"""
    end = clock() + seconds
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    parts, size = [], 0
    with opener(req, timeout=30) as res:
        while True:
            chunk = res.read1(65536)
            if not chunk:
                return b"".join(parts)
            parts.append(chunk)
            size += len(chunk)
            if size > limit:
                raise Invalid("応答が大きすぎます")
            if clock() > end:
                raise Invalid("時間切れです")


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


def fetch_ovation(ovation_get, now, log):
    """今回の OVATION を縮めた物。取れない・おかしい・古い時は None(項目を出さない)。"""
    if ovation_get is None:
        return None
    try:
        return ovation.parse(ovation_get(OVATION_URL, MAX_OVATION_BYTES), now)
    except Exception as e:  # 天気は OVATION が無くても配る。
        log("OVATION を使えません: %s: %s" % (type(e).__name__, e))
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
    if "fp" in e:  # 後で足した欄。引き継ぐ前の配信には無いことがある
        if not isinstance(e["fp"], list) or len(e["fp"]) != FORECAST_SLOTS:
            raise Invalid(label + ": 予報の降水の数が違います")
        for a in e["fp"]:
            _number(a, 0, 10000, label + " fp")
    check_more(e)
    check_past(e)
    check_humidity(e)
    check_forecast_wind(e)
    check_past_wind(e)
    check_forecast_cloud(e)
    check_clouds(e)
    check_fog(e)


def _list(e, key, count):
    v = e.get(key)
    if not isinstance(v, list) or len(v) != count:
        raise Invalid("%s: %s の数が違います" % (e["id"], key))
    return v


def check_more(e):
    """予報の続き。fw2 と fc2 はそろって有るか無いか。fp2 はそのうちの一部だけにある。"""
    if not {"fw2", "fc2", "fp2"} & e.keys():
        return
    for w in _list(e, "fw2", MORE_SLOTS):
        _integer(w, 0, convert.SNOW, e["id"] + " fw2")
    for c in _list(e, "fc2", MORE_SLOTS):
        _integer(c, -100, 70, e["id"] + " fc2")
    if "fp2" in e:
        for a in _list(e, "fp2", MORE_SLOTS):
            _number(a, 0, 10000, e["id"] + " fp2")


def check_past(e):
    """過ぎた時の値。pw が 0 の枠は「無し」で、pc は null。pp は雪の枠か、降った枠がある時だけ。"""
    if not {"pw", "pc", "pp"} & e.keys():
        return
    pw = _list(e, "pw", PAST_HOURS)
    for w, c in zip(pw, _list(e, "pc", PAST_HOURS)):
        if _integer(w, 0, convert.SNOW, e["id"] + " pw") == convert.UNKNOWN:
            if c is not None:
                raise Invalid(e["id"] + ": 無い枠に気温があります")
        else:
            _integer(c, -100, 70, e["id"] + " pc")
    if "pp" in e:
        for a in _list(e, "pp", PAST_HOURS):
            _number(a, 0, 10000, e["id"] + " pp")


def check_humidity(e):
    """湿度。後で足した欄で、rh3 は無いことがある。"""
    if "rh" in e or "rh3" in e:
        _integer(e.get("rh"), 0, 100, e["id"] + " rh")
    if "rh3" in e:
        for v in _list(e, "rh3", HUMID_SLOTS):
            _integer(v, 0, 100, e["id"] + " rh3")


def check_forecast_wind(e):
    """予報の風。後で足した欄。数は、予報の続きがある時は24、無い時は16。"""
    if "fwind" not in e:
        return
    v = e["fwind"]
    if not isinstance(v, list) or len(v) not in (FORECAST_SLOTS, FORECAST_SLOTS + MORE_SLOTS):
        raise Invalid(e["id"] + ": fwind の数が違います")
    for a in v:
        _integer(a, 0, MAX_WIND_CODE, e["id"] + " fwind")


def check_past_wind(e):
    """過ぎた時の風。無い枠は null。"""
    if "pwind" not in e:
        return
    for a in _list(e, "pwind", PAST_HOURS):
        if a is not None:
            _integer(a, 0, MAX_WIND_CODE, e["id"] + " pwind")


def check_forecast_cloud(e):
    """予報の雲の量(%)。後で足した欄。"""
    if "fcc" in e:
        for v in _list(e, "fcc", FCC_SLOTS):
            _integer(v, 0, 100, e["id"] + " fcc")


def _check_slots(e, key, allowed):
    """xs・gs: 過ぎた4 + 今 + fw(+ fw2)の数の字。"""
    if key not in e:
        return
    v = e[key]
    count = SKY_NOW + 1 + FORECAST_SLOTS + (MORE_SLOTS if "fw2" in e else 0)
    if not isinstance(v, str) or len(v) != count or not allowed.issuperset(v):
        raise Invalid("%s: %s の形が違います" % (e["id"], key))


def check_clouds(e):
    _check_slots(e, "xs", SKY_CHARS)


def check_fog(e):
    _check_slots(e, "gs", FOG_CHARS)


def add_past(entry, old):
    """entry(今回の値)に、過ぎた時の「今」の値を足す。

    予報ではなく、その時に配った値だけを使う。1時間に1つで、同じ時に2回配った時は初めの方。
    枠は entry の t を含む時までの4つ(UTC の時)。配れなかった時の枠は「無し」。
    """
    hour = entry["t"] // 3600
    seen = {}  # UTC の時 → (天候, 気温, 降水, xs の字, gs の字)
    winds = {}  # UTC の時 → 風(wind_code)。pwind が無い配信から引き継ぐ時は、天候だけがある時もある
    if old and old["la"] == entry["la"] and old["lo"] == entry["lo"] and old["t"] <= entry["t"]:
        then = old["t"] // 3600

        def sky(i, weather):
            """前の配信の i 番目の枠。xs が無い配信(足す前の形)の枠は値なし。gs が無い霧は段 4。"""
            fog = old["gs"][i] if "gs" in old else str(FOG_LEVEL_OF_SYMBOL) if weather == convert.FOG else NO_FOG
            return old["xs"][i] if "xs" in old else NO_SKY, fog

        if "pw" in old:
            for i, w in enumerate(old["pw"]):
                if w != convert.UNKNOWN:
                    seen[then - (PAST_HOURS - 1) + i] = (
                        w, old["pc"][i], old["pp"][i] if "pp" in old else 0) + sky(i, w)
        seen.setdefault(then, (old["w"], _round_half_up(old["tc"]), old["p"]) + sky(SKY_NOW, old["w"]))
        if "pwind" in old:
            for i, v in enumerate(old["pwind"]):
                if v is not None:
                    winds[then - (PAST_HOURS - 1) + i] = v
        winds.setdefault(then, wind_code(old["ws"], old["wd"]))
    xs, gs = entry["xs"], entry.get("gs", NO_FOG * len(entry["xs"]))
    seen.setdefault(hour, (entry["w"], _round_half_up(entry["tc"]), entry["p"], xs[SKY_NOW], gs[SKY_NOW]))
    winds.setdefault(hour, wind_code(entry["ws"], entry["wd"]))
    past_hours = range(hour - PAST_HOURS + 1, hour + 1)
    rows = [seen.get(h, (convert.UNKNOWN, None, 0, NO_SKY, NO_FOG)) for h in past_hours]
    entry["pwind"] = [winds.get(h) for h in past_hours]
    entry["pw"] = [r[0] for r in rows]
    entry["pc"] = [r[1] for r in rows]
    if convert.SNOW in entry["pw"] or any(r[2] for r in rows):
        entry["pp"] = [r[2] for r in rows]
    entry["xs"] = "".join(r[3] for r in rows) + xs[PAST_HOURS:]
    fog = "".join(r[4] for r in rows) + gs[PAST_HOURS:]
    if fog.strip(NO_FOG):
        entry["gs"] = fog
    else:
        entry.pop("gs", None)


def drop_bad_extras(e, log):
    """前の配信の、予報の続き・過ぎた値・湿度・風・空の値がこわれていれば、その欄だけを捨てる。"""
    if not isinstance(e, dict) or not isinstance(e.get("id"), str):
        return
    for check, keys in ((check_more, ("fw2", "fc2", "fp2")), (check_past, ("pw", "pc", "pp")),
                        (check_humidity, ("rh", "rh3")),
                        (check_forecast_wind, ("fwind",)), (check_past_wind, ("pwind",)),
                        (check_forecast_cloud, ("fcc",)), (check_clouds, ("xs",)), (check_fog, ("gs",))):
        try:
            check(e)
        except Invalid as err:
            log("前の配信の欄を捨てます: %s" % err)
            for key in keys:
                e.pop(key, None)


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
                drop_bad_extras(e, log)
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


def make_feed(entries, now, kp=None, au=None):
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
    if au:
        feed["au"] = au
    return feed


def encode_feed(feed):
    """書き出す前に全部確かめて、バイト列にする。"""
    for e in feed["places"]:
        check_entry(e)
    if "kp" in feed:
        check_kp(feed["kp"])
    if "au" in feed:
        ovation.check(feed["au"])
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
        self.note = ""             # 記録に残す、取得の内訳


def build_wind(out, places, records, upper, cache, state_source, published_source, now, reset, log):
    """wind.json の中身を返す(無ければ None)。out.wind に何をしたかを書く。

    上空の風は GFS。取れない時は、前の配信の予報がまだ先まで届くなら前の物のまま、
    届かなくなったら(前の配信が無い時も)地上の風からの近似で続ける。
    """
    if reset:
        kind, previous, previous_raw = "first", None, None
    else:
        kind, previous, previous_raw = wind.choose_previous(state_source, published_source, log)
    if kind == "broken":
        log("前の風の配信が読めないので、作りません(0 から積み直さない)")
        out.wind, out.alert = "broken", True
        return None

    keep = "kept" if previous else "none"
    fresh, approximate, until = {}, False, None
    if upper:
        for p in places:
            try:
                fresh[p["id"]] = wind.series(upper.points(p["id"]))
            except Invalid as e:
                log("%s の風を飛ばします: %s" % (p["id"], e))
        until = upper.until
    else:
        if previous:  # 前の配信の点のうち、GFS から作った最後の時刻
            count = len(next(iter(previous["places"].values()))["l"]["s"])
            until = cache.get("windUntil", previous["t0"] + (count - 1) * wind.STEP_SEC)
        if not previous or until < now + gfs.MIN_AHEAD_SEC:
            approximate = True
            log("GFS が使えないので、地上の風からの近似で続けます")
            for p in places:
                if p["id"] not in records:
                    continue
                old = previous["places"].get(p["id"]) if previous else None
                try:
                    fresh[p["id"]] = wind.surface_series(
                        records[p["id"]]["hours"], p["lat"], old,
                        previous["t0"] if previous else 0, until or 0)
                except Exception as e:
                    log("%s の風を飛ばします: %s" % (p["id"], e))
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
    if approximate:
        out.wind, out.alert = "approx", True
        cache["windUntil"] = until or 0
    else:
        out.wind = "new" if previous else "first"
        cache["windUntil"] = until
    out.wind_places = len(doc["places"])
    return raw


def build(places, weather=ABSENT, wind_published=ABSENT, wind_state=ABSENT, now_fn=time.time,
          get=metno.http_get, sleep=time.sleep, min_age=0, force=False, reset_wind=False, log=print,
          gfs_get=gfs.http_get, cache=None, jitter=0,
          kp_get=None, ovation_get=None):
    """weather, wind_published, wind_state は前の物の (status, raw)。cache は取得の置き場(書き換える)。"""
    status, weather_raw = weather
    previous = parse_previous(weather_raw, log) if status == "found" else None
    age = now_fn() - previous["made"] if previous else None
    if not force and not reset_wind and age is not None and 0 <= age < min_age:
        log("前の配信がまだ新しい(%d 秒)ので、取りに行きません" % age)
        return Outcome("skip")
    recent = age is not None and age < ALERT_AGE_SEC

    out = Outcome("skip")
    cache = {} if cache is None else cache
    records, met = metno.fetch_all(places, cache, get, sleep, now_fn, log, jitter=jitter)
    upper = gfs.load(places, cache, now_fn(), gfs_get, log)
    surface = gfs.load_surface(places, cache, now_fn(), gfs_get, log)
    sight = gfs.load_visibility(places, cache, now_fn(), gfs_get, log)
    now = now_fn()
    out.alert = met.alert
    cycle = lambda g: time.strftime("%d日%H時の周期", time.gmtime(g.cycle)) if g else "なし"
    out.note = "MET 問い合わせ %d(304 %d、置き場 %d、失敗 %d)、GFS 上空 %s、地上 %s、視程 %s" % (
        met.requests, met.not_modified, met.cached, met.failed, cycle(upper), cycle(surface), cycle(sight))

    fresh = parse_each(places, records, lambda item, place: parse_location(item, place, now, upper, surface, sight), log)
    for pid, entry in fresh.items():
        add_past(entry, previous["places"].get(pid) if previous else None)
    entries, out.carried, out.missing = merge(places, fresh, previous, now)
    out.fresh = len(fresh)
    new_weather = None
    if fresh and len(entries) >= len(places) * MIN_USABLE_RATIO:
        new_weather = encode_feed(make_feed(entries, now, fetch_kp(kp_get, previous, now, log),
                                            fetch_ovation(ovation_get, now, log)))
    else:
        log("配れる地点が足りません(今回 %d、引き継ぎ %d、欠け %d)。前の天気を残します"
            % (out.fresh, out.carried, out.missing))
        out.alert = out.alert or not recent

    wind_raw = build_wind(out, places, records, upper, cache, wind_state, wind_published, now, reset_wind, log)

    # Pages は丸ごと置き換わるので、作れなかった方は前の物をそのまま入れる。
    weather_file = new_weather or (weather_raw if previous else None)
    if weather_file is None or (new_weather is None and out.wind not in ("first", "new", "approx")):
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
<p><a href="https://api.met.no/">Data from MET Norway</a>
(<a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>). Winds: NOAA GFS (public domain) and MET Norway.
Visibility: NOAA GFS.
Modified: converted to 9 weather types; cloud cover, precipitation type and thunder packed per hour;
fog levels derived from visibility, humidity and precipitation; winds accumulated for cloud motion.</p>
<p>Geomagnetic Kp and aurora forecast (OVATION): NOAA Space Weather Prediction Center (public domain).
Modified: the aurora map is reduced to a band shape in 24 magnetic longitudes per hemisphere.</p>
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
    ap.add_argument("--cache", default="", help="取得の置き場のファイル(MET の決まりを実行をまたいで守る)")
    ap.add_argument("--jitter", type=int, default=0, help="問い合わせの前に、この秒数までの間を無作為に置く")
    args = ap.parse_args(argv)

    places = load_places(args.places)
    metno.check_user_agent()
    base = args.previous.rstrip("/")
    cache = metno.load_cache(args.cache) if args.cache else {}
    out = build(
        places, cache=cache, jitter=args.jitter,
        weather=read_source(base + "/weather.json" if base else ""),
        wind_published=read_source(base + "/wind.json" if base else ""),
        wind_state=state.load(args.state_remote) if args.state_remote else ABSENT,
        min_age=args.min_age, force=args.force, reset_wind=args.reset_wind, kp_get=http_get,
        ovation_get=http_get_within)

    if args.cache:  # 配れなくても、取った物と控える時刻は残す
        metno.save_cache(args.cache, cache)
    if out.note:
        print(out.note)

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
