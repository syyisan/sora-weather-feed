"""風の積み上げの検査。何日ぶんもの配信を模擬して、読む側(reader.py)の位置を比べる。"""

import json
import math
import os
import random
import subprocess
import sys
import tempfile
import unittest
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import build_feed as bf  # noqa: E402
import gfs  # noqa: E402
import reader  # noqa: E402
import state  # noqa: E402
import wind  # noqa: E402
from test_feed import NOW, PLACES, FakeGfs, down, ok_get  # noqa: E402

H = 3600
STEP = wind.STEP_SEC
DAY0 = 1_800_000_000 - 1_800_000_000 % 86400
# 位置の丸め(積み上げは 0.1秒まで)で許すずれ(m)
TOLERANCE_M = 30.0
PROMISE_SEC = 3 * H  # 配信した時刻から、少なくともここまでは後の配信でも変わらない(約束)


def fake_series(place, now, scale=1.0, turn=0):
    """その時に取れた予報。取るたびに少し食い違い、風向きは時間で回る。"""
    rng = random.Random("%s %d" % (place["id"], now))
    result = {}
    for n, (key, _) in enumerate(wind.LAYERS):
        values = {}
        for t in range(wind.floor_step(now), now + wind.HORIZON_SEC + 2 * STEP, STEP):
            base = (6, 30)[n] + (5, 20)[n] * math.sin(t / 40000.0 + n)
            speed = max(0, base + rng.uniform(-4, 4)) * scale
            direction = t / 900.0 + 40 * n + rng.uniform(-40, 40) + turn
            values[t] = (min(int(speed), wind.MAX_SPEED), int(direction) % 360)
        result[key] = values
    return result


def publish(previous, now, places=PLACES, **kw):
    """1回ぶん。実際と同じように、書き出した物を読み直して次の元にする。"""
    fresh = {p["id"]: fake_series(p, now, **kw) for p in places}
    raw = wind.encode(wind.advance(previous, places, fresh, now))
    return wind.parse(raw), raw


def position(raw, place, t, speeds=None):
    return reader.wind_position(json.loads(raw), place["lat"], place["lon"], t, speeds)


def gap_m(a, b):
    return 1000.0 * max(math.dist(a[k], b[k]) for k in ("l", "h"))


def chain(times, **kw):
    previous, result = None, []
    for now in times:
        previous, raw = publish(previous, now, **kw)
        result.append((now, raw))
    return result


def irregular_times(days, seed=1):
    """1時間ごと。開始は最大50分ずれ、ときどき1〜2回抜ける。"""
    rng = random.Random(seed)
    times, hour = [], 0
    while hour < days * 24:
        times.append(DAY0 + hour * H + rng.randrange(0, 3000))
        hour += 1 if rng.random() > 0.1 else rng.randrange(2, 4)
    return times


class ContinuityTest(unittest.TestCase):
    def assert_same_until_frozen(self, old, new, speeds=None):
        """古い配信を持つ人と新しい配信の人が、古い方の「変えない範囲」で同じ位置にいる。"""
        made, old_raw = old
        later, new_raw = new
        start = max(json.loads(new_raw)["t0"], later - 2 * H)
        end = wind.ceil_step(made + PROMISE_SEC)
        worst = 0.0
        t = start
        while t <= end:
            for p in PLACES:
                worst = max(worst, gap_m(position(old_raw, p, t, speeds), position(new_raw, p, t, speeds)))
            t += 977
        return worst

    def test_ten_days_with_delays(self):
        files = chain(irregular_times(10))
        rng = random.Random(2)
        worst = 0.0
        for i in range(1, len(files)):
            speeds = {k: sorted(rng.uniform(0, 80) for _ in range(5)) for k in ("l", "h")}
            for back in (1, 3):
                if i - back >= 0:
                    worst = max(worst, self.assert_same_until_frozen(files[i - back], files[i], speeds))
        self.assertLess(worst, TOLERANCE_M)

    def test_matches_brute_force(self):
        """区切りごとの積み上げが、点の速度を最初から足した位置と同じ(速さを後から変えても)。"""
        files = chain(irregular_times(4, seed=3))
        doc = json.loads(files[-1][1])
        for speeds in (None, {"l": [1, 2, 3, 4, 50], "h": [50, 4, 3, 2, 1]}):
            table = speeds or reader.CLOUD_SPEEDS
            for index, place in enumerate(PLACES):
                for layer in ("l", "h"):
                    # どの点の値も、その点が入っている最後の配信から拾う
                    history = {}
                    for _, raw in files:
                        d = json.loads(raw)
                        e = d["places"][index]
                        for n, (s, deg) in enumerate(zip(e[layer]["s"], e[layer]["d"])):
                            history[d["t0"] + n * STEP] = (s, deg)
                    first = json.loads(files[0][1])["t0"]
                    pos, prev_v = [0.0, 0.0], None
                    for t in range(first, doc["t0"] + 3 * STEP + 1, STEP):
                        s, deg = history[t]
                        c = reader.cloud_speed(wind.KNOTS[layer], table[layer], s) / 1000.0
                        v = (-math.sin(math.radians(deg)) * c, -math.cos(math.radians(deg)) * c)
                        if prev_v:
                            pos = [pos[k] + (v[k] + prev_v[k]) * STEP / 2 for k in (0, 1)]
                        prev_v = v
                    got = position(files[-1][1], place, doc["t0"] + 3 * STEP, speeds)[layer]
                    self.assertLess(1000 * math.dist(got, pos), TOLERANCE_M, (place["id"], layer))

    def outage(self, hours):
        times = [DAY0 + h * H + 1000 for h in range(48)]
        times += [times[-1] + (hours + 1) * H + h * H for h in range(12)]
        files = chain(times)
        before, after = files[47], files[48]
        worst = 0.0
        for p in PLACES:
            # 抜ける前の配信を持ち続けた人が、戻った配信へ替える時(戻ってから2時間の間)
            t = after[0]
            while t <= after[0] + 2 * H:
                worst = max(worst, gap_m(position(before[1], p, t), position(after[1], p, t)))
                t += 600
        return worst

    def test_twelve_hour_gap(self):
        self.assertLess(self.outage(12), TOLERANCE_M)

    def test_gap_longer_than_horizon(self):
        self.assertLess(self.outage(60), TOLERANCE_M)

    def test_forecast_turns_around(self):
        previous, a = publish(None, NOW)
        previous, b = publish(previous, NOW + H, scale=4.0, turn=180)
        self.assertLess(self.assert_same_until_frozen((NOW, a), (NOW + H, b)), TOLERANCE_M)
        # 新しい予報は、変えない範囲より先に入っている
        far = NOW + 20 * H
        self.assertGreater(gap_m(position(a, PLACES[0], far), position(b, PLACES[0], far)), 100_000)

    def test_date_boundary(self):
        files = chain([DAY0 + 86400 * 3 + h * H + 61 for h in range(-30, 30)])
        for old, new in zip(files, files[1:]):
            self.assertLess(self.assert_same_until_frozen(old, new), TOLERANCE_M)
        for _, raw in files:
            self.assertEqual(json.loads(raw)["t0"] % STEP, 0)

    def test_no_jumps_inside_one_file(self):
        _, raw = chain(irregular_times(2))[-1]
        doc = json.loads(raw)
        top = max(max(v) for v in reader.CLOUD_SPEEDS.values())
        t = doc["t0"] - H
        last = position(raw, PLACES[0], t)
        while t < doc["t0"] + 45 * H:
            t += 60
            now = position(raw, PLACES[0], t)
            self.assertLessEqual(gap_m(last, now), top * 60 + 1, t)
            last = now

    def test_nodes_cover_past_and_future(self):
        for now, raw in chain(irregular_times(2)):
            doc = json.loads(raw)
            n = len(doc["places"][0]["l"]["s"])
            self.assertLessEqual(doc["t0"], now - wind.KEEP_PAST_SEC)
            self.assertGreaterEqual(doc["t0"] + (n - 1) * STEP, now + wind.HORIZON_SEC)

    def test_clock_going_back_keeps_values(self):
        previous, a = publish(None, NOW + 9 * H)
        _, b = publish(previous, NOW)
        self.assertEqual(json.loads(a)["t0"], json.loads(b)["t0"])
        t = NOW + 9 * H
        self.assertLess(gap_m(position(a, PLACES[0], t), position(b, PLACES[0], t)), TOLERANCE_M)

    def test_failed_place_keeps_moving(self):
        previous, a = publish(None, NOW)
        fresh = {PLACES[0]["id"]: fake_series(PLACES[0], NOW + H)}  # 残りは取れなかった
        raw = wind.encode(wind.advance(previous, PLACES, fresh, NOW + H))
        doc = json.loads(raw)
        self.assertEqual([e["id"] for e in doc["places"]], [p["id"] for p in PLACES])
        for t in (NOW + H, NOW + 30 * H, NOW + 60 * H):  # 前の予報のまま(先まで)
            self.assertLess(gap_m(position(a, PLACES[1], t), position(raw, PLACES[1], t)),
                            TOLERANCE_M if t < NOW + 30 * H else 1e9)
        t = NOW + 30 * H
        self.assertLess(gap_m(position(a, PLACES[1], t), position(raw, PLACES[1], t)), TOLERANCE_M)

    def test_new_place_is_marked(self):
        previous, a = publish(None, NOW, places=PLACES[:2])
        previous, b = publish(previous, NOW + H)
        ids = {e["id"]: e["b"] for e in json.loads(b)["places"]}
        self.assertEqual(ids, {"tokyo": NOW, "sydney": NOW, "reykjavik": NOW + H})
        self.assertEqual(position(a, PLACES[0], NOW)["key"], position(b, PLACES[0], NOW)["key"])


class SpeedTest(unittest.TestCase):
    def test_default_speeds_stay_comfortable(self):
        """真上で見て 0.1〜0.6度/秒。無風でも少し流れる。本物に近い範囲はほぼそのまま。"""
        for layer, height_m in (("l", 1500), ("h", 7000)):
            low, high = (math.radians(x) * height_m for x in (0.1, 0.6))
            knots, speeds = wind.KNOTS[layer], reader.CLOUD_SPEEDS[layer]
            for s in range(0, 201):
                v = reader.cloud_speed(knots, speeds, s)
                self.assertTrue(low * 0.98 <= v <= high * 1.001, (layer, s, v))
                if low <= s <= high * 0.65:
                    self.assertLess(abs(v - s), 1.5, (layer, s))

    def test_weights_match_speed(self):
        for layer, knots in wind.KNOTS.items():
            g = [3.0, 1.0, 4.0, 1.0, 5.0]
            for s in range(0, 120, 1):
                w = wind.weights(knots, s)
                self.assertAlmostEqual(sum(w), 1.0)
                self.assertAlmostEqual(sum(a * b for a, b in zip(w, g)), reader.cloud_speed(knots, g, s))

    def test_direction_is_where_the_wind_comes_from(self):
        north, east = wind.flow(0), wind.flow(90)
        self.assertAlmostEqual(north[1], -1)   # 北風は南へ
        self.assertAlmostEqual(east[0], -1)    # 東風は西へ
        fresh = {"tokyo": {k: {t: (10, 270) for t in range(DAY0, DAY0 + 90 * H, STEP)} for k in ("l", "h")}}
        raw = wind.encode(wind.advance(None, PLACES[:1], fresh, DAY0 + 6 * H))
        same = {k: [float(x) for x in v] for k, v in wind.KNOTS.items()}  # 風速のとおりの速さ
        a = position(raw, PLACES[0], DAY0 + 6 * H, same)
        b = position(raw, PLACES[0], DAY0 + 7 * H, same)
        self.assertAlmostEqual(b["l"][0] - a["l"][0], 36.0, places=3)   # 西風 10m/s は東へ 36km/時
        self.assertAlmostEqual(b["l"][1] - a["l"][1], 0.0, places=3)


class PreviousTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        previous, cls.old = publish(None, NOW)
        _, cls.new = publish(previous, NOW + H)

    def choose(self, stored, published):
        return wind.choose_previous(stored, published, lambda m: None)

    def test_first_run_only_when_surely_absent(self):
        absent, error = ("absent", None), ("error", None)
        self.assertEqual(self.choose(absent, absent)[0], "first")
        for a, b in ((error, absent), (absent, error), (error, error),
                     (("found", b"<html>404"), absent), (absent, ("found", b"{}"))):
            self.assertEqual(self.choose(a, b)[0], "broken", (a, b))

    def test_newest_wins(self):
        old, new = ("found", self.old), ("found", self.new)
        for a, b in ((old, new), (new, old), (new, ("error", None)), (("error", None), new),
                     (new, ("found", b"junk")), (("absent", None), new)):
            self.assertEqual(self.choose(a, b)[2], self.new, (a, b))

    def test_reset_beats_old_generation(self):
        _, again = publish(None, NOW + 60)
        self.assertEqual(self.choose(("found", self.new), ("found", again))[2], again)

    def test_broken_files(self):
        def broken(change):
            d = json.loads(self.new)
            change(d)
            with self.assertRaises(bf.Invalid):
                wind.parse(json.dumps(d))

        e = lambda d: d["places"][0]["l"]
        broken(lambda d: d.update(v=2))
        broken(lambda d: d.update(step=3600))
        broken(lambda d: d["knots"]["l"].__setitem__(1, 4))
        broken(lambda d: d.update(t0=d["t0"] + 1))
        broken(lambda d: d.pop("gen"))
        broken(lambda d: d.update(places=[]))
        broken(lambda d: d["places"].append(d["places"][0]))
        broken(lambda d: e(d)["s"].pop())
        broken(lambda d: e(d)["s"].__setitem__(0, 1.5))
        broken(lambda d: e(d)["d"].__setitem__(0, 360))
        broken(lambda d: e(d)["x"].pop())
        broken(lambda d: e(d)["y"].__setitem__(0, None))
        broken(lambda d: d["places"][1].pop("h"))
        for raw in (b"", b"null", b"[1]", self.new[:-5], self.new.replace(b"[0,", b"[NaN,", 1)):
            with self.assertRaises(bf.Invalid, msg=raw[:20]):
                wind.parse(raw)


class BuildWindTest(unittest.TestCase):
    """天気と風を一緒に作る所。"""

    def build(self, now, get=None, gfs_get=None, previous=None, **kw):
        get = get or (lambda url, headers: ok_get(url, headers, now))
        if previous is not None:
            kw.setdefault("weather", ("found", previous.files["weather.json"]))
            kw.setdefault("wind_state", ("found", previous.files["wind.json"]))
        return bf.build(PLACES, now_fn=lambda: now, get=get, gfs_get=gfs_get or FakeGfs(),
                        sleep=lambda s: None, log=lambda m: None, **kw)

    def test_first_and_next(self):
        a = self.build(NOW)
        self.assertEqual((a.status, a.wind, a.wind_places, a.alert), ("publish", "first", 3, False))
        b = self.build(NOW + H, previous=a)
        self.assertEqual((b.wind, b.alert), ("new", False))
        self.assertEqual(json.loads(b.files["wind.json"])["gen"], NOW)

    def test_broken_previous_wind_still_publishes_weather(self):
        a = self.build(NOW)
        for stored, published in ((("error", None), ("absent", None)),
                                  (("found", b"junk"), ("absent", None)),
                                  (("absent", None), ("error", None))):
            out = self.build(NOW + H, wind_state=stored, wind_published=published,
                             weather=("found", a.files["weather.json"]))
            self.assertEqual((out.status, out.wind, out.alert), ("publish", "broken", True))
            self.assertIn("weather.json", out.files)
            self.assertNotIn("wind.json", out.files)

    def test_reset(self):
        a = self.build(NOW)
        b = self.build(NOW + 60, previous=a, reset_wind=True, min_age=2400)
        self.assertEqual((b.status, b.wind), ("publish", "first"))
        self.assertEqual(json.loads(b.files["wind.json"])["gen"], NOW + 60)

    def test_weather_fails_wind_continues(self):
        a = self.build(NOW)
        out = self.build(NOW + H, get=down, previous=a)
        self.assertEqual((out.status, out.wind, out.alert), ("publish", "new", False))
        self.assertEqual(out.files["weather.json"], a.files["weather.json"])

    def test_wind_fails_weather_continues(self):
        a = self.build(NOW)
        out = self.build(NOW + H, gfs_get=down, previous=a)
        self.assertEqual((out.status, out.wind, out.fresh, out.alert), ("publish", "kept", 3, False))
        self.assertEqual(out.files["wind.json"], a.files["wind.json"])
        self.assertNotEqual(out.files["weather.json"], a.files["weather.json"])
        self.assertNotIn(b'"hs"', out.files["weather.json"])   # 読む側は地上の風で代える

    def test_long_outage_goes_to_surface_guess_without_jumps(self):
        cache = {}
        a = self.build(NOW, cache=cache)
        end = cache["windUntil"]
        b, files = a, [(NOW, a.files["wind.json"])]
        for hour in range(1, 61):   # 偽の置き場が 60 時間止まる
            now = NOW + hour * H
            b = self.build(now, gfs_get=down, previous=b, cache=cache)
            self.assertIn(b.wind, ("new", "kept", "approx"), hour)
            self.assertEqual(b.alert, b.wind == "approx", hour)
            files.append((now, b.files["wind.json"]))
            # 近似に変わっても、GFS が届いていた時刻までの点は、前のまま
            doc = json.loads(b.files["wind.json"])
            low = doc["places"][0]["l"]
            for i, value in enumerate(zip(low["s"], low["d"])):
                if doc["t0"] + i * STEP <= end:
                    self.assertEqual(value, (10, 200), (hour, i))
        self.assertEqual((b.wind, cache["windUntil"] <= end + 40 * H), ("approx", True))
        last = json.loads(b.files["wind.json"])["places"][0]["l"]
        self.assertEqual((last["s"][-1], last["d"][-1]), (6, 20))   # 地上 3.44m/s 北風 → 1.8倍、20度右
        for (made, old), (later, new) in zip(files, files[1:]):
            for t in range(later - H, wind.ceil_step(made + PROMISE_SEC), 977):
                self.assertLess(gap_m(position(old, PLACES[0], t), position(new, PLACES[0], t)), TOLERANCE_M)
        # 戻れば GFS に戻り、ここでも飛ばない
        c = self.build(NOW + 61 * H, previous=b, cache=cache)
        self.assertEqual((c.wind, c.alert), ("new", False))
        for t in range(NOW + 60 * H, wind.ceil_step(NOW + 60 * H + PROMISE_SEC), 977):
            self.assertLess(gap_m(position(b.files["wind.json"], PLACES[0], t),
                                  position(c.files["wind.json"], PLACES[0], t)), TOLERANCE_M)

    def test_first_run_without_gfs_uses_surface_guess(self):
        out = self.build(NOW, gfs_get=down)
        self.assertEqual((out.status, out.wind, out.alert), ("publish", "approx", True))
        doc = json.loads(out.files["wind.json"])
        south = doc["places"][1]["l"]   # 南半球は左へ回す
        self.assertEqual((south["s"][-1], south["d"][-1]), (6, 340))

    def test_switching_source_keeps_cloud_positions(self):
        """今公開中の形の wind.json(別の元の値)から続けても、雲が飛ばない。"""
        previous, old = publish(None, NOW - H)
        previous, old = publish(previous, NOW)
        out = self.build(NOW + H, wind_published=("found", old), wind_state=("found", old))
        self.assertEqual((out.wind, json.loads(out.files["wind.json"])["gen"]), ("new", NOW - H))
        new = out.files["wind.json"]
        for p in PLACES:
            for t in range(NOW, wind.ceil_step(NOW + PROMISE_SEC), 600):
                self.assertLess(gap_m(position(old, p, t), position(new, p, t)), TOLERANCE_M)
            self.assertEqual(position(old, p, NOW)["key"], position(new, p, NOW)["key"])

    def test_all_fail_changes_nothing(self):
        a = self.build(NOW)
        out = self.build(NOW + H, get=down, gfs_get=down, previous=a)
        self.assertEqual((out.status, out.files), ("skip", {}))

    def test_first_run_waits_for_enough_places(self):
        def get(url, headers):
            if "lat=35.69" in url:
                return ok_get(url, headers, NOW)
            raise urllib.error.URLError("down")

        out = self.build(NOW, get=get, gfs_get=down)
        self.assertNotIn("wind.json", out.files)

    def test_unusable_result_keeps_previous(self):
        a = self.build(NOW)
        limit, wind.MAX_BYTES = wind.MAX_BYTES, 100
        try:
            out = self.build(NOW + H, previous=a)
        finally:
            wind.MAX_BYTES = limit
        self.assertEqual((out.status, out.wind, out.alert), ("publish", "broken", True))
        self.assertEqual(out.files["wind.json"], a.files["wind.json"])


class SeriesTest(unittest.TestCase):
    def test_direction_from_components(self):
        for u, v, want in ((0, -10, 0), (-10, 0, 90), (0, 10, 180), (10, 0, 270)):
            speed, direction = wind.from_uv(u, v)
            self.assertAlmostEqual(speed, 10)
            self.assertAlmostEqual(direction, want)

    def test_series(self):
        result = wind.series({0: [0, -10, 30, 0], STEP: [0, 10, 0, 30], 3600: [1, 1, 1, 1]})
        self.assertEqual(result, {"l": {0: (10, 0), STEP: (10, 180)}, "h": {0: (30, 270), STEP: (30, 180)}})
        for bad in ({}, {3600: [1, 1, 1, 1]}, {0: [900, 0, 0, 0]}, {0: [float("nan"), 0, 0, 0]}):
            with self.assertRaises(bf.Invalid):
                wind.series(bad)


class AddedPlacesTest(unittest.TestCase):
    def test_appending_places_does_not_move_the_others(self):
        places = bf.load_places(os.path.join(ROOT, "places.json"))
        previous, a = publish(None, NOW, places=places[:360])
        _, without = publish(previous, NOW + H, places=places[:360])
        _, added = publish(previous, NOW + H, places=places)
        without, added_doc = json.loads(without), json.loads(added)
        self.assertEqual(added_doc["places"][:360], without["places"])
        self.assertEqual([e["id"] for e in added_doc["places"][360:]], [p["id"] for p in places[360:]])
        self.assertEqual({e["b"] for e in added_doc["places"][360:]}, {NOW + H})
        doc = json.loads(a)
        for p in (places[0], places[200], places[359]):  # 札幌と、後の方の地点
            for t in (NOW + H, NOW + H + PROMISE_SEC):
                old, new = reader.wind_position(doc, p["lat"], p["lon"], t), position(added, p, t)
                self.assertEqual(old["key"], new["key"])
                self.assertLess(gap_m(old, new), TOLERANCE_M)


class SizeTest(unittest.TestCase):
    def test_all_places(self):
        places = bf.load_places(os.path.join(ROOT, "places.json"))
        fresh = {p["id"]: fake_series(p, NOW) for p in places}
        doc = wind.advance(None, places, fresh, NOW)
        self.assertLess(len(wind.encode(doc)), 200_000)
        for e in doc["places"]:  # 何年も積み上げた後の桁
            for k in ("l", "h"):
                e[k]["x"] = [-123456789.5] * 5
                e[k]["y"] = [123456789.5] * 5
                e[k]["s"] = [88] * len(e[k]["s"])
                e[k]["d"] = [359] * len(e[k]["d"])
        self.assertLess(len(wind.encode(doc)), wind.MAX_BYTES)


class StateTest(unittest.TestCase):
    """専用の枝への保存。手元の裸のリポジトリを相手にする。"""

    def git(self, *args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=30).stdout.decode()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.remote = os.path.join(self.tmp.name, "remote.git")
        self.work = os.path.join(self.tmp.name, "work")
        self.git("init", "-q", "--bare", self.remote, cwd=self.tmp.name)
        self.git("init", "-q", self.work, cwd=self.tmp.name)
        previous, self.old = publish(None, NOW)
        _, self.new = publish(previous, NOW + H)

    def save(self, raw):
        path = os.path.join(self.work, "wind.json")
        with open(path, "wb") as f:
            f.write(raw)
        return state.save(path, self.remote, self.work)

    def load(self):
        return state.load(self.remote, self.work)

    def test_round_trip(self):
        self.assertEqual(self.load(), ("absent", None))
        self.assertEqual(self.save(self.old), "saved")
        self.assertEqual(self.load(), ("found", self.old))
        self.assertEqual(self.save(self.new), "saved")
        self.assertEqual(self.load(), ("found", self.new))
        self.assertEqual(self.git("rev-list", "--count", state.BRANCH, cwd=self.remote).strip(), "1")

    def test_never_goes_back(self):
        self.save(self.new)
        self.assertEqual(self.save(self.old), "older")
        self.assertEqual(self.save(self.new), "older")
        self.assertEqual(self.load(), ("found", self.new))

    def test_broken_file_is_not_saved(self):
        self.save(self.old)
        with self.assertRaises(bf.Invalid):
            self.save(b"{}")
        self.assertEqual(self.load(), ("found", self.old))

    def test_unreachable_is_error_not_absent(self):
        self.assertEqual(state.load(os.path.join(self.tmp.name, "none.git"), self.work), ("error", None))


if __name__ == "__main__":
    unittest.main()
