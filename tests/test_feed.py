"""python3 -m unittest discover -s tests"""

import functools
import http.server
import io
import datetime
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import build_feed as bf  # noqa: E402
import convert as cv  # noqa: E402
import reader  # noqa: E402

NOW = 1_800_000_000 - (1_800_000_000 % 3600) + 15 * 60  # 毎時15分
HOUR0 = NOW - 15 * 60

PLACES = [
    {"id": "tokyo", "lat": 35.69, "lon": 139.69},
    {"id": "sydney", "lat": -33.87, "lon": 151.21},
    {"id": "reykjavik", "lat": 64.15, "lon": -21.94},
]


def reply(place, now=NOW, **current):
    """Open-Meteo の1地点ぶんの応答の形をした物。"""
    cur = {"time": now - now % 900, "interval": 900, "temperature_2m": 11.34, "weather_code": 61,
           "cloud_cover": 90, "precipitation": 0.3, "snowfall": 0.0,
           "wind_speed_10m": 3.44, "wind_direction_10m": 360}
    cur.update(current)
    start = now - now % 3600
    n = bf.REQUEST_HOURS
    return {
        "latitude": place["lat"] + 0.03, "longitude": place["lon"] - 0.03, "elevation": 40.0,
        "current": cur,
        "hourly": {
            "time": [start + i * 3600 for i in range(n)],
            "weather_code": [3] * n,
            "temperature_2m": [i + 0.5 for i in range(n)],
            "precipitation": [0.0] * n, "snowfall": [0.0] * n,
            "wind_speed_850hPa": [9.97] * n, "wind_direction_850hPa": [200] * n,
            "wind_speed_400hPa": [110.0] * n, "wind_direction_400hPa": [251] * n,
        },
    }


def places_in(url):
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    pairs = zip(q["latitude"][0].split(","), q["longitude"][0].split(","))
    return [{"lat": float(a), "lon": float(o)} for a, o in pairs]


def ok_get(url, limit, now=NOW):
    return json.dumps([reply(p, now) for p in places_in(url)]).encode()


def http_error(code, reason=""):
    body = io.BytesIO(json.dumps({"error": True, "reason": reason}).encode())
    return urllib.error.HTTPError("http://x", code, "x", {}, body)


def build(places=PLACES, previous=None, now=NOW, get=None, **kw):
    get = get or (lambda url, limit: ok_get(url, limit, now))
    if previous is not None:
        kw.setdefault("weather", ("found", previous))
    return bf.build(places, now_fn=lambda: now, get=get,
                    sleep=lambda s: None, log=lambda m: None, **kw)


def raw_of(outcome):
    return outcome.files["weather.json"]


def feed_of(outcome):
    return json.loads(raw_of(outcome))


class ConvertTest(unittest.TestCase):
    TABLE = [
        # コード, 雨 mm/h, 雪(水) mm/h, 期待
        (0, 0, 0, cv.SUNNY), (1, 0, 0, cv.SUNNY), (2, 0, 0, cv.PARTLY_CLOUDY), (3, 0, 0, cv.CLOUDY),
        (45, 0, 0, cv.FOG), (48, 0, 0, cv.FOG),
        (51, 0.2, 0, cv.LIGHT_RAIN), (55, 1.2, 0, cv.LIGHT_RAIN), (61, 2.0, 0, cv.LIGHT_RAIN),
        (63, 7.5, 0, cv.LIGHT_RAIN), (63, 7.6, 0, cv.HEAVY_RAIN), (65, 2.0, 0, cv.HEAVY_RAIN),
        (80, 0.4, 0, cv.LIGHT_RAIN), (81, 9.0, 0, cv.HEAVY_RAIN), (82, 1.0, 0, cv.HEAVY_RAIN),
        (95, 0, 0, cv.THUNDER), (96, 3, 0, cv.THUNDER), (97, 3, 0, cv.THUNDER), (99, 30, 1, cv.THUNDER),
        (56, 0.3, 0, cv.SLEET), (57, 0.8, 0, cv.SLEET), (66, 1.5, 0, cv.SLEET), (67, 8.0, 0, cv.SLEET),
        (61, 1.0, 0.5, cv.SLEET), (73, 0.5, 0.5, cv.SLEET), (85, 0.1, 0.1, cv.SLEET),
        (61, 1.0, 0.09, cv.LIGHT_RAIN), (73, 0.09, 1.0, cv.SNOW),
        (71, 0, 0.2, cv.SNOW), (75, 0, 3, cv.SNOW), (77, 0, 0, cv.SNOW), (86, 0, 2, cv.SNOW),
        (61, 0, 0.5, cv.SNOW),
        (4, 0, 0, cv.UNKNOWN), (58, 1, 0, cv.UNKNOWN), (100, 0, 0, cv.UNKNOWN),
    ]

    def test_table(self):
        for code, rain, snow, want in self.TABLE:
            with self.subTest(code=code, rain=rain, snow=snow):
                self.assertEqual(cv.classify(code, rain, snow), want)

    def test_numbers_are_fixed(self):
        self.assertEqual(
            [cv.UNKNOWN, cv.SUNNY, cv.PARTLY_CLOUDY, cv.CLOUDY, cv.FOG, cv.LIGHT_RAIN,
             cv.HEAVY_RAIN, cv.THUNDER, cv.SLEET, cv.SNOW], list(range(10)))


class ParseTest(unittest.TestCase):
    def test_values(self):
        e = bf.parse_location(reply(PLACES[0], precipitation=2.0), PLACES[0], NOW)
        self.assertEqual(e["w"], cv.HEAVY_RAIN)   # 15分で 2mm = 8mm/時
        self.assertEqual(e["p"], 8)
        self.assertEqual((e["tc"], e["ws"], e["wd"], e["c"]), (11.3, 3.4, 0, 90))
        self.assertEqual(e["f0"], HOUR0 + 3600)
        self.assertEqual(e["t"], NOW)
        self.assertEqual(len(e["fw"]), bf.FORECAST_SLOTS)
        self.assertEqual(e["fc"][:3], [2, 3, 4])  # 1.5, 2.5, 3.5 は切り上げ
        bf.check_entry(e)

    def test_snow_amount_is_centimetres(self):
        e = bf.parse_location(reply(PLACES[0], weather_code=73, precipitation=1.0, snowfall=0.7), PLACES[0], NOW)
        self.assertEqual((e["w"], e["p"]), (cv.SNOW, 4))  # 0.7cm = 水1mm(15分)

    def test_sleet_from_total_and_snow(self):
        def kind(precipitation, snowfall):
            d = reply(PLACES[0], weather_code=73, precipitation=precipitation, snowfall=snowfall)
            return bf.parse_location(d, PLACES[0], NOW)["w"]

        self.assertEqual(kind(1.0, 0.35), cv.SLEET)   # 水1.0のうち雪は0.5
        self.assertEqual(kind(0.1, 0.07), cv.SNOW)    # 全部が雪
        self.assertEqual(kind(0.3, 0.2), cv.SNOW)     # 引き算の丸めの残りは雨にしない
        self.assertEqual(kind(0.3, 0.19), cv.SNOW)    # 残り 0.03mm(15分)は、4倍すると 0.1 を超える

    def test_upper_wind(self):
        def make(**change):
            d = reply(PLACES[0])
            for k, v in change.items():
                d["hourly"][k] = [v] * len(d["hourly"]["time"])
            return d

        e = bf.parse_location(reply(PLACES[0]), PLACES[0], NOW)
        self.assertEqual((e["ls"], e["ld"], e["hs"], e["hd"]), (10, 200, 110, 251))
        d = reply(PLACES[0])  # 毎時15分なら切り捨ての時刻、45分なら次の時刻の値を使う
        d["hourly"]["wind_speed_400hPa"][:2] = [1, 2]
        self.assertEqual(bf.parse_location(d, PLACES[0], NOW)["hs"], 1)
        d["current"]["time"] = HOUR0 + 2700
        self.assertEqual(bf.parse_location(d, PLACES[0], NOW)["hs"], 2)
        high = make()
        high["elevation"] = 3627
        e = bf.parse_location(high, PLACES[0], NOW)
        self.assertNotIn("ls", e)
        self.assertEqual(e["hs"], 110)
        for bad in (None, 500, "x"):
            e = bf.parse_location(make(wind_speed_400hPa=bad), PLACES[0], NOW)
            self.assertNotIn("hs", e)
            self.assertNotIn("hd", e)
            bf.check_entry(e)
        with self.assertRaises(bf.Invalid):
            bf.check_entry(dict(e, hs=3))   # 速さだけで向きが無い
        with self.assertRaises(bf.Invalid):
            bf.check_entry({k: v for k, v in e.items() if k != "ld"})

    def test_broken(self):
        def broken(change):
            d = reply(PLACES[0])
            change(d)
            with self.assertRaises(bf.Invalid):
                bf.parse_location(d, PLACES[0], NOW)

        broken(lambda d: d.pop("current"))
        broken(lambda d: d.pop("hourly"))
        broken(lambda d: d["current"].update(temperature_2m=None))
        broken(lambda d: d["current"].update(temperature_2m="11"))
        broken(lambda d: d["current"].update(temperature_2m=float("nan")))
        broken(lambda d: d["current"].update(cloud_cover=101))
        broken(lambda d: d["current"].update(weather_code=4))
        broken(lambda d: d["current"].update(precipitation=-1))
        broken(lambda d: d["current"].update(snowfall=None))
        broken(lambda d: d["current"].update(time=NOW - 4 * 3600))
        broken(lambda d: d["current"].update(interval=0))
        broken(lambda d: d.update(latitude=0.0))
        broken(lambda d: d["hourly"]["weather_code"].pop())
        broken(lambda d: d["hourly"]["time"].__setitem__(5, d["hourly"]["time"][5] + 1))
        broken(lambda d: [v.__delitem__(slice(10, None)) for v in d["hourly"].values()])
        broken(lambda d: d["hourly"]["temperature_2m"].__setitem__(3, None))


class BuildTest(unittest.TestCase):
    def test_publish(self):
        out = build()
        self.assertEqual((out.status, out.fresh, out.carried, out.missing), ("publish", 3, 0, 0))
        f = feed_of(out)
        self.assertEqual(f["v"], 1)
        self.assertEqual(f["made"], NOW)
        self.assertIn("Open-Meteo", f["src"])
        self.assertEqual([p["id"] for p in f["places"]], ["tokyo", "sydney", "reykjavik"])

    def test_request(self):
        url = bf.request_url(PLACES)
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        n = len(q["current"][0].split(",")) + len(q["hourly"][0].split(","))
        self.assertEqual(n, 15)
        self.assertEqual(q["wind_speed_unit"], ["ms"])
        self.assertEqual(q["timeformat"], ["unixtime"])

    def test_one_broken_place_keeps_previous_value(self):
        before = raw_of(build(now=NOW - 3600))

        def get(url, limit):
            data = json.loads(ok_get(url, limit))
            data[1]["current"]["temperature_2m"] = None
            return json.dumps(data).encode()

        out = build(previous=before, get=get)
        self.assertEqual((out.status, out.fresh, out.carried, out.missing), ("publish", 2, 1, 0))
        sydney = feed_of(out)["places"][1]
        self.assertEqual((sydney["id"], sydney["t"]), ("sydney", NOW - 3600))

    def test_one_broken_place_without_previous_is_left_out(self):
        def get(url, limit):
            data = json.loads(ok_get(url, limit))
            data[0] = {"error": True}
            return json.dumps(data).encode()

        out = build(get=get)
        self.assertEqual((out.status, out.missing), ("publish", 1))
        self.assertEqual([p["id"] for p in feed_of(out)["places"]], ["sydney", "reykjavik"])

    def test_one_chunk_fails(self):
        places = [{"id": "p%d" % i, "lat": i * 0.5, "lon": 10.0} for i in range(150)]
        calls = []

        def get(url, limit):
            asked = places_in(url)
            calls.append(len(asked))
            if asked[0]["lat"] == 25.0:  # 2つ目のまとまり
                raise urllib.error.URLError("down")
            return ok_get(url, limit)

        out = build(places, get=get)
        self.assertEqual((out.status, out.fresh, out.missing), ("publish", 100, 50))
        self.assertEqual(calls, [50, 50, 50, 50, 50])  # 失敗したまとまりは2回やり直す

    def test_too_many_missing_is_not_published(self):
        def get(url, limit):
            data = json.loads(ok_get(url, limit))
            data[0] = data[1] = None
            return json.dumps(data).encode()

        self.assertEqual(build(get=get).status, "fail")

    def test_all_fail(self):
        def down(url, limit):
            raise urllib.error.URLError("down")

        for age, want in ((3600, "skip"), (4 * 3600, "fail")):
            out = build(previous=raw_of(build(now=NOW - age)), get=down)
            self.assertEqual((out.status, out.files), (want, {}))
        self.assertEqual(build(get=down).status, "fail")

    def test_broken_body(self):
        for body in (b"", b"<html>", b'{"error":true}', b"[]", b"[1,2,3]", b'[{"current":{}}]'):
            with self.subTest(body=body):
                out = build(get=lambda url, limit: body)
                self.assertEqual((out.status, out.files), ("fail", {}))

    def test_old_values_are_dropped(self):
        before = raw_of(build(now=NOW - bf.MAX_AGE_SEC - 60))

        def get(url, limit):
            data = json.loads(ok_get(url, limit))
            data[2] = None
            return json.dumps(data).encode()

        out = build(previous=before, get=get)
        self.assertEqual((out.carried, out.missing), (0, 1))

    def test_moved_place_is_not_carried(self):
        before = raw_of(build(now=NOW - 3600))
        moved = [dict(PLACES[0], lat=34.0)] + PLACES[1:]

        def get(url, limit):
            data = json.loads(ok_get(url, limit))
            data[0] = None
            return json.dumps(data).encode()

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

        def never(url, limit):
            raise AssertionError("取りに行った")

        self.assertEqual(build(previous=before, get=never, min_age=2400).status, "skip")
        self.assertEqual(build(previous=before, min_age=2400, force=True).status, "publish")
        self.assertEqual(build(previous=before, min_age=300).status, "publish")

    def test_minute_limit_waits_once(self):
        calls, waits = [], []

        def get(url, limit):
            calls.append(1)
            if len(calls) == 1:
                raise http_error(429, "Minutely API request limit exceeded.")
            return ok_get(url, limit)

        data = bf.fetch_chunk(PLACES, get, waits.append)
        self.assertEqual((len(data), waits), (3, [bf.MINUTE_LIMIT_WAIT]))

    def test_daily_limit_stops_at_once(self):
        calls = []

        def get(url, limit):
            calls.append(1)
            raise http_error(429, "Daily API request limit exceeded.")

        places = [{"id": "p%d" % i, "lat": 1.0, "lon": 1.0} for i in range(120)]
        self.assertEqual(build(places, get=get).status, "fail")
        self.assertEqual(len(calls), 1)

    def test_client_error_is_not_retried(self):
        calls = []

        def get(url, limit):
            calls.append(1)
            raise http_error(400)

        build(get=get)
        self.assertEqual(len(calls), 1)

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

            def down(url, limit):
                raise urllib.error.URLError("down")

            args = ["--places", places, "--out", out]
            quiet = mock.patch("sys.stdout", new_callable=io.StringIO)
            env = mock.patch.dict(os.environ, {"GITHUB_OUTPUT": output})
            with quiet, env, mock.patch.object(bf, "RETRY_WAITS", ()):
                with mock.patch.object(bf, "fetch_all", lambda *a, **k: {}):
                    self.assertEqual(bf.main(args), 1)
                self.assertFalse(os.path.exists(out))
                real = bf.build
                with mock.patch.object(bf, "build", lambda places, **k: real(
                        places, now_fn=lambda: NOW, get=ok_get, log=lambda m: None, **k)):
                    self.assertEqual(bf.main(args), 0)
            self.assertEqual(sorted(os.listdir(out)), ["index.html", "weather.json", "wind.json"])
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
        self.assertTrue(120 <= len(self.places) <= 160)
        ids = {p["id"] for p in self.places}
        need = ("sapporo tokyo osaka naha seoul taipei beijing singapore sydney dubai cairo paris london "
                "reykjavik new_york los_angeles honolulu sao_paulo").split()
        self.assertEqual(set(need) - ids, set())

    def test_full_feed_size_and_calls(self):
        # 全地点がいちばん長い値を持った時でも上限に入る。
        entries = [{"id": p["id"], "la": p["lat"], "lo": p["lon"], "t": NOW, "w": 9, "c": 100, "p": 123.4,
                    "tc": -40.5, "ws": 30.5, "wd": 359, "ls": 100.5, "ld": 359, "hs": 130.5, "hd": 359,
                    "f0": NOW, "fw": [9] * 16, "fc": [-40] * 16}
                   for p in self.places]
        self.assertLessEqual(len(bf.encode_feed(bf.make_feed(entries, NOW))), bf.MAX_FEED_BYTES)
        per_run = len(self.places) * max(1.0, (len(bf.CURRENT_VARS) + len(bf.HOURLY_VARS)) / 10)
        self.assertLess(per_run, 600)          # 1分の上限
        self.assertLess(per_run * 36, 10_000)  # 1日の上限(40分おきに走り続けても)
        self.assertLess(per_run * 24 * 31, 300_000)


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
        self.assertEqual((r["weather"], r["cloud"], r["temp"]), (cv.CLOUDY, None, 4))
        self.assertEqual([s[0] for s in r["forecast"]], [HOUR0 + h * 3600 for h in (4, 7, 10, 13)])

    def test_four_slots_until_expiry(self):
        for minutes in range(0, 6 * 60, 7):
            r = self.at(35.69, 139.69, now=NOW + minutes * 60)
            self.assertEqual(len(r["forecast"]), 4, minutes)
            self.assertGreater(r["forecast"][0][0], NOW + minutes * 60)
        self.assertIsNone(self.at(35.69, 139.69, now=NOW + bf.MAX_AGE_SEC))

    def test_wind(self):
        r = self.at(35.69, 139.69)
        self.assertEqual((r["wind"], r["wind_low"], r["wind_high"]), ((3.4, 0), (10, 200), (110, 251)))
        feed = json.loads(json.dumps(self.feed))
        for key in ("ls", "ld", "hs", "hd"):
            del feed["places"][0][key]
        r = self.at(35.69, 139.69, feed=feed)
        self.assertEqual((r["wind_low"], r["wind_high"]), ((3.4, 0), (3.4, 0)))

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


if __name__ == "__main__":
    unittest.main()
