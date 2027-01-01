"""OVATION を縮める所の検査。python3 -m unittest discover -s tests"""

import datetime
import json
import math
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import build_feed as bf  # noqa: E402
import ovation  # noqa: E402
from common import Invalid  # noqa: E402
from test_feed import NOW, build, feed_of  # noqa: E402


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ring(mlon, hemisphere):
    """検査用の輪: (中心の磁気緯度, 赤道側の幅, 極側の幅, 強さ)。夜の側で低い緯度・太く強い。"""
    night = math.cos(math.radians(mlon - (0 if hemisphere > 0 else 90)))
    return 69 - 4 * night, 5 + night, 4, 30 + 15 * night


def grid_points(shape=ring):
    points = []
    for lon in range(360):
        for lat in range(-90, 91):
            mlat, mlon = ovation.magnetic(lat, lon)
            center, equator, pole, height = shape(mlon, 1 if mlat >= 0 else -1)
            d = center - abs(mlat)
            value = height * math.exp(-math.log(2) * (d / (equator if d > 0 else pole)) ** 2)
            points.append([lon, lat, int(value + 0.5)])
    return points


POINTS = grid_points()


def raw(points=None, observed=NOW - 600, forecast=NOW + 1800, **extra):
    doc = {"Observation Time": iso(observed), "Forecast Time": iso(forecast),
           "coordinates": POINTS if points is None else points}
    doc.update(extra)
    return json.dumps(doc).encode()


class ReduceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc = ovation.parse(raw(), NOW)

    def test_shape_in_every_direction_including_the_seam(self):
        for key, hemisphere in (("n", 1), ("s", -1)):
            values = self.doc[key]
            self.assertEqual(len(values), ovation.SECTORS * 4)
            for k in range(ovation.SECTORS):     # 0 と 23 が地磁気の経度の継ぎ目の両側
                center, equator, pole, height = ring(k * 15, hemisphere)
                got = values[k * 4:k * 4 + 4]
                self.assertAlmostEqual(got[0], center, delta=0.6, msg=(key, k, got))
                self.assertAlmostEqual(got[1], equator, delta=0.8, msg=(key, k, got))
                self.assertAlmostEqual(got[2], pole, delta=0.8, msg=(key, k, got))
                self.assertAlmostEqual(got[3], height, delta=1.6, msg=(key, k, got))

    def test_restored_values_match_the_map(self):
        worst = 0
        for lon, lat, value in POINTS[::97]:
            worst = max(worst, abs(ovation.value_at(self.doc, lat, lon) - value))
        self.assertLess(worst, 4.0)

    def test_geographic_seam(self):
        for lat in (-70, -60, 60, 70):
            self.assertAlmostEqual(ovation.value_at(self.doc, lat, 359.999),
                                   ovation.value_at(self.doc, lat, 0.0), delta=0.05)

    def test_coordinates_round_trip(self):
        for hemisphere in (1, -1):
            for colat in (5, 23, 45):
                for mlon in (0, 1, 180, 359):
                    mlat, back = ovation.magnetic(*ovation.geographic(hemisphere, colat, mlon))
                    self.assertAlmostEqual(mlat, hemisphere * (90 - colat), places=6)
                    self.assertAlmostEqual((back - mlon + 180) % 360 - 180, 0, places=6)

    def test_small(self):
        self.assertLess(len(json.dumps(self.doc, separators=(",", ":"))), 2048)

    def test_quiet_directions_are_filled_from_neighbours(self):
        def half(mlon, hemisphere):
            center, equator, pole, height = ring(mlon, hemisphere)
            return center, equator, pole, (height if mlon < 90 or mlon > 270 else 0)

        doc = ovation.parse(raw(grid_points(half)), NOW)
        for k in (10, 12, 14):           # 150〜210度は何も無い
            self.assertLessEqual(doc["n"][k * 4 + 3], 2)
            self.assertTrue(60 <= doc["n"][k * 4] <= 75, doc["n"][k * 4])


class BrokenTest(unittest.TestCase):
    def bad(self, data, now=NOW):
        with self.assertRaises((Invalid, ValueError)):
            ovation.parse(data, now)

    def test_broken(self):
        self.bad(b"<html>error</html>")
        self.bad(raw()[:5000])
        self.bad(b"[1,2,3]")
        self.bad(json.dumps({"coordinates": POINTS}).encode())
        self.bad(raw([[0, 0, 1]]))
        self.bad(raw(points=POINTS[:-1] + [[0, 0]]))

    def test_missing_direction(self):
        self.bad(raw([p for p in POINTS if p[0] != 137]))
        self.bad(raw([p for p in POINTS if p[0] != 137] + [p for p in POINTS if p[0] == 136]))  # 重なり

    def test_out_of_range(self):
        for value in (-1, 101, None, "5", True, float("nan")):
            self.bad(raw([POINTS[0][:2] + [value]] + POINTS[1:]))
        self.bad(raw([[360, 0, 1]] + POINTS[1:]))
        self.bad(raw([[0, 91, 1]] + POINTS[1:]))

    def test_all_zero(self):
        self.bad(raw([[p[0], p[1], 0] for p in POINTS]))

    def test_old_or_strange_times(self):
        self.bad(raw(observed=NOW - 4 * 3600, forecast=NOW - 2 * 3600 - 60))
        self.bad(raw(observed=NOW + 3 * 3600, forecast=NOW + 4 * 3600))
        self.bad(raw(observed=NOW + 1800, forecast=NOW))
        self.bad(raw(**{"Forecast Time": "soon"}))


class FeedTest(unittest.TestCase):
    def test_added_to_weather(self):
        out = build(ovation_get=lambda url, limit: raw())
        feed = feed_of(out)
        self.assertEqual(feed["au"]["t"], NOW + 1800)
        without = len(build().files["weather.json"])
        self.assertLess(len(out.files["weather.json"]) - without, 2048)

    def test_weather_continues_without_it(self):
        def down(url, limit):
            raise OSError("down")

        for get in (down, lambda url, limit: b"{}", lambda url, limit: raw(forecast=NOW - 9000, observed=NOW - 9600)):
            out = build(ovation_get=get)
            self.assertEqual(out.status, "publish")
            self.assertNotIn("au", feed_of(out))

    def test_previous_value_is_not_carried(self):
        before = build(ovation_get=lambda url, limit: raw()).files["weather.json"]

        def down(url, limit):
            raise OSError("down")

        out = build(previous=before, ovation_get=down)
        self.assertNotIn("au", feed_of(out))
        self.assertEqual(len(feed_of(out)["places"]), 3)


class Slow:
    """少しずつ送り続ける相手。"""

    def __init__(self, chunks):
        self.chunks = list(chunks)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read1(self, n):
        return self.chunks.pop(0) if self.chunks else b""


class LimitTest(unittest.TestCase):
    def get(self, chunks, limit=100, step=0.0):
        t = [0.0]

        def clock():
            t[0] += step
            return t[0]

        return bf.http_get_within("https://x", limit, seconds=60, clock=clock,
                                  opener=lambda req, timeout: Slow(chunks))

    def test_reads_all(self):
        self.assertEqual(self.get([b"ab", b"cd"]), b"abcd")

    def test_too_big(self):
        with self.assertRaises(Invalid):
            self.get([b"x" * 60, b"x" * 60])

    def test_too_slow(self):
        with self.assertRaises(Invalid):
            self.get([b"x"] * 50, step=10.0)


if __name__ == "__main__":
    unittest.main()
