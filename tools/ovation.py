"""NOAA SWPC の OVATION(30分ほど先のオーロラの分布の予報)を、輪の帯の形に縮める。

元は経度1度×緯度1度の 65160 点(約0.9MB)。値は 0〜100 で、NOAA の説明では
明るさに比例するとみなした「見える見込み」。
地磁気の経度(地磁気の極を中心にした方位)で切ると、輪がなめらかな1本の帯になるので、
北と南それぞれ 24 の方位ごとに、帯の [中心の磁気緯度, 赤道側の幅, 極側の幅, 強さ] にする。
帯の断面は山の形(ガウス): 中心からの角度 d で 強さ×exp(-ln2×(d/幅)²)。幅は強さが半分になる角度。

地磁気の座標: 北の極は 80.8N 72.8W、南はその反対側。経度 0 は、極から地理の南極へ向かう向きで、
東回りに増える。南半球も同じ経度を使い、緯度は大きさ(正の値)で持つ。
"""

import datetime
import json
import math

from common import Invalid, integer, number, short

POLE_LAT, POLE_LON = 80.8, -72.8
SECTORS = 24
MAX_AGE_SEC = 2 * 3600       # 予報の時刻がこれより前なら使わない(読む側も同じ)。
MAX_AHEAD_SEC = 3 * 3600     # これより先の予報時刻は、時計か中身がおかしい。
MAX_COLAT = 50               # 帯を探すのは、極から 50度(磁気緯度 40度)まで。
MIN_COLAT = 8                # 極のすぐ近くの弱い広がりは、形の当てはめに入れない。
FAINT = 2.0                  # 山の高さがこれ未満の方位は、位置が決まらないので隣からおぎなう。
_HALF = math.log(2.0)


def _vector(lat, lon):
    a, o = math.radians(lat), math.radians(lon)
    return (math.cos(a) * math.cos(o), math.cos(a) * math.sin(o), math.sin(a))


def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


_POLE = _vector(POLE_LAT, POLE_LON)
_Y = _cross((0.0, 0.0, 1.0), _POLE)
_Y = tuple(v / math.sqrt(sum(c * c for c in _Y)) for v in _Y)
_X = _cross(_Y, _POLE)


def magnetic(lat, lon):
    """地理の緯度・経度(度) → 地磁気の緯度・経度(度)。"""
    v = _vector(lat, lon)
    dot = lambda a: sum(p * q for p, q in zip(v, a))
    return (math.degrees(math.asin(max(-1.0, min(1.0, dot(_POLE))))),
            math.degrees(math.atan2(dot(_Y), dot(_X))) % 360.0)


def geographic(hemisphere, colat, mlon):
    """北(1)か南(-1)の磁極からの角度と地磁気の経度 → 地理の緯度・経度(度)。"""
    r, t = math.radians(colat), math.radians(mlon)
    q = [hemisphere * _POLE[i] * math.cos(r) + (_X[i] * math.cos(t) + _Y[i] * math.sin(t)) * math.sin(r)
         for i in range(3)]
    return math.degrees(math.asin(max(-1.0, min(1.0, q[2])))), math.degrees(math.atan2(q[1], q[0]))


# ---- 元のデータ ----

def _time(text, label):
    if not isinstance(text, str):
        raise Invalid(label + " がありません")
    try:
        t = datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise Invalid("%s の形が違います: %r" % (label, text[:40]))
    return int(t.replace(tzinfo=datetime.timezone.utc).timestamp())


def parse_grid(raw):
    """(観測の時刻, 予報の時刻, grid)。grid[緯度+90][経度0〜359] = 強さ。"""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise Invalid("OVATION の形が違います")
    observed = _time(data.get("Observation Time"), "Observation Time")
    forecast = _time(data.get("Forecast Time"), "Forecast Time")
    points = data.get("coordinates")
    if not isinstance(points, list) or len(points) != 360 * 181:
        raise Invalid("OVATION の点の数が違います")
    grid = [[None] * 360 for _ in range(181)]
    for p in points:
        if not isinstance(p, list) or len(p) != 3:
            raise Invalid("OVATION の点の形が違います")
        lon = integer(p[0], 0, 359, "OVATION の経度")
        lat = integer(p[1], -90, 90, "OVATION の緯度")
        if grid[lat + 90][lon] is not None:
            raise Invalid("OVATION の点が重なっています")
        grid[lat + 90][lon] = number(p[2], 0, 100, "OVATION の強さ")
    # 数が合っていて重なりが無いので、ここで全部の点がそろっている
    return observed, forecast, grid


def sample(grid, lat, lon):
    """格子の間をならした値。経度は 359 の次が 0。"""
    lon %= 360.0
    i = int(lon) % 360
    j = max(-90, min(89, int(math.floor(lat))))
    fx, fy = lon - int(lon), lat - j
    low, high = grid[j + 90], grid[j + 91]
    k = (i + 1) % 360
    return ((low[i] * (1 - fx) + low[k] * fx) * (1 - fy) + (high[i] * (1 - fx) + high[k] * fx) * fy)


# ---- 帯に縮める ----

def profile(grid, hemisphere, sector):
    """1つの方位の、極からの角度 0〜MAX_COLAT(1度おき)の強さ。"""
    step = 360.0 / SECTORS
    offsets = [(n - 2.5) * step / 6 for n in range(6)]
    return [sum(sample(grid, *geographic(hemisphere, c, sector * step + o)) for o in offsets) / len(offsets)
            for c in range(MAX_COLAT + 1)]


def fit(values):
    """断面に山の形を当てはめる。(中心の角度, 赤道側の幅, 極側の幅, 強さ)。"""
    xs = range(MIN_COLAT, MAX_COLAT + 1)

    def score(center, equator, pole):
        g = [math.exp(-_HALF * ((x - center) / (equator if x > center else pole)) ** 2) for x in xs]
        height = sum(values[x] * v for x, v in zip(xs, g)) / sum(v * v for v in g)
        return sum((values[x] - height * v) ** 2 for x, v in zip(xs, g)), height

    center = float(max(xs, key=lambda x: values[x]))
    equator = pole = 5.0
    widths = [1 + n * 0.25 for n in range(57)]      # 1〜15度
    for _ in range(4):
        center = min((center + n * 0.25 for n in range(-12, 13)),
                     key=lambda c: score(c, equator, pole)[0])
        center = max(MIN_COLAT, min(MAX_COLAT, center))
        # 中心と左右の幅は互いに打ち消し合うので、端の位置を保ったまま中心だけ動かす事も試す
        move = min((n * 0.25 for n in range(-12, 13)
                    if 1 <= equator - n * 0.25 <= 15 and 1 <= pole + n * 0.25 <= 15),
                   key=lambda m: score(center + m, equator - m, pole + m)[0])
        center, equator, pole = center + move, equator - move, pole + move
        equator = min(widths, key=lambda w: score(center, w, pole)[0])
        pole = min(widths, key=lambda w: score(center, equator, w)[0])
    return center, equator, pole, score(center, equator, pole)[1]


def _fill_faint(bands, faint):
    """強さが弱すぎる方位の位置と幅を、両隣の決まった方位から直線でおぎなう。"""
    known = [k for k in range(SECTORS) if k not in faint]
    for k in faint:
        if not known:
            bands[k][:3] = [23.0, 5.0, 5.0]     # どこも弱い時は、静かな夜のふつうの位置
            continue
        before = min(known, key=lambda n: (k - n) % SECTORS)
        after = min(known, key=lambda n: (n - k) % SECTORS)
        back, ahead = (k - before) % SECTORS, (after - k) % SECTORS
        part = back / (back + ahead) if back + ahead else 0.0
        for i in range(3):
            bands[k][i] = bands[before][i] + (bands[after][i] - bands[before][i]) * part


def reduce_hemisphere(grid, hemisphere):
    """[中心の磁気緯度, 赤道側の幅, 極側の幅, 強さ] を方位の順に並べた、長さ SECTORS×4 の一覧。"""
    bands, faint = [], []
    for k in range(SECTORS):
        values = profile(grid, hemisphere, k)
        peak = max(values[MIN_COLAT:])
        if peak < FAINT:
            faint.append(k)
            bands.append([0.0, 0.0, 0.0, peak])
        else:
            bands.append(list(fit(values)))
    _fill_faint(bands, faint)
    out = []
    for center, equator, pole, height in bands:
        out += [short(90.0 - center), short(equator), short(pole), int(max(0.0, min(100.0, height)) + 0.5)]
    return out


def parse(raw, now):
    """配信に足す形にする。使えなければ Invalid。"""
    observed, forecast, grid = parse_grid(raw)
    if forecast < now - MAX_AGE_SEC or forecast > now + MAX_AHEAD_SEC:
        raise Invalid("OVATION の予報の時刻が古いか先すぎます")
    if observed > forecast + 600 or forecast - observed > MAX_AHEAD_SEC:
        raise Invalid("OVATION の観測と予報の時刻が合いません")
    if not any(v > 0 for row in grid for v in row):
        raise Invalid("OVATION が全部 0 です")
    doc = {"t": forecast, "o": observed,
           "n": reduce_hemisphere(grid, 1), "s": reduce_hemisphere(grid, -1)}
    check(doc)
    return doc


def check(doc):
    if not isinstance(doc, dict):
        raise Invalid("au の形が違います")
    integer(doc.get("t"), 0, 1 << 40, "au t")
    integer(doc.get("o"), 0, 1 << 40, "au o")
    for key in ("n", "s"):
        values = doc.get(key)
        if not isinstance(values, list) or len(values) != SECTORS * 4:
            raise Invalid("au %s の数が違います" % key)
        for i in range(0, len(values), 4):
            number(values[i], 90 - MAX_COLAT, 90 - MIN_COLAT, "au 緯度")
            number(values[i + 1], 0.5, 20, "au 赤道側の幅")
            number(values[i + 2], 0.5, 20, "au 極側の幅")
            number(values[i + 3], 0, 100, "au 強さ")


# ---- 戻す(読む側の見本) ----

def value_at(doc, lat, lon):
    """縮めた物から、地理の緯度・経度の強さを戻す。隣り合う方位の間は直線でつなぐ。"""
    mlat, mlon = magnetic(lat, lon)
    bands = doc["n"] if mlat >= 0 else doc["s"]
    position = mlon / (360.0 / SECTORS)
    k = int(position) % SECTORS
    part = position - int(position)
    j = (k + 1) % SECTORS
    center, equator, pole, height = (bands[k * 4 + i] * (1 - part) + bands[j * 4 + i] * part for i in range(4))
    d = center - abs(mlat)      # 正 = 帯の中心より赤道側
    width = equator if d > 0 else pole
    return height * math.exp(-_HALF * (d / width) ** 2)
