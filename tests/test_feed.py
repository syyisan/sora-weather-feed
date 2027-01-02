"""python3 -m unittest discover -s tests"""

import calendar
import functools
import gzip
import hashlib
import http.server
import io
import datetime
import json
import math
import os
import re
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import build_feed as bf  # noqa: E402
import common  # noqa: E402
import convert as cv  # noqa: E402
import gfs  # noqa: E402
import metno  # noqa: E402
import reader  # noqa: E402
import wind  # noqa: E402

MIHON = os.path.join(ROOT, "tests", "mihon")
REAL_SURFACE_GRID = gfs.SURFACE_GRID
gfs.SURFACE_GRID = (72, 37)  # 検査では粗い格子にする(本物は 100万点で、検査には重い)
NOW = 1_800_000_000 - (1_800_000_000 % 3600) + 15 * 60  # 毎時15分
HOUR0 = NOW - 15 * 60
SAMPLE_NOW = calendar.timegm((2026, 12, 31, 23, 15, 0))  # 実物の見本を取った時刻

PLACES = [
    {"id": "tokyo", "lat": 35.69, "lon": 139.69},
    {"id": "sydney", "lat": -33.87, "lon": 151.21},
    {"id": "reykjavik", "lat": 64.15, "lon": -21.94},
]
# 偽の GFS の風: (850hPa の速さ, 向き), (400hPa の速さ, 向き)、地上の (速さ, 向き)
UPPER = ((10.0, 200.0), (110.0, 251.0))
GROUND = (4.0, 300.0)


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def reply(place, now=NOW, temp=11.34, symbol="lightrain_day", cloud=90.0, precip=0.3,
          speed=3.44, direction=360.0, elevation=40, humidity=60.0):
    """MET の compact の応答の形をした物。気温は1時間ごとに1℃上がる。"""
    start = now - now % 3600

    def row(i):
        data = {"instant": {"details": {
            "air_temperature": temp + i % 24, "cloud_area_fraction": cloud,
            "wind_speed": speed, "wind_from_direction": direction}}}
        if humidity is not None:  # 湿度は1時間ごとに1%上がる
            data["instant"]["details"]["relative_humidity"] = humidity + i % 24
        span = "next_1_hours" if i < 60 else "next_6_hours"
        data[span] = {"summary": {"symbol_code": symbol if i == 0 else "cloudy"},
                      "details": {"precipitation_amount": precip if i == 0 else 0.0}}
        return {"time": iso(start + (i if i < 60 else 60 + (i - 60) * 6) * 3600), "data": data}

    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [place["lon"], place["lat"], elevation]},
        "properties": {
            "meta": {"updated_at": iso(start - 3600), "units": dict(metno.UNITS, relative_humidity="%")},
            "timeseries": [row(i) for i in range(70)],
        },
    }


def place_in(url):
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    return {"lat": float(q["lat"][0]), "lon": float(q["lon"][0])}


def met_answer(body, now=NOW, status=200, **headers):
    head = {"expires": metno.email.utils.formatdate(now + 1800, usegmt=True),
            "last-modified": metno.email.utils.formatdate(now - 600, usegmt=True)}
    head.update(headers)
    return status, head, body


def ok_get(url, headers, now=NOW, **kw):
    return met_answer(json.dumps(reply(place_in(url), now, **kw)).encode(), now)


def record(place=PLACES[0], now=NOW, **kw):
    return metno.extract(json.dumps(reply(place, now, **kw)).encode())


def grib(cycle, hour, level, parameter, value, size=(gfs.NI, gfs.NJ), surface=100, discipline=0, category=2):
    """全部の点が同じ値の GRIB2(詰め方 5.0、幅 0 ビット)。"""
    def section(number, length, fields):
        body = bytearray(length)
        struct.pack_into(">IB", body, 0, length, number)
        for offset, fmt, values in fields:
            struct.pack_into(fmt, body, offset, *values)
        return bytes(body)

    when = time.gmtime(cycle)
    ni, nj = size
    count, step = ni * nj, 360_000_000 // ni
    body = (section(1, 21, [(12, ">HBBBBB", when[:6])]) +
            section(3, 72, [(6, ">I", (count,)), (30, ">II", (ni, nj)),
                            (46, ">II", (90_000_000, 0)), (63, ">II", (step, step))]) +
            section(4, 34, [(9, ">BB", (category, parameter)), (17, ">B", (1,)), (18, ">I", (hour,)),
                            (22, ">B", (surface,)),
                            (24, ">I", (level * 100 if surface == 100 else level,))]) +
            section(5, 21, [(5, ">I", (count,)), (11, ">f", (value,))]) +
            section(6, 6, [(5, ">B", (255,))]) + section(7, 5, []) + b"7777")
    return b"GRIB\0\0" + bytes([discipline, 2]) + struct.pack(">Q", 16 + len(body)) + body


class FakeGfs:
    """偽の置き場。newest より新しい周期は 404。down の時は通信の失敗。"""

    def __init__(self, upper=UPPER, newest=None, down=False, ground=GROUND, land=1.0, visibility=24000.0):
        self.upper, self.newest, self.down = upper, newest, down
        self.ground, self.land, self.visibility = ground, land, visibility
        self.urls = []

    def ground_fields(self, cycle, hour):
        speed, direction = self.ground
        a = math.radians(direction)
        size = gfs.SURFACE_GRID
        seen = [] if self.visibility is None else [
            ("VIS", "surface", grib(cycle, hour, 0, 0, self.visibility, size, 1, 0, 19))]
        return seen + [("LAND", "surface", grib(cycle, hour, 0, 0, self.land, size, 1, 2, 0)),
                ("UGRD", "10 m above ground", grib(cycle, hour, 10, 2, -speed * math.sin(a), size, 103)),
                ("VGRD", "10 m above ground", grib(cycle, hour, 10, 3, -speed * math.cos(a), size, 103))]

    def fields(self, cycle, hour):
        out = []
        for i, level in enumerate(gfs.LEVELS):
            speed, direction = self.upper[i]
            a = math.radians(direction)
            out.append([("UGRD", level, grib(cycle, hour, level, 2, -speed * math.sin(a))),
                        ("VGRD", level, grib(cycle, hour, level, 3, -speed * math.cos(a)))])
        return out[1] + out[0]  # 本物と同じく 400 が先

    def __call__(self, url, limit, byte_range=None):
        self.urls.append(url)
        if self.down:
            raise urllib.error.URLError("down")
        name = url.split("/")
        day, hh, file = name[-4][4:], name[-3], name[-1]
        cycle = calendar.timegm(time.strptime(day + hh, "%Y%m%d%H"))
        hour = int(file.split(".f")[1][:3])
        if self.newest is not None and cycle > self.newest:
            raise http_error(404)
        items = []
        if ".0p25." in file:
            for item in self.ground_fields(cycle, hour):
                items += [item, ("TMP", "surface", b"x" * 9)]  # 間の要らない項目
        else:
            for fname, level, data in self.fields(cycle, hour):
                items.append((fname, "%d mb" % level, data))
                if fname == "VGRD":
                    items.append(("ABSV", "%d mb" % level, b"x" * 9))  # 間の要らない項目
        if url.endswith(".idx"):
            lines, offset = [], 0
            for n, (fname, level, data) in enumerate(items, 1):
                lines.append("%d:%d:d=%s%s:%s:%s:fcst:" % (n, offset, day, hh, fname, level))
                offset += len(data)
            return ("\n".join(lines) + "\n").encode()
        whole = b"".join(data for _, _, data in items)
        return whole[byte_range[0]:byte_range[1] + 1]


def http_error(code, reason=""):
    body = io.BytesIO(json.dumps({"error": True, "reason": reason}).encode())
    return urllib.error.HTTPError("http://x", code, "x", {}, body)


def build(places=PLACES, previous=None, now=NOW, get=None, **kw):
    get = get or (lambda url, headers: ok_get(url, headers, now))
    if previous is not None:
        kw.setdefault("weather", ("found", previous))
    kw.setdefault("gfs_get", FakeGfs())
    return bf.build(places, now_fn=lambda: now, get=get,
                    sleep=lambda s: None, log=lambda m: None, **kw)


def down(*args):
    raise urllib.error.URLError("down")


def raw_of(outcome):
    return outcome.files["weather.json"]


def feed_of(outcome):
    return json.loads(raw_of(outcome))


class ConvertTest(unittest.TestCase):
    # 公式の一覧(weathericons の weather/legend.csv)の全部。s が重なる綴りも含む。
    OFFICIAL = {
        cv.SUNNY: "clearsky fair",
        cv.PARTLY_CLOUDY: "partlycloudy",
        cv.CLOUDY: "cloudy",
        cv.FOG: "fog",
        cv.LIGHT_RAIN: "lightrain rain heavyrain lightrainshowers rainshowers heavyrainshowers",
        cv.THUNDER: "lightrainshowersandthunder rainshowersandthunder heavyrainshowersandthunder "
                    "lightssleetshowersandthunder sleetshowersandthunder heavysleetshowersandthunder "
                    "lightssnowshowersandthunder snowshowersandthunder heavysnowshowersandthunder "
                    "lightrainandthunder rainandthunder heavyrainandthunder lightsleetandthunder "
                    "sleetandthunder heavysleetandthunder lightsnowandthunder snowandthunder "
                    "heavysnowandthunder",
        cv.SLEET: "lightsleetshowers sleetshowers heavysleetshowers lightsleet sleet heavysleet",
        cv.SNOW: "lightsnowshowers snowshowers heavysnowshowers lightsnow snow heavysnow",
    }

    def test_table(self):
        names = [(n, want) for want, text in self.OFFICIAL.items() for n in text.split()]
        self.assertEqual(len(names), 41)
        for name, want in names:
            for variant in ("", "_day", "_night", "_polartwilight"):
                with self.subTest(name=name + variant):
                    self.assertEqual(cv.classify(name + variant, 0.5), want)

    def test_amount_and_unknown(self):
        self.assertEqual(cv.classify("rain", 7.5), cv.LIGHT_RAIN)
        self.assertEqual(cv.classify("rain", 7.6), cv.HEAVY_RAIN)
        self.assertEqual(cv.classify("lightrain", 9), cv.HEAVY_RAIN)
        # MET の heavyrain は 1mm/時ほどから付く。今の「大雨」(7.6mm/時以上)の意味は変えない
        self.assertEqual(cv.classify("heavyrain", 1.9), cv.LIGHT_RAIN)
        self.assertEqual(cv.classify("snow", 30), cv.SNOW)
        for bad in ("", "hail", "rain_noon", "heavyfog", "andthunder", None, 3):
            self.assertEqual(cv.classify(bad, 1), cv.UNKNOWN, bad)

    def test_numbers_are_fixed(self):
        self.assertEqual(
            [cv.UNKNOWN, cv.SUNNY, cv.PARTLY_CLOUDY, cv.CLOUDY, cv.FOG, cv.LIGHT_RAIN,
             cv.HEAVY_RAIN, cv.THUNDER, cv.SLEET, cv.SNOW], list(range(10)))


def upper_at(now=NOW, places=PLACES, **kw):
    return gfs.load(places, {}, now, FakeGfs(**kw), log=lambda m: None)


def surface_at(now=NOW, places=PLACES, **kw):
    return gfs.load_surface(places, {}, now, FakeGfs(**kw), log=lambda m: None)


class ParseTest(unittest.TestCase):
    def test_surface_wind(self):
        e = bf.parse_location(record(), PLACES[0], NOW, None, surface_at())
        self.assertEqual((e["ws"], e["wd"]), (3.2, 300))   # GFS 4 と MET 3.44×0.7 の平均。向きは GFS
        e = bf.parse_location(record(speed=10.0, direction=45), PLACES[0], NOW, None, surface_at())
        self.assertEqual((e["ws"], e["wd"]), (5.5, 300))
        e = bf.parse_location(record(speed=10.0, direction=45), PLACES[0], NOW)
        self.assertEqual((e["ws"], e["wd"]), (7, 45))    # GFS が無い時は MET の 0.7 倍

    def test_values(self):
        e = bf.parse_location(record(precip=8.0), PLACES[0], NOW, upper_at())
        self.assertEqual(e["w"], cv.HEAVY_RAIN)
        self.assertEqual(e["p"], 8)
        # 気温は 11.34℃ から1時間で 1℃ 上がるので、15分では 11.59
        self.assertEqual((e["tc"], e["ws"], e["wd"], e["c"]), (11.6, 2.4, 0, 90))
        self.assertEqual(e["f0"], HOUR0 + 3600)
        self.assertEqual(e["t"], NOW)
        self.assertEqual(len(e["fw"]), bf.FORECAST_SLOTS)
        self.assertEqual(e["fc"][:3], [12, 13, 14])
        self.assertEqual((e["ls"], e["ld"], e["hs"], e["hd"]), (10, 200, 110, 251))
        bf.check_entry(e)

    def test_forecast_precipitation(self):
        r = record(symbol="snow", precip=0.3)
        amounts = {1: 2.0, 2: 1.9, 3: 12.34, 16: 0.4, 17: 9.9}
        for i, mm in amounts.items():
            r["hours"][i][metno.SYMBOL], r["hours"][i][metno.PRECIP] = "snow", mm
        e = bf.parse_location(r, PLACES[0], NOW)
        self.assertEqual(len(e["fp"]), bf.FORECAST_SLOTS)
        # fw[0] と同じ時刻(f0)から。17 時間後(枠の外)は入らない。小数1桁
        self.assertEqual(e["fp"], [2, 1.9, 12.3] + [0] * 12 + [0.4])
        self.assertEqual((e["fw"][0], e["fw"][15], e["p"]), (cv.SNOW, cv.SNOW, 0.3))
        bf.check_entry(e)

    def test_forecast_precipitation_check(self):
        e = bf.parse_location(record(), PLACES[0], NOW)
        bf.check_entry({k: v for k, v in e.items() if k != "fp"})   # 前の配信には無い
        for bad in ([0] * 15, [0] * 17, [0] * 15 + [-1], [0] * 15 + ["0"], [0] * 15 + [None],
                    [0] * 15 + [float("nan")], None, 0):
            with self.assertRaises(bf.Invalid, msg=repr(bad)):
                bf.check_entry(dict(e, fp=bad))

    def test_time_steps_and_direction_across_north(self):
        r = record()
        r["hours"][0][metno.FROM], r["hours"][1][metno.FROM] = 350, 30
        self.assertEqual(bf.parse_location(r, PLACES[0], HOUR0 + 1800)["wd"], 10)
        r["hours"][0][metno.FROM], r["hours"][1][metno.FROM] = 10, 330
        self.assertEqual(bf.parse_location(r, PLACES[0], HOUR0 + 1800)["wd"], 350)
        e = bf.parse_location(r, PLACES[0], HOUR0 + 2700 + 100)
        self.assertEqual((e["t"], e["f0"]), (HOUR0 + 2700, HOUR0 + 3600))
        self.assertEqual(bf.parse_location(r, PLACES[0], HOUR0)["f0"], HOUR0 + 3600)

    def test_low_wind_on_high_ground(self):
        e = bf.parse_location(record(elevation=3627), PLACES[0], NOW, upper_at())
        self.assertNotIn("ls", e)
        self.assertNotIn("ld", e)
        self.assertEqual(e["hs"], 110)

    def test_upper_wind_missing(self):
        e = bf.parse_location(record(), PLACES[0], NOW, None)
        for key in ("ls", "ld", "hs", "hd"):
            self.assertNotIn(key, e)
        with self.assertRaises(bf.Invalid):
            bf.check_entry(dict(e, hs=3))   # 速さだけで向きが無い

    def test_broken(self):
        def broken(change, now=NOW):
            r = record()
            change(r)
            with self.assertRaises((bf.Invalid, TypeError, IndexError)):
                bf.parse_location(r, PLACES[0], now)

        broken(lambda r: r.update(lat=0.0))
        broken(lambda r: r.pop("lon"))
        broken(lambda r: r["hours"][0].__setitem__(metno.SYMBOL, "hail"))
        broken(lambda r: r["hours"][0].__setitem__(metno.TEMP, "11"))
        broken(lambda r: r["hours"][5].__setitem__(metno.T, r["hours"][5][metno.T] + 1))
        broken(lambda r: r["hours"].__delitem__(slice(10, None)))
        broken(lambda r: None, now=HOUR0 - 3600)          # 予報が先の時刻から
        broken(lambda r: None, now=HOUR0 + 50 * 3600)     # 古くて、先が足りない

    def test_date_boundary(self):
        for minute in (23 * 60 + 59, 24 * 60, 24 * 60 + 1):
            now = SAMPLE_NOW - SAMPLE_NOW % 86400 + minute * 60
            e = bf.parse_location(record(now=SAMPLE_NOW), PLACES[0], now)
            self.assertEqual(e["t"], now - now % 900)
            self.assertEqual(e["f0"], now - now % 3600 + 3600)


class ExtractTest(unittest.TestCase):
    def sample(self, name):
        with open(os.path.join(MIHON, "met_%s.json" % name), "rb") as f:
            return f.read()

    def test_real_samples(self):
        places = {"tokyo": (35.69, 139.69), "longyearbyen": (78.22, 15.65), "suva": (-18.14, 178.44)}
        for name, (lat, lon) in places.items():
            with self.subTest(name=name):
                r = metno.extract(self.sample(name))
                self.assertGreaterEqual(len(r["hours"]), 48)
                e = bf.parse_location(r, {"id": name, "lat": lat, "lon": lon}, SAMPLE_NOW)
                bf.check_entry(e)
                self.assertEqual(e["f0"], calendar.timegm((2027, 1, 1, 0, 0, 0)))
                self.assertNotEqual(e["w"], 0)
                self.assertNotIn(0, e["fw"])

    def test_real_sample_values(self):
        first = json.loads(self.sample("tokyo"))["properties"]["timeseries"][0]
        r = metno.extract(self.sample("tokyo"))
        now = r["hours"][0][metno.T]
        e = bf.parse_location(r, PLACES[0], now)
        details = first["data"]["instant"]["details"]
        self.assertEqual((e["tc"], e["c"]), (details["air_temperature"],
                                            bf._round_half_up(details["cloud_area_fraction"])))
        self.assertEqual(e["w"], cv.SUNNY)  # clearsky_day

    def test_broken_shapes(self):
        def broken(change):
            doc = json.loads(self.sample("tokyo"))
            change(doc)
            with self.assertRaises(bf.Invalid):
                metno.extract(json.dumps(doc))

        rows = lambda d: d["properties"]["timeseries"]
        now = lambda d: rows(d)[3]["data"]["instant"]["details"]
        broken(lambda d: d.pop("geometry"))
        broken(lambda d: d["geometry"].update(coordinates=[1]))
        broken(lambda d: d.pop("properties"))
        broken(lambda d: d["properties"]["meta"].pop("updated_at"))
        broken(lambda d: d["properties"]["meta"]["units"].update(wind_speed="km/h"))
        broken(lambda d: rows(d).clear())
        broken(lambda d: rows(d)[3].pop("time"))
        broken(lambda d: now(d).pop("air_temperature"))
        broken(lambda d: now(d).update(air_temperature=None))
        broken(lambda d: now(d).update(cloud_area_fraction=101))
        broken(lambda d: now(d).update(wind_speed=float("nan")))
        broken(lambda d: now(d).update(wind_from_direction="N"))
        broken(lambda d: rows(d)[3]["data"]["next_1_hours"].pop("summary"))
        broken(lambda d: rows(d)[3]["data"]["next_1_hours"]["details"].update(precipitation_amount=-1))
        broken(lambda d: rows(d)[5]["data"].pop("next_1_hours"))   # 1時間ごとが短すぎる
        broken(lambda d: rows(d).__delitem__(5))                   # 時刻が飛ぶ
        for body in (b"", b"<html>", b"[]", b"null", b'{"error":true}', self.sample("tokyo")[:2000]):
            with self.assertRaises(bf.Invalid):
                metno.extract(body)


class Server:
    """呼ばれ方を記録する偽の MET。"""

    def __init__(self, now=NOW, answers=()):
        self.now, self.answers, self.calls, self.waits = now, list(answers), [], []

    def get(self, url, headers):
        self.calls.append((url, dict(headers)))
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, BaseException):
            raise answer
        return answer or ok_get(url, headers, self.now)

    def fetch(self, cache, now=None, places=PLACES):
        self.now = now or self.now
        del self.calls[:]
        return metno.fetch_all(places, cache, self.get, self.waits.append, lambda: self.now,
                               log=lambda m: None)


class RulesTest(unittest.TestCase):
    """MET Norway の利用の決まり。"""

    def test_request(self):
        url = metno.request_url({"lat": 35.123456789, "lon": -139.5})
        self.assertEqual(url, "https://api.met.no/weatherapi/locationforecast/2.0/compact?lat=35.1235&lon=-139.5")
        self.assertEqual(metno.request_url({"lat": 0, "lon": 180}).split("?")[1], "lat=0&lon=180")

    def test_cached_for_three_hours_and_if_modified_since(self):
        server, cache = Server(), {}
        records, stats = server.fetch(cache)
        self.assertEqual((len(records), stats.requests), (3, 3))
        self.assertNotIn("If-Modified-Since", server.calls[0][1])
        self.assertTrue(all(w >= 0.25 for w in server.waits))   # 毎秒4回まで
        for later in (1, 3600, 3 * 3600 - 1):     # Expires(30分)を過ぎても、3時間は取らない
            records, stats = server.fetch(cache, NOW + later)
            self.assertEqual((len(records), stats.requests, stats.cached), (3, 0, 3))
        modified = cache["places"]["tokyo"]["lm"]
        server.answers = [met_answer(b"", NOW + 3 * 3600, status=304)] * 3
        records, stats = server.fetch(cache, NOW + 3 * 3600)
        self.assertEqual((len(records), stats.requests, stats.not_modified), (3, 3, 3))
        self.assertEqual(server.calls[0][1], {"If-Modified-Since": modified})
        self.assertEqual(cache["places"]["tokyo"]["lm"], modified)

    def test_expires_later_than_three_hours(self):
        late = metno.email.utils.formatdate(NOW + 5 * 3600, usegmt=True)
        server, cache = Server(), {}
        server.answers = [ok_get(metno.request_url(p), {})[:1] + ({"expires": late},) +
                          ok_get(metno.request_url(p), {})[2:] for p in PLACES]
        server.fetch(cache)
        self.assertEqual(server.fetch(cache, NOW + 4 * 3600)[1].requests, 0)
        self.assertEqual(server.fetch(cache, NOW + 5 * 3600)[1].requests, 3)

    def test_moved_place_is_asked_again(self):
        server, cache = Server(), {}
        server.fetch(cache)
        moved = [dict(PLACES[0], lat=34.0)] + PLACES[1:]
        self.assertEqual(server.fetch(cache, places=moved)[1].requests, 1)
        self.assertNotIn("If-Modified-Since", server.calls[0][1])

    def test_429_stops_and_holds(self):
        server, cache = Server(answers=[(429, {}, b"")]), {}
        records, stats = server.fetch(cache)
        self.assertEqual((len(records), stats.requests, stats.alert), (0, 1, True))
        records, stats = server.fetch(cache, NOW + 1800)
        self.assertEqual((stats.requests, stats.alert), (0, True))
        self.assertEqual(server.fetch(cache, NOW + 3601)[1].requests, 3)

    def test_429_retry_after_and_403(self):
        for answer, wait in (((429, {"retry-after": "7200"}, b""), 7200), ((403, {}, b""), 6 * 3600)):
            server, cache = Server(answers=[answer]), {}
            server.fetch(cache)
            self.assertEqual(server.fetch(cache, NOW + wait - 60)[1].requests, 0)
            self.assertEqual(server.fetch(cache, NOW + wait + 1)[1].requests, 3)

    def test_new_name_ends_hold(self):
        server, cache = Server(answers=[(403, {}, b"")]), {}
        server.fetch(cache)
        with mock.patch.object(metno, "USER_AGENT", "other/1 example.org"):
            self.assertEqual(server.fetch(cache, NOW + 60)[1].requests, 3)

    def test_deprecated_warns(self):
        server = Server(answers=[met_answer(json.dumps(reply(PLACES[0])).encode(), status=203)])
        records, stats = server.fetch({})
        self.assertEqual((len(records), stats.alert), (3, True))

    def test_server_error_retries_once_then_gives_up(self):
        server = Server(answers=[(503, {}, b"")])
        records, stats = server.fetch({})
        self.assertEqual((len(records), stats.requests), (3, 4))
        self.assertIn(metno.RETRY_WAIT, server.waits)
        places = [{"id": "p%d" % i, "lat": i * 0.5, "lon": 10.0} for i in range(40)]
        for answer in ((500, {}, b""), OSError("down")):
            server = Server(answers=[answer] * 100)
            records, stats = server.fetch({}, places=places)
            self.assertEqual((len(records), stats.requests), (0, metno.MAX_FAILURES * 2))

    def test_client_error_is_not_retried(self):
        server, cache = Server(answers=[(400, {}, b"")] * 3), {}
        self.assertEqual(server.fetch(cache)[1].requests, 3)
        self.assertEqual(server.fetch(cache, NOW + 3600)[1].requests, 0)

    def test_broken_answer_keeps_old_record(self):
        server, cache = Server(), {}
        server.fetch(cache)
        server.answers = [met_answer(b"<html>", NOW + 3 * 3600)] * 3
        records, stats = server.fetch(cache, NOW + 3 * 3600)
        self.assertEqual((len(records), stats.failed), (3, 3))

    def test_old_cache_is_not_used(self):
        server, cache = Server(), {}
        server.fetch(cache)
        for later, want in ((metno.CACHE_MAX_SEC - 1, 3), (metno.CACHE_MAX_SEC, 0)):
            server.answers = [OSError("down")] * 6
            self.assertEqual(len(server.fetch(cache, NOW + later)[0]), want)

    def test_old_model_is_not_used(self):
        stale = reply(PLACES[0])
        stale["properties"]["meta"]["updated_at"] = iso(NOW - metno.MODEL_MAX_AGE_SEC)
        records, _ = Server(answers=[met_answer(json.dumps(stale).encode())]).fetch({})
        self.assertNotIn("tokyo", records)

    def test_deadline(self):
        ticks = iter(range(0, 10_000, metno.DEADLINE_SEC * 2 // 5))
        records, stats = metno.fetch_all(PLACES, {}, lambda u, h: ok_get(u, h), lambda s: None, lambda: NOW,
                                         log=lambda m: None, clock=lambda: next(ticks))
        self.assertEqual(stats.requests, 2)

    def test_jitter_only_when_asking(self):
        waits, cache = [], {}
        for _ in range(2):
            metno.fetch_all(PLACES, cache, ok_get, waits.append, lambda: NOW, jitter=1000,
                            log=lambda m: None)
        self.assertEqual(len(waits), 4)

    def test_cache_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "_cache", "feed.json.gz")
            self.assertEqual(metno.load_cache(path), {"v": 1})
            cache = {}
            Server().fetch(cache)
            metno.save_cache(path, cache)
            self.assertEqual(Server().fetch(metno.load_cache(path))[1].requests, 0)
            broken = json.loads(json.dumps(cache))
            broken["places"]["tokyo"]["exp"] = "x"
            broken["places"]["sydney"]["data"]["hours"] = [[1]]
            metno.save_cache(path, broken)
            self.assertEqual(Server().fetch(metno.load_cache(path))[1].requests, 2)
            with open(path, "wb") as f:
                f.write(b"junk")
            self.assertEqual(metno.load_cache(path), {"v": 1})

    def test_copy_must_change_user_agent(self):
        metno.check_user_agent("app/1 github.com/me/app", "me/app")
        metno.check_user_agent("app/1 github.com/me/app", "")
        metno.check_user_agent("app/1 https://example.org", "someone/app")
        with self.assertRaises(bf.Invalid):
            metno.check_user_agent("app/1 github.com/me/app", "someone/app")
        metno.check_user_agent(common.USER_AGENT, "")

    def test_headers_gzip_redirect_and_kept_connection(self):
        seen, ports = [], set()

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def answer(self, status, body=b"", **headers):
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k.replace("_", "-"), v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                seen.append((self.path, dict(self.headers)))
                ports.add(self.client_address[1])
                if self.path.startswith("/moved"):
                    self.answer(301, Location="/a?lat=1")
                elif self.headers.get("If-Modified-Since"):
                    self.answer(304, Expires="x")
                elif self.path == "/limit":
                    self.answer(429, b"slow down", Retry_After="5")
                else:
                    self.answer(200, gzip.compress(b'{"a":1}'), Content_Encoding="gzip")

        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            url = "http://127.0.0.1:%d" % server.server_port
            client = metno.Http()
            try:
                status, _, body = client(url + "/a?lat=1", {})
                again = client(url + "/a?lat=1", {"If-Modified-Since": "Thu, 31 Dec 2026 22:42:41 GMT"})
                moved = client(url + "/moved", {})
                limited = client(url + "/limit", {})
                connections = len(ports)
                client.connection.sock.shutdown(2)   # 使い回しの接続が切れていた
                reopened = client(url + "/a", {})
            finally:
                client.close()
                server.shutdown()
        self.assertEqual((status, body, again[0], again[2]), (200, b'{"a":1}', 304, b""))
        self.assertEqual((moved[0], moved[2], reopened[0]), (200, b'{"a":1}', 200))
        self.assertEqual((limited[0], limited[1]["retry-after"], limited[2]), (429, "5", b""))
        self.assertEqual(connections, 1)
        self.assertEqual(seen[0][0], "/a?lat=1")
        self.assertEqual(seen[0][1]["User-Agent"], common.USER_AGENT)
        self.assertEqual(seen[0][1]["Accept-Encoding"], "gzip")
        self.assertEqual(seen[1][1]["If-Modified-Since"], "Thu, 31 Dec 2026 22:42:41 GMT")


class GfsTest(unittest.TestCase):
    CYCLE = calendar.timegm((2026, 12, 31, 18, 0, 0))

    def test_real_sample(self):
        with open(os.path.join(MIHON, "gfs_ugrd_850.grib2"), "rb") as f:
            body = f.read()
        (key, cycle, hour, values), = gfs.messages(body)
        self.assertEqual((key, cycle, hour, len(values)), (("UGRD", 850), self.CYCLE, 0, 65160))
        # 期待する値は eccodes で展開した物と一致することを確かめた
        for (lat, lon), want in (((35.69, 139.69), 7.5959), ((78.22, 15.65), 0.8798),
                                 ((-18.14, 178.44), -3.5654), ((0.0, 179.75), -5.3183),
                                 ((0.0, -179.75), -5.1858), ((90.0, 0.0), -10.5058), ((-90.0, 0.0), -3.9158)):
            self.assertAlmostEqual(gfs.sample(values, lat, lon), want, places=4, msg=(lat, lon))
        for bad in (b"junk", body[:-10], body[:100], body.replace(b"7777", b"7778")):
            with self.assertRaises(bf.Invalid):
                gfs.messages(bad)

    def test_index(self):
        with open(os.path.join(MIHON, "gfs.idx")) as f:
            text = f.read()
        self.assertEqual(gfs.ranges(text), [(19873989, 19982275), (28192904, 28352068)])
        with self.assertRaises(bf.Invalid):
            gfs.ranges(text.replace("VGRD:850", "TMP:850"))

    def test_date_line_and_poles(self):
        values = [float(r * 1000 + c) for r in range(gfs.NJ) for c in range(gfs.NI)]
        self.assertEqual(gfs.sample(values, 90, 0), 0)
        self.assertEqual(gfs.sample(values, -90, 0), 180000)
        self.assertEqual(gfs.sample(values, 0, 180), gfs.sample(values, 0, -180))
        self.assertEqual(gfs.sample(values, 90, -0.5), 179.5)   # 359度と0度の間
        self.assertEqual(gfs.sample(values, 90, -179.5), 180.5)

    def load(self, cache, now=NOW, **kw):
        get = FakeGfs(**kw)
        return gfs.load(PLACES, cache, now, get, log=lambda m: None), get.urls

    def test_fetches_new_cycle_once(self):
        cache = {}
        upper, urls = self.load(cache)
        self.assertEqual(upper.cycle, (NOW - gfs.READY_SEC) // gfs.CYCLE_SEC * gfs.CYCLE_SEC)
        self.assertLessEqual(min(upper.times), NOW - 3 * 3600)
        self.assertGreaterEqual(upper.until, NOW + 36 * 3600)
        self.assertEqual(len(urls), 3 * len([u for u in urls if u.endswith(".idx")]))  # .idx と範囲2つ
        again, urls = self.load(json.loads(json.dumps(cache)))
        self.assertEqual((urls, again.cycle), ([], upper.cycle))
        self.assertEqual(again.points("tokyo"), upper.points("tokyo"))

    def test_not_ready_uses_older_cycle(self):
        newest = (NOW - gfs.READY_SEC) // gfs.CYCLE_SEC * gfs.CYCLE_SEC - gfs.CYCLE_SEC
        upper, _ = self.load({}, newest=newest)
        self.assertEqual(upper.cycle, newest)

    def test_down_uses_saved_cycle_for_a_while(self):
        cache = {}
        upper, _ = self.load(cache)
        later, _ = self.load(cache, now=NOW + 7 * 3600, down=True)
        self.assertEqual(later.cycle, upper.cycle)
        self.assertIsNone(self.load(cache, now=NOW + 30 * 3600, down=True)[0])
        self.assertIsNone(self.load({}, down=True)[0])

    def test_broken_answers(self):
        for body in (b"", b"<html>", b"1:0:d=x:UGRD:400 mb:anl:\n"):
            self.assertIsNone(gfs.load(PLACES, {}, NOW, lambda *a: body, log=lambda m: None))
        fake = FakeGfs()

        def shifted(url, limit, byte_range=None):   # 別の周期の中身が来た
            if byte_range:
                url = url.replace("/atmos/", "/atmos/").replace("f0", "f1")
            return fake(url, limit, byte_range)

        self.assertIsNone(gfs.load(PLACES, {}, NOW, shifted, log=lambda m: None))
        high = FakeGfs(upper=((500.0, 0.0), (500.0, 0.0)))
        self.assertIsNone(gfs.load(PLACES, {}, NOW, high, log=lambda m: None))

    def test_surface_uses_land_points_only(self):
        size = REAL_SURFACE_GRID
        self.assertEqual(size, (1440, 721))
        land = bytearray(size[0] * size[1])
        points = [i for i, _ in gfs.corners(35.69, 139.69, size)]
        land[points[0]] = land[points[2]] = 1
        with mock.patch.object(gfs, "SURFACE_GRID", size):
            chosen = gfs.land_points(land, 35.69, 139.69)
            self.assertEqual([i for i, _ in chosen], [points[0], points[2]])
            self.assertAlmostEqual(sum(w for _, w in chosen), 1.0)
            sea = gfs.land_points(bytearray(size[0] * size[1]), 35.69, 139.69)
            self.assertEqual([i for i, _ in sea], points)
            date_line = [i % size[0] for i, _ in gfs.corners(0.1, -0.1, size)]
            self.assertEqual(date_line, [1439, 0, 1439, 0])

    def test_surface_fetches_land_once(self):
        cache, get = {}, FakeGfs()
        first = gfs.load_surface(PLACES, cache, NOW, get, log=lambda m: None)
        self.assertEqual(wind.from_uv(*first.at("tokyo", NOW))[0].__round__(1), 4.0)
        self.assertGreaterEqual(first.until, NOW + gfs.SURFACE_AHEAD_SEC)
        self.assertEqual(len([u for u in get.urls if u.endswith(".idx")]), len(first.times))
        self.assertIn("points", cache["land"])
        asked = []

        def spy(url, limit, byte_range=None):
            data = get(url, limit, byte_range)
            asked.append(data)
            return data

        gfs.load_surface(PLACES, cache, NOW + 6 * 3600, spy, log=lambda m: None)
        self.assertFalse(any(b"GRIB" in d and d[6] == 2 for d in asked))   # 陸の区別は取り直さない
        later = gfs.load_surface(PLACES, cache, NOW + 9 * 3600, FakeGfs(down=True), log=lambda m: None)
        self.assertIsNotNone(later.at("tokyo", NOW + 9 * 3600))
        self.assertIsNone(gfs.load_surface(PLACES, cache, NOW + 40 * 3600, FakeGfs(down=True), log=lambda m: None))

    def test_interpolates_between_steps(self):
        upper = gfs.Upper(0, {0: {"a": [0, 0, 10, 0]}, 10800: {"a": [6, 0, 10, 0]}})
        self.assertEqual(upper.at("a", 3600), [2, 0, 10, 0])
        self.assertEqual(upper.at("a", 10800), [6, 0, 10, 0])
        self.assertIsNone(upper.at("a", 14400))
        self.assertIsNone(upper.at("b", 0))


def get_with(change, now=NOW, target="sydney"):
    """target の地点の応答だけを作り替える偽の MET。"""
    wanted = next(p for p in PLACES if p["id"] == target)

    def get(url, headers):
        if url == metno.request_url(wanted):
            return change(url)
        return ok_get(url, headers, now)

    return get


def bad_temperature(url, now=NOW):
    doc = reply(place_in(url), now)
    doc["properties"]["timeseries"][0]["data"]["instant"]["details"]["air_temperature"] = None
    return met_answer(json.dumps(doc).encode(), now)


class BuildTest(unittest.TestCase):
    def test_publish(self):
        out = build()
        self.assertEqual((out.status, out.fresh, out.carried, out.missing), ("publish", 3, 0, 0))
        f = feed_of(out)
        self.assertEqual(f["v"], 1)
        self.assertEqual(f["made"], NOW)
        self.assertEqual([p["id"] for p in f["places"]], ["tokyo", "sydney", "reykjavik"])
        self.assertFalse(out.alert)

    def test_shape_is_unchanged(self):
        """公開中のワールドが読む形。今ある項目は減らさない・変えない(fp と fw2・fc2・pw・pc・pp・rh・rh3・fwind・pwind・xs・gs・fcc は後から足した欄)。"""
        out = build()
        f = feed_of(out)
        self.assertEqual(set(f), {"v", "made", "src", "url", "maxKm", "maxAge", "places"})
        self.assertEqual(set(f["places"][0]), {"id", "la", "lo", "t", "w", "c", "p", "tc", "ws", "wd",
                                               "ls", "ld", "hs", "hd", "f0", "fw", "fc", "fp",
                                               "fw2", "fc2", "pw", "pc", "pp", "rh", "rh3", "fwind", "pwind", "xs", "fcc"})
        self.assertEqual([len(f["places"][0][k]) for k in ("fw", "fc", "fp", "fw2", "fc2", "pw", "pc", "rh3", "fwind", "pwind")],
                         [16, 16, 16, 8, 8, 4, 4, 4, 24, 4])
        w = json.loads(out.files["wind.json"])
        self.assertEqual(set(w), {"v", "made", "gen", "step", "t0", "knots", "src", "url", "maxKm", "places"})
        self.assertEqual(set(w["places"][0]), {"id", "la", "lo", "b", "l", "h"})
        self.assertEqual((w["places"][0]["l"]["s"][0], w["places"][0]["l"]["d"][0]), (10, 200))
        self.assertEqual((w["places"][0]["h"]["s"][0], w["places"][0]["h"]["d"][0]), (110, 251))

    def test_credit_text_fits_the_world(self):
        """ワールドは src を160字まで、最初の1文を90字まで、< > \\ の無い英数字だけ出す。"""
        src = feed_of(build())["src"]
        self.assertLessEqual(len(src), 160)
        self.assertLessEqual(len(src.split(". ")[0]), 90)
        self.assertTrue(all(" " <= c <= "~" and c not in "<>\\" for c in src))
        for word in ("Data from MET Norway", "CC BY 4.0", "creativecommons.org/licenses/by/4.0",
                     "9 weather types", "GFS"):
            self.assertIn(word, src)
        for text in (src, bf.INDEX_HTML, feed_of(build())["url"]):
            self.assertNotIn("Meteo", text)

    def test_one_broken_place_keeps_previous_value(self):
        before = raw_of(build(now=NOW - 3600))
        out = build(previous=before, get=get_with(bad_temperature))
        self.assertEqual((out.status, out.fresh, out.carried, out.missing), ("publish", 2, 1, 0))
        sydney = feed_of(out)["places"][1]
        self.assertEqual((sydney["id"], sydney["t"]), ("sydney", NOW - 3600))

    def test_one_broken_place_without_previous_is_left_out(self):
        out = build(get=get_with(lambda url: met_answer(b'{"error":true}'), target="tokyo"))
        self.assertEqual((out.status, out.missing), ("publish", 1))
        self.assertEqual([p["id"] for p in feed_of(out)["places"]], ["sydney", "reykjavik"])

    def test_some_places_fail(self):
        places = [{"id": "p%d" % i, "lat": i * 0.5, "lon": 10.0} for i in range(30)]

        def get(url, headers):
            if place_in(url)["lat"] in (1.0, 5.0, 9.0):
                raise urllib.error.URLError("down")
            return ok_get(url, headers)

        out = build(places, get=get)
        self.assertEqual((out.status, out.fresh, out.missing), ("publish", 27, 3))

    def test_too_many_missing_is_not_published(self):
        def get(url, headers):
            if place_in(url)["lat"] != PLACES[2]["lat"]:
                return met_answer(b"null")
            return ok_get(url, headers)

        self.assertEqual(build(get=get).status, "fail")

    def test_all_fail(self):
        for age, want in ((3600, "skip"), (4 * 3600, "fail")):
            out = build(previous=raw_of(build(now=NOW - age)), get=down, gfs_get=down)
            self.assertEqual((out.status, out.files), (want, {}))
        self.assertEqual(build(get=down, gfs_get=down).status, "fail")

    def test_broken_body(self):
        for body in (b"", b"<html>", b'{"error":true}', b"[]", b"[1,2,3]", b'{"geometry":{}}'):
            with self.subTest(body=body):
                out = build(get=lambda url, headers: met_answer(body))
                self.assertEqual((out.status, out.files), ("fail", {}))

    def test_stale_data_is_not_published(self):
        out = build(get=lambda url, headers: ok_get(url, headers, NOW - 3 * 86400))
        self.assertEqual((out.status, out.files), ("fail", {}))

    def test_saved_answers_cover_an_outage(self):
        cache = {}
        a = build(now=NOW, cache=cache)
        out = build(previous=raw_of(a), now=NOW + 4 * 3600, get=down, cache=cache)
        self.assertEqual((out.status, out.fresh, out.carried), ("publish", 3, 0))
        self.assertEqual(feed_of(out)["places"][0]["t"], NOW + 4 * 3600)
        out = build(previous=raw_of(a), now=NOW + 7 * 3600, get=down, cache=cache)
        self.assertNotIn("weather.json", {k for k, v in out.files.items() if v != raw_of(a)})

    def test_429_keeps_previous_and_alerts(self):
        before = raw_of(build(now=NOW - 3600))
        out = build(previous=before, get=lambda url, headers: (429, {}, b""))
        self.assertTrue(out.alert)
        self.assertEqual(out.files.get("weather.json", before), before)

    def test_old_values_are_dropped(self):
        before = raw_of(build(now=NOW - bf.MAX_AGE_SEC - 60))
        out = build(previous=before, get=get_with(bad_temperature, target="reykjavik"))
        self.assertEqual((out.carried, out.missing), (0, 1))

    def test_moved_place_is_not_carried(self):
        before = raw_of(build(now=NOW - 3600))
        moved = [dict(PLACES[0], lat=34.0)] + PLACES[1:]

        def get(url, headers):
            if "lat=34" in url:
                return met_answer(b"null")
            return ok_get(url, headers)

        self.assertEqual(build(moved, previous=before, get=get).missing, 1)

    def test_broken_previous_is_ignored(self):
        good = feed_of(build())
        bad_entry = json.loads(json.dumps(good))
        bad_entry["places"][0]["w"] = 99
        for raw in (b"not json", b"[]", b'{"v":2,"made":1,"places":[]}', json.dumps(bad_entry).encode()):
            with self.subTest(raw=raw[:30]):
                out = build(previous=raw)
                self.assertEqual((out.status, out.fresh), ("publish", 3))
        self.assertNotIn("tokyo", bf.parse_previous(json.dumps(bad_entry), lambda m: None)["places"])

    def test_skip_when_fresh(self):
        before = raw_of(build(now=NOW - 600))

        def never(*args):
            raise AssertionError("取りに行った")

        self.assertEqual(build(previous=before, get=never, gfs_get=never, min_age=2400).status, "skip")
        self.assertEqual(build(previous=before, min_age=2400, force=True).status, "publish")
        self.assertEqual(build(previous=before, min_age=300).status, "publish")

    def test_too_large_is_refused(self):
        with mock.patch.object(bf, "MAX_FEED_BYTES", 100):
            with self.assertRaises(bf.Invalid):
                build()

    def test_main_writes_only_on_success(self):
        with tempfile.TemporaryDirectory() as d:
            places = os.path.join(d, "places.json")
            with open(places, "w", encoding="utf-8") as f:
                json.dump(PLACES, f)
            out = os.path.join(d, "site")
            output = os.path.join(d, "output")
            cache = os.path.join(d, "_cache", "feed.json.gz")

            args = ["--places", places, "--out", out, "--cache", cache]
            quiet = mock.patch("sys.stdout", new_callable=io.StringIO)
            env = mock.patch.dict(os.environ, {"GITHUB_OUTPUT": output, "GITHUB_REPOSITORY": ""})
            real = bf.build

            def fake(get, gfs_get):
                def run(places, **k):
                    k.update(kp_get=None, ovation_get=None) if "ovation_get" in k else k.update(kp_get=None)
                    return real(places, now_fn=lambda: NOW, get=get, gfs_get=gfs_get,
                                sleep=lambda s: None, log=lambda m: None, **k)
                return run

            with quiet, env:
                with mock.patch.object(bf, "build", fake(down, down)):
                    self.assertEqual(bf.main(args), 1)
                self.assertFalse(os.path.exists(out))
                self.assertTrue(os.path.exists(cache))   # 配れなくても置き場は残す
                with mock.patch.object(bf, "build", fake(ok_get, FakeGfs())):
                    self.assertEqual(bf.main(args), 0)
            self.assertEqual(sorted(os.listdir(out)), ["index.html", "weather.json", "wind.json"])
            self.assertEqual(len(metno.load_cache(cache)["places"]), 3)
            with open(output, encoding="utf-8") as f:
                text = f.read()
            self.assertIn("publish=false", text)
            self.assertIn("publish=true", text)


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class PreviousTest(unittest.TestCase):
    """前の配信を HTTP で読む所。手元だけのサーバーを使う。"""

    def test_read_over_http(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "weather.json"), "wb") as f:
                f.write(raw_of(build()))
            handler = functools.partial(QuietHandler, directory=d)
            with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                threading.Thread(target=server.serve_forever, daemon=True).start()
                base = "http://127.0.0.1:%d/" % server.server_port
                try:
                    found = bf.read_source(base + "weather.json", lambda m: None)
                    missing = bf.read_source(base + "none.json", lambda m: None)
                finally:
                    server.shutdown()
        self.assertEqual(found[0], "found")
        self.assertEqual(len(bf.parse_previous(found[1], lambda m: None)["places"]), 3)
        self.assertEqual(missing, ("absent", None))

    def test_unreachable_is_not_absent(self):
        with mock.patch.object(bf, "http_get", side_effect=http_error(503)):
            self.assertEqual(bf.read_source("https://x.invalid/a", lambda m: None), ("error", None))
        with mock.patch.object(bf, "http_get", side_effect=urllib.error.URLError("down")):
            self.assertEqual(bf.read_source("https://x.invalid/a", lambda m: None), ("error", None))
        with mock.patch.object(bf, "http_get", side_effect=http_error(404)):
            self.assertEqual(bf.read_source("https://x.invalid/a", lambda m: None), ("absent", None))
        self.assertEqual(bf.read_source("", lambda m: None), ("absent", None))
        self.assertEqual(bf.read_source(os.path.join(ROOT, "none.json"), lambda m: None), ("absent", None))


class PlacesTest(unittest.TestCase):
    def setUp(self):
        self.places = bf.load_places(os.path.join(ROOT, "places.json"))

    def test_count_and_required(self):
        self.assertTrue(362 <= len(self.places) <= 400)
        ids = {p["id"] for p in self.places}
        need = ("sapporo tokyo osaka naha seoul taipei beijing singapore sydney dubai cairo paris london "
                "reykjavik new_york los_angeles honolulu sao_paulo").split()
        self.assertEqual(set(need) - ids, set())

    def test_first_160_are_unchanged(self):
        # 今ある地点の id・並び・位置は変えない(読む側の風の積み上げが、id ごとに続いている)。
        old = [[p["id"], p["name"], p["lat"], p["lon"]] for p in self.places[:160]]
        text = json.dumps(old, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(hashlib.sha256(text.encode("utf-8")).hexdigest(), "d84175e9efb16ad4592f24d039cf29fe5bd769ace683e6c8d1cfca66b7dabe9d")

    def test_first_360_are_unchanged(self):
        old = [[p["id"], p["name"], p["lat"], p["lon"], p.get("alt")] for p in self.places[:360]]
        text = json.dumps(old, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(hashlib.sha256(text.encode("utf-8")).hexdigest(), "709d02bce72168322893e75afef24c22f0f37bffd44aebcfda42c08242dca32e")

    def test_hokkaido_picks_the_nearest_place(self):
        entries = [bf.parse_location(record(p), p, NOW) for p in self.places]
        feed = bf.make_feed(entries, NOW)
        towns = {"asahikawa": [(43.76, 142.37), (43.34, 142.38), (44.36, 142.46)],   # 旭川・富良野・名寄
                 "obihiro": [(42.92, 143.20), (42.98, 144.38), (42.30, 143.31)],     # 帯広・釧路・広尾
                 "sapporo": [(43.06, 141.35), (43.19, 141.00), (42.63, 141.61)]}  # 札幌・小樽・苫小牧
        for pid, points in towns.items():
            for lat, lon in points:
                self.assertEqual(reader.pick(feed, lat, lon, NOW)["id"], pid, (lat, lon))

    def test_altitude_is_sent_only_where_given(self):
        plain = {"id": "a", "lat": 72.58, "lon": -38.46}
        self.assertNotIn("altitude", metno.request_url(plain))
        self.assertTrue(metno.request_url(dict(plain, alt=3210)).endswith("&altitude=3210"))
        summit = next(p for p in self.places if p["id"] == "summit_station")
        self.assertIn("&altitude=3210", metno.request_url(summit))

    def test_syowa_and_former_gaps(self):
        syowa = next(p for p in self.places if p["id"] == "syowa")
        self.assertLess(bf.distance_km(syowa["lat"], syowa["lon"], -69.0, 39.58), 5)
        # 以前は 500km 以内に地点が無かった、内陸・基地・孤島の例
        gaps = {"アリススプリングス": (-23.7, 133.9), "カンザスシティ": (39.1, -94.6), "南極点": (-89.9, 0),
                "昭和基地": (-69.0, 39.6), "イースター島": (-27.1, -109.4), "グリーンランド内陸": (72.6, -38.5),
                "サハラ中部": (23.0, 5.5), "アマゾン西部": (-4.2, -69.9), "ヤクーツクの北": (67.5, 133.4),
                "中央アフリカ": (4.4, 18.6), "チベット": (29.7, 91.1), "ガラパゴス": (-0.7, -90.3)}
        for name, (lat, lon) in gaps.items():
            km = min(bf.distance_km(lat, lon, p["lat"], p["lon"]) for p in self.places)
            self.assertLessEqual(km, common.MAX_DISTANCE_KM, name)

    def test_full_feed_size_and_calls(self):
        # 全地点がいちばん長い値を持った時でも上限に入る。
        entries = [{"id": p["id"], "la": p["lat"], "lo": p["lon"], "t": NOW, "w": 9, "c": 100, "p": 123.4,
                    "tc": -40.5, "ws": 30.5, "wd": 359, "ls": 100.5, "ld": 359, "hs": 130.5, "hd": 359,
                    "f0": NOW, "fw": [9] * 16, "fc": [-40] * 16, "fp": [123.4] * 16,
                    "fw2": [9] * 8, "fc2": [-40] * 8, "fp2": [123.4] * 8,
                    "pw": [9] * 4, "pc": [-40] * 4, "pp": [123.4] * 4,
                    "rh": 100, "rh3": [100] * 4, "fwind": [1599] * 24, "pwind": [1599] * 4}
                   for p in self.places]
        self.assertLessEqual(len(bf.encode_feed(bf.make_feed(entries, NOW))), bf.MAX_FEED_BYTES)
        # 1回に全地点を順に聞いても(1件に0.6秒かかっても。実測は約0.4秒)、時間の枠に入る。速さは毎秒4回まで。
        self.assertLess(len(self.places) * (metno.REQUEST_INTERVAL + 0.6), metno.DEADLINE_SEC)
        self.assertGreaterEqual(metno.REQUEST_INTERVAL, 0.25)
        self.assertGreaterEqual(metno.MIN_REFETCH_SEC, 3 * 3600)
        for p in self.places:
            self.assertRegex(metno.request_url(p),
                             r"lat=-?\d+(\.\d{1,4})?&lon=-?\d+(\.\d{1,4})?(&altitude=\d+)?$")

    def test_hourly_runs_ask_each_place_every_third_hour(self):
        cache, total = {}, 0
        for hour in range(24):
            now = NOW + hour * 3600
            stats = metno.fetch_all(PLACES, cache, lambda u, h: ok_get(u, h, now), lambda s: None,
                                    lambda: now, log=lambda m: None)[1]
            total += stats.requests
        self.assertEqual(total, len(PLACES) * 8)


class MoreAndPastTest(unittest.TestCase):
    """予報の続き(fw2 fc2 fp2)と、過ぎた時の「今」の値(pw pc pp)。"""

    H0 = HOUR0 // 3600

    def run_at(self, hours, previous=None, **kw):
        """NOW の hours 時間後に配る。気温は見分けられるように、時ごとに変える。"""
        now = NOW + hours * 3600
        get = lambda url, headers: met_answer(json.dumps(reply(place_in(url), now, temp=10 + 5 * hours, **kw)).encode())
        cache = {}
        out = build(previous=previous, now=now, get=get, cache=cache, force=True)
        return raw_of(out), feed_of(out)["places"][0]

    def test_more_hours(self):
        r = record()
        r["hours"][16 + 1][metno.TEMP], r["hours"][23 + 1][metno.TEMP] = 30.4, -7.5
        e = bf.parse_location(r, PLACES[0], NOW)
        self.assertEqual((len(e["fw"]), len(e["fw2"]), len(e["fc2"])), (16, 8, 8))
        self.assertEqual((e["fc2"][0], e["fc2"][-1]), (30, -7))   # fw2[0] は f0 の16時間後
        self.assertNotIn("fp2", e)                                 # 雪が無ければ出さない
        bf.check_entry(e)

    def test_more_precipitation_only_with_snow(self):
        r = record()
        r["hours"][18 + 1][metno.SYMBOL], r["hours"][18 + 1][metno.PRECIP] = "snow", 2.5
        e = bf.parse_location(r, PLACES[0], NOW)
        self.assertEqual((e["fw2"][2], e["fp2"]), (cv.SNOW, [0, 0, 2.5, 0, 0, 0, 0, 0]))
        bf.check_entry(e)

    def test_short_record_has_no_more(self):
        r = record()
        del r["hours"][20:]
        e = bf.parse_location(r, PLACES[0], NOW)
        self.assertEqual(len(e["fw"]), 16)
        self.assertFalse({"fw2", "fc2", "fp2"} & e.keys())

    def test_past_is_what_was_published(self):
        raw, p = self.run_at(0)
        self.assertEqual((p["pw"], p["pc"]), ([0, 0, 0, p["w"]], [None, None, None, 10]))   # 新しい地点
        temps = [10]
        for hours in (1, 2, 3, 4):
            raw, p = self.run_at(hours, previous=raw)
            temps.append(common.round_half_up(p["tc"]))
            self.assertEqual(p["pc"], ([None] * 4 + temps)[-4:])
        self.assertTrue(all(w for w in p["pw"]))

    def test_gap_is_empty_not_filled(self):
        raw, first = self.run_at(0)
        raw, p = self.run_at(2, previous=raw)          # 1時間ぬけた
        self.assertEqual(p["pw"][:2] + [p["pw"][2]], [0, first["w"], 0])
        self.assertEqual(p["pc"][2], None)
        _, p = self.run_at(7, previous=raw)            # 長く空いた
        self.assertEqual(p["pw"][:3], [0, 0, 0])

    def test_first_publication_of_the_hour_is_kept(self):
        raw, first = self.run_at(0)
        raw2, second = self.run_at(0.5, previous=raw)  # 同じ時のうちの2回目
        self.assertNotEqual(round(second["tc"]), round(first["tc"]))
        self.assertEqual(second["pc"], first["pc"])

    def test_previous_without_past(self):
        """足す前の配信からは、その時の「今」の値を1つ引き継ぐ。"""
        raw, first = self.run_at(0)
        old = json.loads(raw)
        for e in old["places"]:
            for key in ("pw", "pc", "fw2", "fc2"):
                del e[key]
        _, p = self.run_at(1, previous=json.dumps(old).encode())
        self.assertEqual(p["pw"], [0, 0, first["w"], p["w"]])
        self.assertEqual(p["pc"][2], 10)

    def test_moved_place_does_not_inherit(self):
        raw, _ = self.run_at(0)
        old = json.loads(raw)
        old["places"][0]["la"] += 1
        _, p = self.run_at(1, previous=json.dumps(old).encode())
        self.assertEqual(p["pw"][:3], [0, 0, 0])

    def test_broken_extras_are_dropped_not_the_place(self):
        raw, _ = self.run_at(0)
        old = json.loads(raw)
        old["places"][0]["pw"] = [1]
        old["places"][0]["fc2"] = "x"
        found = bf.parse_previous(json.dumps(old).encode(), lambda m: None)["places"]["tokyo"]
        self.assertFalse({"pw", "pc", "fw2", "fc2"} & found.keys())
        self.assertEqual(len(found["fw"]), 16)

    def test_extra_check(self):
        e = bf.parse_location(record(), PLACES[0], NOW)
        bf.add_past(e, None)
        bf.check_entry(e)
        for bad in (dict(e, pw=[0, 0, 0]), dict(e, pw=[0, 0, 0, 10]), dict(e, pc=[1, None, None, 12]),
                    dict(e, pc=[None] * 4), dict(e, pp=[0, 0, 0, -1]), dict(e, fw2=[1] * 9),
                    dict(e, fc2=[1] * 7), dict(e, fp2=[0] * 7), {k: v for k, v in e.items() if k != "fc2"}):
            with self.assertRaises(bf.Invalid):
                bf.check_entry(bad)

    def test_past_keeps_the_amount(self):
        raw, p = self.run_at(0, symbol="snow", precip=2.4)
        self.assertEqual((p["pw"][3], p["pp"]), (cv.SNOW, [0, 0, 0, 2.4]))
        _, p = self.run_at(1, previous=raw)
        self.assertEqual(p["pp"], [0, 0, 2.4, 0.3])  # 雨の量も入る

    def test_reader_fills_six_ahead_at_any_hour(self):
        """どの時差で、配信が6時間近く古くても、先の6枠が埋まる。過ぎた枠は今より前の3時間以内。"""
        e = bf.parse_location(record(), PLACES[0], NOW)
        bf.add_past(e, None)
        for offset in (0, 1, 2, 9, -3.5, 5.5, 5.75, 12.75, -11):
            for minutes in range(0, 6 * 60 - 1, 7):
                now = e["t"] + minutes * 60
                t = reader.timeline(e, now, offset)
                self.assertEqual(len(t["ahead"]), 6, (offset, minutes))
                self.assertEqual(len(reader.timeline(e, now, offset)["ahead"]), 6)
                before = t["past"][0]
                self.assertTrue(now - 3 * 3600 <= before <= now, (offset, minutes))
                self.assertEqual(t["ahead"][0][0] - before, 3 * 3600)
                self.assertEqual(int((before + offset * 3600) // 3600) % 3, 0)

    def test_reader_past(self):
        place = {"t": HOUR0 + 900, "pw": [1, 2, 0, 4], "pc": [10, 11, None, 13]}
        self.assertEqual(reader.past_value(place, HOUR0), (4, 13, None))
        self.assertEqual(reader.past_value(place, HOUR0 + 3600), (4, 13, None))      # まだ無ければ1時間前
        self.assertIsNone(reader.past_value(place, HOUR0 + 2 * 3600))                 # 空きすぎ
        self.assertEqual(reader.past_value(place, HOUR0 - 3600), (2, 11, None))       # その時が抜けたら1時間前
        self.assertEqual(reader.past_value(place, HOUR0 - 3 * 3600 + 1800), (1, 10, None))
        self.assertIsNone(reader.past_value(place, HOUR0 - 4 * 3600))
        self.assertIsNone(reader.past_value({"t": HOUR0}, HOUR0))                     # 足す前の配信


class HumidityTest(unittest.TestCase):
    def entry(self, now=NOW, **kw):
        return bf.parse_location(record(now=NOW, **kw), PLACES[0], now)

    def test_now_and_every_third_hour(self):
        e = self.entry()  # 15分なので、60 と 61 の間の4分の1
        self.assertEqual(e["rh"], 60)
        self.assertEqual(self.entry(now=NOW + 1800)["rh"], 61)
        self.assertEqual(e["rh3"], [61, 64, 67, 70])  # f0, f0+3h, f0+6h, f0+9h

    def test_temperature_and_humidity_are_the_same_hour(self):
        e = self.entry()
        fc = e["fc"] + e["fc2"]
        self.assertEqual([h - 60 for h in e["rh3"]], [t - 11 for t in fc[:12:3]])

    def test_missing_humidity_keeps_the_place(self):
        rec = record(humidity=None)
        self.assertIsNone(rec["rh"])
        e = bf.parse_location(rec, PLACES[0], NOW)
        self.assertNotIn("rh", e)
        self.assertNotIn("rh3", e)
        self.assertEqual(e["w"], cv.LIGHT_RAIN)

    def test_broken_humidity_keeps_the_place(self):
        for bad in (None, "80", -1, 200, True):
            body = reply(PLACES[0])
            body["properties"]["timeseries"][5]["data"]["instant"]["details"]["relative_humidity"] = bad
            rec = metno.extract(json.dumps(body).encode())
            self.assertIsNone(rec["rh"], bad)
            self.assertEqual(len(rec["hours"][0]), 7)
        body = reply(PLACES[0])
        body["properties"]["meta"]["units"]["relative_humidity"] = "1"
        self.assertIsNone(metno.extract(json.dumps(body).encode())["rh"])

    def test_slightly_over_100_is_100(self):
        rec2 = reply(PLACES[0])
        for row in rec2["properties"]["timeseries"]:
            row["data"]["instant"]["details"]["relative_humidity"] = 100.4
        rec = metno.extract(json.dumps(rec2).encode())
        self.assertEqual(bf.parse_location(rec, PLACES[0], NOW)["rh"], 100)

    def test_check(self):
        good = self.entry()
        bf.check_entry(good)
        for key, value in (("rh", 101), ("rh", 50.5), ("rh", None), ("rh3", good["rh3"][:3]),
                           ("rh3", [101] * 4), ("rh3", 5)):
            with self.assertRaises(bf.Invalid, msg=(key, value)):
                bf.check_entry(dict(good, **{key: value}))
        without = dict(good)
        del without["rh"]
        with self.assertRaises(bf.Invalid):  # rh3 だけは無い
            bf.check_entry(without)

    def test_broken_previous_humidity_is_dropped_not_the_place(self):
        old = dict(self.entry(), rh=500)
        feed = json.dumps(bf.make_feed([old], NOW)).encode()
        got = bf.parse_previous(feed, log=lambda *a: None)["places"]["tokyo"]
        self.assertNotIn("rh", got)
        self.assertNotIn("rh3", got)
        self.assertIn("fw2", got)

    def test_cache_without_humidity_is_fetched_whole(self):
        cache, seen = {}, []

        def get(url, headers):
            seen.append(dict(headers))
            return ok_get(url, headers)

        def run(now):
            metno.fetch_all(PLACES[:1], cache, get, lambda s: None, lambda: now, lambda *a: None)

        run(NOW)
        del cache["places"]["tokyo"]["data"]["rh"]  # 湿度を足す前の置き場
        run(NOW + 600)
        self.assertEqual(len(seen), 1)  # 3時間たつまでは聞かない
        run(NOW + 3 * 3600)
        self.assertNotIn("If-Modified-Since", seen[-1])
        self.assertIsNotNone(cache["places"]["tokyo"]["data"]["rh"])
        run(NOW + 6 * 3600)
        self.assertIn("If-Modified-Since", seen[-1])

    def test_reader(self):
        feed = bf.make_feed([self.entry()], NOW)
        self.assertEqual(reader.pick(feed, 35.69, 139.69, NOW)["humidity"], 60)
        # 2時間後は、予報の3時間おきの近い方(f0+1h → f0)
        self.assertEqual(reader.pick(feed, 35.69, 139.69, NOW + 2 * 3600)["humidity"], 61)
        self.assertEqual(reader.pick(feed, 35.69, 139.69, NOW + 4 * 3600)["humidity"], 64)
        self.assertEqual(reader.pick(feed, 35.69, 139.69, NOW + 5 * 3600 + 3000)["humidity"], 67)
        del feed["places"][0]["rh"], feed["places"][0]["rh3"]
        self.assertIsNone(reader.pick(feed, 35.69, 139.69, NOW)["humidity"])


class SurfaceWindTest(unittest.TestCase):
    """予報と過ぎた時の地上の風(fwind・pwind)。値は 速さ(m/s)×16 + 16方位、0 は無風。"""

    def test_code(self):
        for speed, wind_from, code in ((0, 90, 0), (0.49, 180, 0), (0.5, 0, 16), (3.2, 300, 3 * 16 + 13),
                                       (5, 359, 80), (5, 11.24, 80), (5, 11.25, 81), (150, 360, 99 * 16)):
            self.assertEqual(bf.wind_code(speed, wind_from), code, (speed, wind_from))
        self.assertEqual(bf.wind_code(1000, 337.5), bf.MAX_WIND_CODE)

    def test_same_recipe_as_now(self):
        e = bf.parse_location(record(), PLACES[0], NOW, None, surface_at())
        self.assertEqual((e["ws"], e["wd"]), (3.2, 300))
        self.assertEqual(e["fwind"], [3 * 16 + 13] * 24)    # 24時間先まで、どの枠も GFS と MET の平均
        e = bf.parse_location(record(), PLACES[0], NOW)     # GFS が無い時は MET の 0.7 倍
        self.assertEqual(e["fwind"], [2 * 16 + 0] * 24)

    def test_each_hour_has_its_own_value(self):
        r = record()
        for n, row in enumerate(r["hours"]):
            row[metno.SPEED], row[metno.FROM] = n / 0.7, (n * 22.5) % 360
        e = bf.parse_location(r, PLACES[0], NOW)
        f0 = e["f0"]
        for i in (0, 1, 15, 16, 23):
            n = next(n for n, row in enumerate(r["hours"]) if row[metno.T] == f0 + i * 3600)
            self.assertEqual(reader.forecast_wind(e, f0 + i * 3600), (n, (n * 22.5) % 360), i)
        self.assertIsNone(reader.forecast_wind(e, f0 - 3600))
        self.assertIsNone(reader.forecast_wind(e, f0 + 24 * 3600))

    def test_gfs_between_steps_and_beyond_its_end(self):
        t0 = HOUR0 - HOUR0 % gfs.STEP_SEC
        times = {t0 + k * gfs.STEP_SEC: {"tokyo": [0.0, -(10.0 + 6 * k)]} for k in range(4)}  # 北風が強まる
        e = bf.parse_location(record(speed=0.0), PLACES[0], NOW, None, gfs.Upper(t0, times))
        for i in (0, 1, 2):
            t = e["f0"] + i * 3600
            speed = (10.0 + 2 * (t - t0) / 3600) / 2
            self.assertEqual(reader.forecast_wind(e, t), (bf._round_half_up(speed), 0.0), i)
        self.assertEqual(e["fwind"][-1], 0)                 # GFS が届かない先は MET だけ(この見本は無風)

    def test_short_record_has_16(self):
        r = record()
        r["hours"], r["rh"] = r["hours"][:18], r["rh"][:18]
        e = bf.parse_location(r, PLACES[0], NOW)
        self.assertNotIn("fw2", e)
        self.assertEqual(len(e["fwind"]), 16)
        bf.check_entry(e)

    def entry(self, hour, speed, old=None):
        now = NOW + hour * 3600
        e = bf.parse_location(record(now=now, speed=speed / 0.7, direction=90), PLACES[0], now)
        bf.add_past(e, old)
        return e

    def test_past_is_what_was_published(self):
        a = self.entry(0, 3)
        self.assertEqual(a["pwind"], [None, None, None, 3 * 16 + 4])
        b = self.entry(1, 5, a)
        self.assertEqual(b["pwind"], [None, None, 3 * 16 + 4, 5 * 16 + 4])
        c = self.entry(3, 0, b)                             # 1時間抜けた所は null
        self.assertEqual(c["pwind"], [3 * 16 + 4, 5 * 16 + 4, None, 0])
        self.assertEqual([w is None for w in c["pwind"]], [w == 0 for w in c["pw"]])
        bf.check_entry(c)
        self.assertEqual(reader.past_wind(c, c["t"] - 3 * 3600), (3, 90.0))
        self.assertEqual(reader.past_wind(c, c["t"] - 3600), (5, 90.0))   # その時が抜けたら1時間前
        self.assertEqual(reader.past_wind(c, c["t"]), (0, None))
        self.assertIsNone(reader.past_wind(c, c["t"] - 4 * 3600))

    def test_first_publication_of_the_hour_is_kept(self):
        a = self.entry(0, 3)
        later = dict(a, t=a["t"] + 900, ws=7)
        bf.add_past(later, a)
        self.assertEqual(later["pwind"][-1], 3 * 16 + 4)

    def test_previous_without_wind(self):
        a = self.entry(0, 3)
        b = self.entry(1, 5, a)
        del b["pwind"], b["fwind"]                          # 風を足す前の配信
        c = self.entry(2, 6, b)
        self.assertEqual(c["pwind"], [None, None, 5 * 16 + 4, 6 * 16 + 4])  # 前の「今」の風だけは分かる
        self.assertNotEqual(c["pw"][1], 0)

    def test_check_and_broken_previous(self):
        good = self.entry(0, 3)
        bf.check_entry(good)
        for key, value in (("fwind", good["fwind"][:20]), ("fwind", [1600] * 24), ("fwind", [1.5] * 24),
                           ("fwind", [None] * 24), ("fwind", 5), ("pwind", [1] * 3), ("pwind", [-1] * 4),
                           ("pwind", ["a"] * 4), ("pwind", None)):
            bad = dict(good, **{key: value})
            with self.assertRaises(bf.Invalid, msg=(key, value)):
                bf.check_entry(bad)
            feed = json.dumps(bf.make_feed([dict(bad)], NOW)).encode()
            got = bf.parse_previous(feed, log=lambda *a: None)["places"]["tokyo"]
            self.assertNotIn(key, got)
            self.assertIn("pw", got)
            self.assertIn("fw2", got)

    def test_reader_without_fields(self):
        e = self.entry(0, 3)
        del e["fwind"], e["pwind"]
        self.assertIsNone(reader.forecast_wind(e, e["f0"]))
        self.assertIsNone(reader.past_wind(e, e["t"]))


class ReaderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.places = [
            {"id": "tokyo", "lat": 35.69, "lon": 139.69},
            {"id": "suva", "lat": -18.14, "lon": 178.44},
            {"id": "apia", "lat": -13.83, "lon": -171.77},
            {"id": "longyearbyen", "lat": 78.22, "lon": 15.65},
            {"id": "anchorage", "lat": 61.22, "lon": -149.90},
            {"id": "mcmurdo", "lat": -77.85, "lon": 166.67},
        ]
        cls.feed = feed_of(build(cls.places))

    def at(self, lat, lon, now=NOW, feed=None):
        return reader.pick(feed or self.feed, lat, lon, now)

    def test_nearest(self):
        self.assertEqual(self.at(35.0, 139.0)["id"], "tokyo")

    def test_date_line(self):
        self.assertEqual(self.at(-17.0, -179.5)["id"], "suva")   # 経度の差は 2度ほど
        self.assertEqual(self.at(-15.0, -174.0)["id"], "apia")
        self.assertLess(bf.distance_km(0, 179.9, 0, -179.9), 30)

    def test_poles(self):
        self.assertEqual(self.at(80.0, -5.0)["id"], "longyearbyen")
        self.assertEqual(self.at(-78.0, 170.0)["id"], "mcmurdo")
        self.assertIsNone(self.at(90.0, 0.0))   # 北極点は 1300km 離れている
        self.assertIsNone(self.at(-90.0, 0.0))
        self.assertLess(bf.distance_km(89.9, 0, 89.9, 180), 30)

    def test_too_far(self):
        self.assertIsNone(self.at(0.0, -30.0))
        lat_500 = 35.69 + 499 / 111.195
        self.assertEqual(self.at(lat_500, 139.69)["id"], "tokyo")
        self.assertIsNone(self.at(35.69 + 502 / 111.195, 139.69))

    def test_fresh(self):
        r = self.at(35.69, 139.69)
        self.assertEqual((r["weather"], r["cloud"]), (cv.LIGHT_RAIN, 90))
        self.assertEqual([s[0] for s in r["forecast"]], [HOUR0 + h * 3600 for h in (1, 4, 7, 10)])

    def test_stale_uses_forecast(self):
        r = self.at(35.69, 139.69, now=NOW + 3 * 3600)
        self.assertEqual((r["weather"], r["cloud"], r["temp"]), (cv.CLOUDY, 90, 14))
        self.assertEqual([s[0] for s in r["forecast"]], [HOUR0 + h * 3600 for h in (4, 7, 10, 13)])
        before = json.loads(json.dumps(self.feed))
        for p in before["places"]:
            del p["fcc"]                   # 足す前の配信は、雲の量が分からない
        self.assertIsNone(self.at(35.69, 139.69, now=NOW + 3 * 3600, feed=before)["cloud"])

    def test_four_slots_until_expiry(self):
        for minutes in range(0, 6 * 60, 7):
            r = self.at(35.69, 139.69, now=NOW + minutes * 60)
            self.assertEqual(len(r["forecast"]), 4, minutes)
            self.assertGreater(r["forecast"][0][0], NOW + minutes * 60)
        self.assertIsNone(self.at(35.69, 139.69, now=NOW + bf.MAX_AGE_SEC))

    def test_wind(self):
        r = self.at(35.69, 139.69)
        self.assertEqual((r["wind"], r["wind_low"], r["wind_high"]), ((3.2, 300), (10, 200), (110, 251)))
        feed = json.loads(json.dumps(self.feed))
        for key in ("ls", "ld", "hs", "hd"):
            del feed["places"][0][key]
        r = self.at(35.69, 139.69, feed=feed)
        self.assertEqual((r["wind_low"], r["wind_high"]), ((3.2, 300), (3.2, 300)))

    def test_new_fields_are_ignored(self):
        feed = json.loads(json.dumps(self.feed))
        feed["extra"] = {"x": 1}
        feed["places"][0]["drift"] = [1, 2]
        self.assertEqual(self.at(35.69, 139.69, feed=feed)["id"], "tokyo")
        bf.check_entry(feed["places"][0])

    def test_old_place_loses_to_next_nearest(self):
        feed = json.loads(json.dumps(self.feed))
        feed["places"].append(dict(feed["places"][0], id="old", la=35.0, lo=139.0, t=NOW - bf.MAX_AGE_SEC))
        self.assertEqual(self.at(35.0, 139.0, feed=feed)["id"], "tokyo")

    def test_unknown_version(self):
        self.assertIsNone(self.at(35.69, 139.69, feed=dict(self.feed, v=2)))


class KpTest(unittest.TestCase):
    @staticmethod
    def rows(now, value=3.33):
        first = now // bf.KP_STEP * bf.KP_STEP
        return json.dumps([
            {"time_tag": datetime.datetime.fromtimestamp(first + n * bf.KP_STEP, datetime.timezone.utc)
                                 .strftime("%Y-%m-%dT%H:%M:%S"), "kp": value}
            for n in range(-20, 20)]).encode()

    def test_published(self):
        out = build(kp_get=lambda url, limit: self.rows(NOW))
        kp = feed_of(out)["kp"]
        self.assertEqual(len(kp["k"]), bf.KP_SLOTS)
        self.assertEqual(kp["t0"], NOW // bf.KP_STEP * bf.KP_STEP - bf.KP_PAST * bf.KP_STEP)
        self.assertEqual(kp["k"][bf.KP_PAST], 3.33)

    def test_failure_keeps_weather_and_previous_kp(self):
        def down(url, limit):
            raise OSError("down")
        self.assertNotIn("kp", feed_of(build(kp_get=down)))
        before = raw_of(build(kp_get=lambda url, limit: self.rows(NOW)))
        out = build(previous=before, kp_get=down)
        self.assertEqual(out.status, "publish")
        self.assertIn("kp", feed_of(out))


def damp_get(now=NOW, **kw):
    """湿度がずっと 95% の偽の MET。"""
    def get(url, headers):
        doc = reply(place_in(url), now, **kw)
        for row in doc["properties"]["timeseries"]:
            row["data"]["instant"]["details"]["relative_humidity"] = 95
        return met_answer(json.dumps(doc).encode(), now)
    return get


class TimeLimitTest(unittest.TestCase):
    """時間切れを全部足した最悪が、workflow の上限に収まる(偽の時計。通信は毎回、時間切れの長さだけ掛かる)。"""

    # build() の外で掛かる分: 公開中の2つのファイル(30秒ずつ)、wind-state の ls-remote と fetch(60秒ずつ)
    BEFORE = 30 * 2 + 60 * 2
    # 準備と検査(実測 約30秒)、GRIB の展開と組み立て、置き場と成果物の保存
    AROUND = 60 + 60 + 60

    def setUp(self):
        self.t = 0.0

    def clock(self):
        return self.t

    def takes(self, seconds, result=None):
        def call(*args, **kw):
            self.t += seconds
            if result is None:
                raise urllib.error.URLError("timeout")
            return result(*args, **kw)
        return call

    def sleep(self, seconds):
        self.t += seconds

    def run_slow(self, cache=None, gfs_get=None, **kw):
        places = [{"id": "p%02d" % i, "lat": 30 + i * 0.5, "lon": 100} for i in range(40)]
        logs = []
        with mock.patch.object(metno.random, "uniform", lambda a, b: b):
            out = bf.build(places, cache={} if cache is None else cache, now_fn=lambda: NOW, jitter=90,
                           get=self.takes(metno.TIMEOUT_SEC, ok_get), sleep=self.sleep, clock=self.clock,
                           gfs_get=gfs_get or self.takes(gfs.TIMEOUT_SEC, FakeGfs()), log=logs.append,
                           kp_get=self.takes(30), ovation_get=self.takes(bf.OVATION_SECONDS + 30), **kw)
        return out, logs

    def limit(self):
        with open(os.path.join(ROOT, ".github", "workflows", "publish.yml"), encoding="utf-8") as f:
            text = f.read()
        build_job = text[text.index("\n  build:"):text.index("\n  deploy:")]
        return int(re.search(r"timeout-minutes: (\d+)", build_job).group(1)) * 60

    def test_all_timeouts_fit_in_the_job(self):
        self.run_slow()
        met = metno.DEADLINE_SEC + 2 * metno.TIMEOUT_SEC + metno.RETRY_WAIT  # 最後の1地点ぶん超える
        gfs_part = gfs.TOTAL_SEC + gfs.TIMEOUT_SEC
        self.assertLessEqual(self.t, met + gfs_part + 30 + bf.OVATION_SECONDS + 30)
        self.assertLessEqual(self.BEFORE + met + gfs_part + 30 + bf.OVATION_SECONDS + 30 + self.AROUND, self.limit())

    def test_gfs_shares_one_budget(self):
        """上空が持ち時間を使い切ったら、後の2つは要求を出さない。前に取った周期があれば使う。"""
        fake = FakeGfs()

        def slow(url, limit, byte_range=None):
            self.t += 45
            return fake(url, limit, byte_range)

        self.t = 0.0
        got = gfs.load_all(PLACES, {}, lambda: NOW, slow, lambda m: None, self.clock)
        self.assertEqual(got, (None, None, None))
        self.assertLessEqual(self.t, gfs.TOTAL_SEC + 45)

        cache = {}
        self.assertNotIn(None, gfs.load_all(PLACES, cache, lambda: NOW, FakeGfs(), lambda m: None, self.clock))
        self.t, later = 0.0, NOW + 6 * 3600
        upper, surface, sight = gfs.load_all(PLACES, cache, lambda: later, slow, lambda m: None, self.clock)
        self.assertTrue(upper and surface and sight)
        self.assertLessEqual(self.t, gfs.TOTAL_SEC + 45)
        self.assertEqual(sight.cycle, cache["gfsvis"]["cycle"])

    def test_visibility_has_its_own_cap(self):
        fake = FakeGfs()

        def slow(url, limit, byte_range=None):
            self.t += 25
            return fake(url, limit, byte_range)

        self.assertIsNone(gfs.load_visibility(PLACES, {}, NOW, slow, lambda m: None, self.clock))
        self.assertLessEqual(self.t, gfs.VISIBILITY_DEADLINE_SEC + 25)


class SkyTest(unittest.TestCase):
    """xs(雲量・降る物・雷)と gs(霧の段)。"""

    def test_every_value_reads_back_without_escapes(self):
        seen = set()
        for cloud in range(11):
            for fall in range(4):
                for thunder in (0, 1):
                    c = bf.sky_char(cloud * 10, fall, thunder)
                    self.assertEqual(reader.sky({"xs": c}, 0), (cloud, fall, thunder))
                    self.assertEqual(json.dumps(c), '"%s"' % c)  # JSON で逃がす字を使わない
                    seen.add(c)
        self.assertEqual(len(seen), 88)
        self.assertNotIn(bf.NO_SKY, seen)
        self.assertEqual("".join(bf.sky_char(v, 0, 0) for v in (-1, 0, 4, 5, 100, 140)), "###$--")

    def test_fog_level(self):
        for visibility, level in ((24000, 0), (10000, 0), (9999, 1), (4999, 2), (1999, 3), (999, 4),
                                  (499, 5), (199, 6), (99, 7), (49, 8), (1, 8), (None, 0)):
            self.assertEqual(bf.fog_level(False, 0, 95, visibility), level, visibility)
        self.assertEqual(bf.fog_level(False, 0.1, 95, 300), 0)    # 雨や雪で見えないのは霧にしない
        self.assertEqual(bf.fog_level(False, 0, 89, 300), 0)      # 乾いた煙霧
        self.assertEqual(bf.fog_level(False, 0, None, 300), 0)
        self.assertEqual(bf.fog_level(True, 0, None, None), 4)    # 記号が霧なら、視程が無くても
        self.assertEqual(bf.fog_level(True, 0, 60, 24000), 4)
        self.assertEqual(bf.fog_level(True, 0.5, 99, 120), 6)

    def test_precipitation_and_thunder_by_symbol(self):
        for symbol, want in (("clearsky_day", (0, False)), ("fog", (0, False)), ("cloudy", (0, False)),
                             ("lightrain", (1, False)), ("heavyrainshowersandthunder_night", (1, True)),
                             ("lightssleetshowersandthunder_day", (2, True)), ("snowandthunder", (3, True)),
                             ("heavysnowshowers_polartwilight", (3, False))):
            self.assertEqual(cv.precipitation(symbol), want, symbol)
        for bad in ("hail", "rain_noon", "", None, 1):
            self.assertIsNone(cv.precipitation(bad), bad)

    def test_slots(self):
        r = record(cloud=90.0, precip=0.3, symbol="snowandthunder")
        r["hours"][3][metno.SYMBOL], r["hours"][3][metno.CLOUD] = "fog", 100
        r["hours"][20][metno.SYMBOL] = "hail"
        e = bf.parse_location(r, PLACES[0], NOW)
        self.assertEqual(len(e["xs"]), 29)
        self.assertEqual(e["xs"][:4], "!!!!")
        self.assertEqual(reader.sky(e, 4), (9, 3, 1))
        self.assertEqual(reader.sky(e, reader.forecast_slot(e, HOUR0 + 3 * 3600)), (10, 0, 0))
        self.assertEqual(reader.sky(e, reader.forecast_slot(e, HOUR0 + 2 * 3600)), (9, 0, 0))
        self.assertIsNone(reader.sky(e, reader.forecast_slot(e, HOUR0 + 20 * 3600)))  # 知らない記号
        self.assertEqual(e["gs"], "".join("4" if k == 7 else "0" for k in range(29)))
        bf.check_entry(e)

    def test_no_fog_no_key(self):
        e = bf.parse_location(record(), PLACES[0], NOW)
        self.assertNotIn("gs", e)
        self.assertEqual(reader.fog(e, 4), 0)

    def test_short_record_has_21_slots(self):
        r = record()
        del r["hours"][20:]
        e = bf.parse_location(r, PLACES[0], NOW)
        self.assertEqual(len(e["xs"]), 21)
        bf.add_past(e, None)
        bf.check_entry(e)

    def test_visibility_from_gfs(self):
        f = feed_of(build(gfs_get=FakeGfs(visibility=300.0), get=damp_get(precip=0.0)))
        p = f["places"][0]
        self.assertEqual((reader.fog(p, 4), reader.fog(p, 5)), (5, 5))
        self.assertEqual(p["gs"], "000" + "5" * 26)  # 過ぎた枠は、配った時の値だけ
        out = build(gfs_get=FakeGfs(visibility=300.0), get=damp_get())
        self.assertEqual(reader.fog(feed_of(out)["places"][0], 4), 0)  # 雨が降っている

    def test_visibility_failure_does_not_touch_wind(self):
        for gfs_get in (FakeGfs(visibility=None), FakeGfs(visibility=float("nan")), FakeGfs(visibility=-5.0),
                        FakeGfs(visibility=1e9)):
            cache = {}
            out = build(gfs_get=gfs_get, cache=cache)
            self.assertEqual((out.status, out.wind, out.alert), ("publish", "first", False))
            self.assertIn("視程 なし", out.note)
            self.assertNotIn("gfsvis", cache)
            p = feed_of(out)["places"][0]
            self.assertEqual(len(p["xs"]), 29)
            self.assertNotIn("gs", p)
            self.assertIn("ls", p)

    def test_visibility_down_uses_saved_cycle(self):
        cache = {}
        get = damp_get(precip=0.0)
        build(gfs_get=FakeGfs(visibility=700.0), cache=cache, get=get)
        later = NOW + 6 * 3600
        out = build(gfs_get=FakeGfs(down=True), cache=cache, now=later, force=True,
                    get=damp_get(later, precip=0.0))
        p = feed_of(out)["places"][0]
        self.assertEqual(reader.fog(p, 4), 4)
        # 前の周期が届かない先の枠は 0(古い値を伸ばさない)
        self.assertEqual(p["gs"][-1], "0")

    def test_past_carries_the_published_values(self):
        cache = {}
        first = build(gfs_get=FakeGfs(visibility=300.0), cache=cache,
                      get=lambda u, h: ok_get(u, h, symbol="rainandthunder", cloud=70.0, precip=4.0))
        out = build(previous=raw_of(first), now=NOW + 3600, force=True,
                    get=damp_get(NOW + 3600, symbol="clearsky_day", cloud=0.0, precip=0.0))
        p = feed_of(out)["places"][0]
        self.assertEqual((reader.sky(p, 2), reader.sky(p, 3), reader.sky(p, 4)), ((7, 1, 1), (0, 0, 0), (0, 0, 0)))
        self.assertEqual((p["pw"][2], p["pp"]), (cv.THUNDER, [0, 0, 4, 0]))
        self.assertIsNone(reader.sky(p, 0))

    def test_previous_without_sky(self):
        """今公開している形(xs も gs も無い)から引き継ぐ。過ぎた枠は値なし、霧の天候は段 4。"""
        old = bf.parse_location(record(symbol="fog", precip=0.0), PLACES[0], NOW)
        bf.add_past(old, None)
        del old["xs"], old["gs"]
        bf.check_entry(old)
        new = bf.parse_location(record(now=NOW + 3600), PLACES[0], NOW + 3600)
        bf.add_past(new, old)
        bf.check_entry(new)
        self.assertEqual(new["xs"][:3], "!!!")
        self.assertIsNone(reader.sky(new, 2))
        self.assertEqual((reader.fog(new, 2), reader.fog(new, 3)), (4, 0))

    def test_broken_previous_sky_is_dropped_not_the_place(self):
        e = bf.parse_location(record(symbol="fog", precip=0.0), PLACES[0], NOW)
        bf.add_past(e, None)
        for key, bad in (("xs", 5), ("xs", "#" * 28), ("xs", '"' * 29), ("xs", "\\" * 29),
                         ("gs", "9" * 29), ("gs", "0" * 21), ("gs", ["0"] * 29)):
            broken = dict(e, **{key: bad})
            with self.assertRaises(bf.Invalid):
                bf.check_entry(broken)
            bf.drop_bad_extras(broken, lambda m: None)
            self.assertNotIn(key, broken)
            self.assertIn("gs" if key == "xs" else "xs", broken)
            bf.check_entry(broken)
        # 予報の続きがこわれて捨てた時は、長さの合わない xs・gs も捨てる
        broken = dict(e, fw2=[1] * 3)
        bf.drop_bad_extras(broken, lambda m: None)
        self.assertFalse({"fw2", "xs", "gs"} & broken.keys())
        bf.check_entry(broken)

    def test_forecast_cloud(self):
        r = record()
        for n, value in enumerate((0.0, 12.5, 99.6, 50.0), 1):   # r["hours"][0] が「今」の時
            r["hours"][n][metno.CLOUD] = value
        e = bf.parse_location(r, PLACES[0], NOW)
        self.assertEqual(e["fcc"], [0, 13, 100])                   # f0 から1時間おきの3個
        for bad in ([0, 13], [0, 13, 101], [0, 13, None], [0, 13.5, 100], "abc"):
            broken = dict(e, fcc=bad)
            with self.assertRaises(bf.Invalid):
                bf.check_entry(broken)
            bf.drop_bad_extras(broken, lambda m: None)
            self.assertNotIn("fcc", broken)
            self.assertIn("xs", broken)
            bf.check_entry(broken)

    def test_reader_uses_forecast_cloud_when_old(self):
        f = feed_of(build())
        p = f["places"][0]
        p["fcc"] = [10, 20, 30]
        got = reader.pick(f, p["la"], p["lo"], p["f0"] + 2 * 3600)
        self.assertEqual(got["cloud"], 30)
        self.assertIsNone(reader.pick(f, p["la"], p["lo"], p["f0"] + 4 * 3600)["cloud"])

    def test_rain_amount_in_the_further_hours(self):
        r = record()
        r["hours"][18 + 1][metno.SYMBOL], r["hours"][18 + 1][metno.PRECIP] = "heavyrain", 12.0
        e = bf.parse_location(r, PLACES[0], NOW)
        self.assertEqual(e["fp2"], [0, 0, 12, 0, 0, 0, 0, 0])


if __name__ == "__main__":
    unittest.main()
