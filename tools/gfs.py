"""地上と上空の風、地表の視程を NOAA の GFS(米国政府の公有)から取る。

AWS の公開の置き場(NOAA Open Data Dissemination)にある GRIB2 から、.idx を見て
要る項目の所だけを範囲指定で取る。
- 上空: 1度格子の 850hPa(約1.5km)と 400hPa(約7km)の U・V
- 地上: 0.25度格子の 10m の U・V。海の点は風が強く出るので、まわりの4点のうち陸の点だけで寄せる
  (アメダスと METAR の実測に一番近かった)
- 視程: 0.25度格子の地表の VIS(m)。まわりの4点を対数で寄せ、時刻の間も対数で直線にする
GRIB2 の展開は標準ライブラリだけで行う(格子 3.0、値の詰め方 5.0・5.2・5.3)。

1つの周期(6時間ごと)の値は変わらないので、地点の値を置き場(cache)に持ち、
足りない時刻だけを取る。
"""

import calendar
import math
import struct
import time
import urllib.error
import urllib.request

from common import USER_AGENT, Invalid

BASE_URL = "https://noaa-gfs-bdp-pds.s3.amazonaws.com"
CYCLE_SEC = 6 * 3600
STEP_SEC = 3 * 3600
READY_SEC = 3 * 3600 + 1800   # 周期の時刻から、置き場にそろうまでの目安
MAX_CYCLE_AGE_SEC = 30 * 3600
MIN_AHEAD_SEC = 12 * 3600     # 今からこれだけ先まで無ければ、使える物が無いとする
PAST_SEC, AHEAD_SEC = 3 * 3600, 36 * 3600
LEVELS = (850, 400)
WANTED = tuple((name, level) for level in LEVELS for name in ("UGRD", "VGRD"))  # 置き場の並びもこの順
NI, NJ = 360, 181             # 上空に使う 1度格子(経度の数, 緯度の数)
SURFACE_GRID = (1440, 721)    # 地上に使う 0.25度格子
SURFACE_AHEAD_SEC = 24 * 3600  # 地上の風は「今」と予報の枠(f0 の23時間後まで)に使う
SURFACE_DEADLINE_SEC = 90      # 空の置き場から 24時間先まで取って、実測 約35秒
SURFACE_WANTED = (("UGRD", "10 m above ground"), ("VGRD", "10 m above ground"))
LAND_WANTED = ("LAND", "surface")
VISIBILITY_WANTED = ("VIS", "surface")
MAX_VISIBILITY_M = 100_000     # 模型の最大は約24km。これを超える値は、こわれていると見る
VISIBILITY_DEADLINE_SEC = 60
TOTAL_SEC = 180                # 3種類(上空・地上・視程)で分け合う持ち時間。この順に使う
# (分野, 分類, 項目, 面の種類) → 名前
NAMES = {(0, 2, 2, 100): "UGRD", (0, 2, 3, 100): "VGRD", (0, 2, 2, 103): "UGRD", (0, 2, 3, 103): "VGRD",
         (2, 0, 0, 1): "LAND", (0, 19, 0, 1): "VIS"}
DEADLINE_SEC = 90
TIMEOUT_SEC = 20
MAX_IDX_BYTES = 200_000
MAX_RANGE_BYTES = 3_000_000


class NotReady(Exception):
    """その周期のファイルは、まだ(もう)無い。"""


def file_url(cycle, hour, resolution="1p00"):
    when = time.gmtime(cycle)
    return "%s/gfs.%s/%02d/atmos/gfs.t%02dz.pgrb2.%s.f%03d" % (
        BASE_URL, time.strftime("%Y%m%d", when), when.tm_hour, when.tm_hour, resolution, hour)


def http_get(url, limit, byte_range=None):
    headers = {"User-Agent": USER_AGENT}
    if byte_range:
        headers["Range"] = "bytes=%d-%d" % byte_range
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=TIMEOUT_SEC) as res:
        if byte_range and res.status != 206:
            raise Invalid("範囲指定が効きません")
        body = res.read(limit + 1)
    if len(body) > limit:
        raise Invalid("応答が大きすぎます")
    return body


def ranges(index, items=None):
    """.idx の中身 → 要る所の (始め, 終わり) の一覧。隣り合う所はまとめる。"""
    rows = [line.split(":") for line in index.splitlines() if line]
    found, wanted = [], set(items or [(name, "%d mb" % level) for name, level in WANTED])
    for i, row in enumerate(rows):
        if len(row) > 5 and (row[3], row[4]) in wanted:
            if i + 1 >= len(rows):
                raise Invalid(".idx の終わりが分かりません")
            start, end = int(row[1]), int(rows[i + 1][1]) - 1
            wanted.discard((row[3], row[4]))
            if found and found[-1][1] + 1 == start:
                found[-1] = (found[-1][0], end)
            else:
                found.append((start, end))
    if wanted:
        raise Invalid(".idx に要る項目がありません")
    return found


# ---- GRIB2 の展開 ----

def _signed(value, bits):
    """GRIB2 の負の数は、最上位の1ビットが符号。"""
    top = 1 << (bits - 1)
    return -(value - top) if value & top else value


def _unpack(data, pos, width, count):
    """data の pos ビット目から、width ビットの数を count 個。"""
    if not width:
        return [0] * count
    first, last = pos >> 3, (pos + width * count + 7) >> 3
    if last > len(data):
        raise Invalid("GRIB の値が足りません")
    big = int.from_bytes(data[first:last], "big")
    shift = (last - first) * 8 - (pos - first * 8) - width
    mask = (1 << width) - 1
    return [(big >> (shift - width * i)) & mask for i in range(count)]


def _values(drs, data, count):
    """値の詰め方(第5節)と中身(第7節)→ 値の一覧。"""
    template = struct.unpack(">H", drs[9:11])[0]
    reference = struct.unpack(">f", drs[11:15])[0]
    binary = _signed(struct.unpack(">H", drs[15:17])[0], 16)
    decimal = _signed(struct.unpack(">H", drs[17:19])[0], 16)
    bits = drs[19]
    scale, shrink = 2.0 ** binary, 10.0 ** decimal
    if template == 0:
        raw = _unpack(data, 0, bits, count)
    elif template in (2, 3):
        if drs[22] != 0:
            raise Invalid("欠けた値のある詰め方は扱いません")
        groups = struct.unpack(">I", drs[31:35])[0]
        width_reference, width_bits = drs[35], drs[36]
        length_reference = struct.unpack(">I", drs[37:41])[0]
        increment, last_length, length_bits = drs[41], struct.unpack(">I", drs[42:46])[0], drs[46]
        order, octets = (drs[47], drs[48]) if template == 3 else (0, 0)
        if order > 2 or not 0 < groups <= count:
            raise Invalid("詰め方が想定と違います")
        offset, extra = 0, []
        for _ in range(order + 1 if order else 0):
            extra.append(_signed(int.from_bytes(data[offset:offset + octets], "big"), octets * 8))
            offset += octets
        pos = offset * 8

        def block(width):
            nonlocal pos
            values = _unpack(data, pos, width, groups)
            pos = (pos + width * groups + 7) // 8 * 8  # 8ビットの区切りまで進む
            return values

        bases = block(bits)
        widths = [width_reference + w for w in block(width_bits)]
        lengths = [length_reference + n * increment for n in block(length_bits)]
        lengths[-1] = last_length
        if sum(lengths) != count:
            raise Invalid("値の数が合いません")
        raw = []
        for base, width, length in zip(bases, widths, lengths):
            raw.extend([base + v for v in _unpack(data, pos, width, length)])
            pos += width * length
        if order:  # 差分を元へ戻す
            minimum = extra[order]
            raw[:order] = extra[:order]
            if order == 1:
                for i in range(1, count):
                    raw[i] += minimum + raw[i - 1]
            else:
                for i in range(2, count):
                    raw[i] += minimum + 2 * raw[i - 1] - raw[i - 2]
    else:
        raise Invalid("知らない詰め方: 5.%d" % template)
    return [(reference + x * scale) / shrink for x in raw]


def messages(body, size=(NI, NJ)):
    """GRIB2 の並び → ((名前, 高さ), 周期の時刻, 予報の時間, 値)の一覧。

    size は格子の (経度の数, 緯度の数)。高さは上空が hPa、地上の風は 10(m)、陸の区別は 0。
    """
    ni, nj = size
    step = 360_000_000 // ni
    result, start = [], 0
    try:
        while start < len(body):
            if body[start:start + 4] != b"GRIB" or body[start + 7] != 2:
                raise Invalid("GRIB2 ではありません")
            total = struct.unpack(">Q", body[start + 8:start + 16])[0]
            if start + total > len(body) or body[start + total - 4:start + total] != b"7777":
                raise Invalid("GRIB が途中で切れています")
            sections, pos = {}, start + 16
            while pos < start + total - 4:
                length = struct.unpack(">I", body[pos:pos + 4])[0]
                if length < 5 or pos + length > start + total:
                    raise Invalid("GRIB の節の長さが違います")
                sections[body[pos + 4]] = body[pos:pos + length]
                pos += length
            one, grid, product = sections[1], sections[3], sections[4]
            count = struct.unpack(">I", grid[6:10])[0]
            corner = (struct.unpack(">II", grid[30:38]), struct.unpack(">II", grid[46:54]),
                      struct.unpack(">II", grid[63:71]), grid[71])
            if struct.unpack(">H", grid[12:14])[0] != 0 or count != ni * nj \
                    or corner != ((ni, nj), (90_000_000, 0), (step, step), 0):
                raise Invalid("格子が想定と違います")
            surface = product[22]
            name = NAMES.get((body[start + 6], product[9], product[10], surface))
            if name is None or product[17] != 1 or sections[6][5] != 255:
                raise Invalid("項目が想定と違います")
            level = struct.unpack(">I", product[24:28])[0]
            level = level // 100 if surface == 100 else level if surface == 103 else 0
            forecast = struct.unpack(">I", product[18:22])[0]
            year = struct.unpack(">H", one[12:14])[0]
            cycle = calendar.timegm((year, one[14], one[15], one[16], one[17], one[18]))
            result.append(((name, level), cycle, forecast,
                           _values(sections[5], sections[7][5:], count)))
            start += total
    except Invalid:
        raise
    except Exception as e:
        raise Invalid("GRIB が読めません: %s" % type(e).__name__) from e
    return result


def corners(lat, lon, size=(NI, NJ)):
    """格子(北から南、0度から東回り)の、場所を囲む4点の (番号, 重み)。"""
    ni, nj = size
    y = min(max((90.0 - lat) * ni / 360.0, 0.0), nj - 1.0)
    x = (lon % 360.0) * ni / 360.0
    row, column = min(int(y), nj - 2), int(x) % ni
    fy, fx = y - row, x - int(x)
    east = (column + 1) % ni
    return [(row * ni + column, (1 - fy) * (1 - fx)), (row * ni + east, (1 - fy) * fx),
            ((row + 1) * ni + column, fy * (1 - fx)), ((row + 1) * ni + east, fy * fx)]


def weighted(values, points):
    return sum(values[i] * w for i, w in points)


def sample(values, lat, lon):
    """1度格子の値を、場所へ直線で寄せる。"""
    return weighted(values, corners(lat, lon))


def land_points(land, lat, lon):
    """4点のうち陸の点だけの (番号, 重み)。陸が無ければ4点全部。"""
    points = corners(lat, lon, SURFACE_GRID)
    on = [(i, w + 1e-6) for i, w in points if land[i] >= 0.5]
    total = sum(w for _, w in on)
    return [(i, w / total) for i, w in on] if on else points


def _index(url, get):
    try:
        return get(url + ".idx", MAX_IDX_BYTES).decode("ascii")
    except urllib.error.HTTPError as e:
        e.close()
        if e.code in (403, 404):
            raise NotReady from e
        raise


def _fields(url, items, size, cycle, hour, get):
    """(名前, 高さ) → 値。items は .idx の (名前, 高さの字)。"""
    fields = {}
    for start, end in ranges(_index(url, get), items):
        for key, got_cycle, got_hour, values in messages(get(url, MAX_RANGE_BYTES, (start, end)), size):
            if (got_cycle, got_hour) != (cycle, hour):
                raise Invalid("別の時刻の値です")
            fields[key] = values
    return fields


def _checked(uv):
    if not all(math.isfinite(v) and abs(v) <= 200 for v in uv):
        raise Invalid("風の値が範囲外です")
    return [round(v, 2) for v in uv]


def fetch_step(cycle, hour, places, get):
    """上空の1つの時刻ぶん。id → [u850, v850, u400, v400](m/s)。"""
    items = [(name, "%d mb" % level) for name, level in WANTED]
    fields = _fields(file_url(cycle, hour), items, (NI, NJ), cycle, hour, get)
    if any(key not in fields for key in WANTED):
        raise Invalid("要る項目がそろいません")
    return {p["id"]: _checked([sample(fields[key], p["lat"], p["lon"]) for key in WANTED]) for p in places}


def fetch_surface_step(cycle, hour, places, cache, get):
    """地上の1つの時刻ぶん。id → [u, v](m/s)。陸の点の選び方は cache に持ち、初めだけ取る。"""
    land = cache.get("land") or {}
    wanted = list(SURFACE_WANTED)
    known = land.get("places") == _signature(places) and land.get("grid") == list(SURFACE_GRID)
    if not known:
        wanted.append(LAND_WANTED)
    fields = _fields(file_url(cycle, hour, "0p25"), wanted, SURFACE_GRID, cycle, hour, get)
    if any((name, 10) not in fields for name, _ in SURFACE_WANTED) or not (known or ("LAND", 0) in fields):
        raise Invalid("要る項目がそろいません")
    if not known:
        land = cache["land"] = {"places": _signature(places), "grid": list(SURFACE_GRID), "points": {
            p["id"]: land_points(fields["LAND", 0], p["lat"], p["lon"]) for p in places}}
    return {p["id"]: _checked([weighted(fields[name, 10], land["points"][p["id"]])
                               for name, _ in SURFACE_WANTED]) for p in places}


def fetch_visibility_step(cycle, hour, places, get):
    """地表の視程の1つの時刻ぶん。id → [視程 m の自然対数]。時刻の間をそのまま直線で寄せられる形。"""
    fields = _fields(file_url(cycle, hour, "0p25"), [VISIBILITY_WANTED], SURFACE_GRID, cycle, hour, get)
    values = fields.get(("VIS", 0))
    if values is None:
        raise Invalid("要る項目がそろいません")
    result = {}
    for p in places:
        points = corners(p["lat"], p["lon"], SURFACE_GRID)
        if not all(math.isfinite(values[i]) and 0 <= values[i] <= MAX_VISIBILITY_M for i, _ in points):
            raise Invalid("視程の値が範囲外です")
        result[p["id"]] = [round(sum(math.log(max(values[i], 1.0)) * w for i, w in points), 3)]
    return result


def _signature(places):
    return [[p["id"], p["lat"], p["lon"]] for p in places]


class Upper:
    """取れた値。times は時刻 → {id: 数の並び}(上空の風は4つ、地上の風は2つ、視程は対数が1つ)。"""

    def __init__(self, cycle, times):
        self.cycle = cycle
        self.times = times
        self.until = max(times)

    def points(self, pid):
        return {t: by_id[pid] for t, by_id in self.times.items() if pid in by_id}

    def at(self, pid, t):
        """時刻 t の値(前後の時刻から直線で)。前後がそろわなければ None。"""
        before = t - t % STEP_SEC
        a = self.times.get(before, {}).get(pid)
        if t == before:
            return a
        b = self.times.get(before + STEP_SEC, {}).get(pid)
        if a is None or b is None:
            return None
        f = (t - before) / STEP_SEC
        return [x + (y - x) * f for x, y in zip(a, b)]


def _latest(places, cache, name, needed, fetch, now, min_ahead, deadline, log, clock):
    """使える中で新しい周期の風(Upper)。無ければ None。cache[name] を書き換える。

    needed は要る時刻、fetch(周期, 予報の時間) はその時刻の {id: 値}。
    取れない時は、前に取った周期が今から min_ahead 秒より先まで届くなら使う。
    """
    saved = cache.get(name)
    try:
        if saved["places"] != _signature(places) or saved["cycle"] % CYCLE_SEC:
            saved = None
        else:
            saved = {"cycle": saved["cycle"], "places": saved["places"],
                     "steps": {int(h): v for h, v in saved["steps"].items()}}
    except (KeyError, TypeError, ValueError, AttributeError):
        saved = None

    def upper(entry):
        return Upper(entry["cycle"], {entry["cycle"] + h * 3600: v for h, v in entry["steps"].items()})

    newest = (now - READY_SEC) // CYCLE_SEC * CYCLE_SEC
    start = clock()
    for cycle in range(newest, newest - 4 * CYCLE_SEC, -CYCLE_SEC):
        steps = dict(saved["steps"]) if saved and saved["cycle"] == cycle else {}
        missing = [h for h in ((t - cycle) // 3600 for t in needed if t >= cycle) if h not in steps]
        try:
            for hour in reversed(missing):  # 一番先の時刻が無ければ、周期がまだそろっていない
                if clock() - start > deadline:
                    raise Invalid("時間切れです")
                steps[hour] = fetch(cycle, hour)
        except NotReady:
            continue
        except Exception as e:
            log("GFS を取れません: %s: %s" % (type(e).__name__, e))
            break
        entry = {"cycle": cycle, "places": _signature(places), "steps": steps}
        cache[name] = entry
        return upper(entry)

    if saved and saved["steps"] and now - saved["cycle"] <= MAX_CYCLE_AGE_SEC:
        result = upper(saved)
        if result.until >= now + min_ahead:
            log("前に取った GFS の周期を使います")
            return result
    return None


def _until(get, cap, end, clock):
    """cap 秒(と、分け合う持ち時間の終わり end)を過ぎたら、次の要求を出さない get。

    超えるのは、出した後の要求1つぶんだけになる。
    """
    stop = clock() + cap
    if end is not None:
        stop = min(stop, end)

    def limited(*args):
        if clock() >= stop:
            raise Invalid("時間切れです")
        return get(*args)

    return limited


def _times(first, last):
    return range(first // STEP_SEC * STEP_SEC, -(-last // STEP_SEC) * STEP_SEC + 1, STEP_SEC)


def load(places, cache, now, get=http_get, log=print, clock=time.monotonic, end=None):
    """上空の風。"""
    now = int(now)
    get = _until(get, DEADLINE_SEC, end, clock)
    return _latest(places, cache, "gfs", _times(now - PAST_SEC, now + AHEAD_SEC),
                   lambda cycle, hour: fetch_step(cycle, hour, places, get),
                   now, MIN_AHEAD_SEC, DEADLINE_SEC, log, clock)


def load_visibility(places, cache, now, get=http_get, log=print, clock=time.monotonic, end=None):
    """地表の視程。風とは別の置き場なので、こちらが取れなくても風は作れる(逆も同じ)。"""
    now = int(now)
    get = _until(get, VISIBILITY_DEADLINE_SEC, end, clock)
    return _latest(places, cache, "gfsvis", _times(now, now + SURFACE_AHEAD_SEC),
                   lambda cycle, hour: fetch_visibility_step(cycle, hour, places, get),
                   now, 0, VISIBILITY_DEADLINE_SEC, lambda m: log("視程: " + m), clock)


def load_all(places, cache, now_fn, get=http_get, log=print, clock=time.monotonic):
    """(上空の風, 地上の風, 視程)。取れない物は None。合わせて TOTAL_SEC を過ぎたら、次の要求を出さない。"""
    end = clock() + TOTAL_SEC
    return tuple(one(places, cache, now_fn(), get, log, clock, end)
                 for one in (load, load_surface, load_visibility))


def load_surface(places, cache, now, get=http_get, log=print, clock=time.monotonic, end=None):
    """地上の風。"""
    now = int(now)
    get = _until(get, SURFACE_DEADLINE_SEC, end, clock)
    return _latest(places, cache, "gfs10", _times(now, now + SURFACE_AHEAD_SEC),
                   lambda cycle, hour: fetch_surface_step(cycle, hour, places, cache, get),
                   now, 0, SURFACE_DEADLINE_SEC, log, clock)
