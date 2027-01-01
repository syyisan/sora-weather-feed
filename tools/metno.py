"""MET Norway の Locationforecast 2.0 を、利用の決まりを守って取る。

決まり(https://api.met.no/doc/TermsOfService と Locationforecast の説明)
- 名乗り(common.USER_AGENT)を付ける。緯度経度は小数4桁まで
- 同じ要求は Expires の前に繰り返さない。北欧以外は3時間に1回まで(ここは全地点を3時間にする)
- 次に取る時は、前の Last-Modified を If-Modified-Since にそのまま入れる。gzip を使う
- 429 は混み過ぎ。すぐに止める。全体で毎秒20回まで(ここは毎秒4回まで)

実行をまたいで守るため、応答は置き場(cache)に持つ。
"""

import calendar
import email.utils
import gzip
import http.client
import json
import os
import random
import re
import time
import urllib.parse
import zlib

from common import USER_AGENT, Invalid, number

API_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
MIN_REFETCH_SEC = 3 * 3600   # 同じ地点を取り直すまで(Expires がこれより後なら Expires まで)
CACHE_MAX_SEC = 6 * 3600     # 最後に MET が「これで最新」と答えてから、これより後は使わない
MODEL_MAX_AGE_SEC = 24 * 3600  # 予報の更新がこれより古い応答は使わない
REQUEST_INTERVAL = 0.25      # 毎秒4回まで
TIMEOUT_SEC = 20
DEADLINE_SEC = 330           # これを過ぎたら、残りの地点は問い合わせない(次の回に聞く)
RETRY_WAIT = 5
MAX_FAILURES = 5             # 続けてこの数の地点が失敗したら、今回はやめる
HOLD_429_SEC = 3600          # 429 の後に控える時間(Retry-After が長ければそちら)
HOLD_403_SEC = 6 * 3600      # 403(名乗りの問題など)の後に控える時間
MAX_BODY_BYTES = 1_000_000
MIN_HOURS = 18               # 1時間ごとの予報が、少なくともこれだけ要る
MAX_HOURS = 72
UNITS = {"air_temperature": "celsius", "cloud_area_fraction": "%", "precipitation_amount": "mm",
         "wind_from_direction": "degrees", "wind_speed": "m/s"}

# 置き場の1時間ぶんの並び
T, TEMP, CLOUD, SPEED, FROM, SYMBOL, PRECIP = range(7)


def request_url(place):
    def degrees(v):
        return ("%.4f" % v).rstrip("0").rstrip(".")

    url = "%s?lat=%s&lon=%s" % (API_URL, degrees(place["lat"]), degrees(place["lon"]))
    # MET の地形の標高が大きく違う地点だけ、places.json の alt(m)を渡す(グリーンランド内陸は 0m になる)
    return url + "&altitude=%d" % place["alt"] if "alt" in place else url


def check_user_agent(agent=None, repository=None):
    """写した先が元の持ち主の名乗りのまま動かすのを止める(GitHub Actions の上だけ分かる)。"""
    agent = USER_AGENT if agent is None else agent
    repository = os.environ.get("GITHUB_REPOSITORY", "") if repository is None else repository
    m = re.search(r"github\.com/([\w.-]+)/", agent)
    if repository and m and m.group(1).lower() != repository.split("/")[0].lower():
        raise Invalid("User-Agent が他の人(%s)の物です。tools/common.py の USER_AGENT を自分の物に変えてください"
                      % m.group(1))


class Http:
    """1本の接続を使い回して聞く。つなぎ直しが減り、相手にも自分にも軽い。

    呼ぶと (状態コード, 応答の見出し(小文字の名前), 本文)。通信の失敗は例外。
    """

    def __init__(self):
        self.connection = self.where = None

    def close(self):
        if self.connection:
            self.connection.close()
        self.connection = self.where = None

    def _once(self, url, headers):
        parts = urllib.parse.urlsplit(url)
        where = (parts.scheme, parts.netloc)
        while True:
            reused = self.connection is not None and self.where == where
            if not reused:
                self.close()
                kind = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
                self.connection, self.where = kind(parts.netloc, timeout=TIMEOUT_SEC), where
            try:
                self.connection.request("GET", parts.path + ("?" + parts.query if parts.query else ""),
                                        headers=headers)
                res = self.connection.getresponse()
                body = res.read(MAX_BODY_BYTES + 1)
                if len(body) > MAX_BODY_BYTES:
                    raise Invalid("応答が大きすぎます")
                return res.status, {k.lower(): v for k, v in res.getheaders()}, body
            except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected):
                self.close()
                if not reused:  # 使い回した接続が相手に閉じられていた時だけ、すぐつなぎ直す
                    raise
            except BaseException:
                self.close()
                raise

    def __call__(self, url, headers):
        headers = dict(headers, **{"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
        for _ in range(4):  # 転送に従う(利用の決まり)
            status, found, body = self._once(url, headers)
            if status not in (301, 302, 303, 307, 308) or "location" not in found:
                break
            moved = urllib.parse.urljoin(url, found["location"])
            if url.startswith("https:") and not moved.startswith("https:"):
                raise Invalid("暗号化されない先への転送です")
            url = moved
        else:
            raise Invalid("転送が多すぎます")
        if status == 200 or status == 203:
            if found.get("content-encoding") == "gzip":
                body = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body, MAX_BODY_BYTES + 1)
            if len(body) > MAX_BODY_BYTES:
                raise Invalid("応答が大きすぎます")
            return status, found, body
        return status, found, b""


http_get = Http()


def parse_time(text):
    """"2027-01-01T00:00:00Z" → UTC の秒。"""
    return calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))


def extract(body):
    """応答の形を確かめて、使う物だけの短い記録にする。

    {"updated", "lat", "lon", "alt", "hours": [[時刻, 気温, 雲量, 風速, 風向, 記号, 雨量], …], "rh"}
    rh は hours と同じ並びの相対湿度(%)。1つでも無い・おかしい時は None(地点は捨てない)。
    hours の形は変えない(前の版の道具も、この置き場を読める)。
    """
    try:
        doc = json.loads(body)
        lon, lat = doc["geometry"]["coordinates"][:2]
        alt = (doc["geometry"]["coordinates"][2:] or [None])[0]
        meta = doc["properties"]["meta"]
        for name, unit in UNITS.items():
            if meta["units"][name] != unit:
                raise Invalid("単位が違います: " + name)
        hours, humidity = [], []
        has_humidity = meta["units"].get("relative_humidity") == "%"
        for row in doc["properties"]["timeseries"]:
            t = parse_time(row["time"])
            data = row["data"]
            # 1時間ごとの部分だけを使う(先は6時間ごとになる)
            if "next_1_hours" not in data or (hours and t != hours[-1][T] + 3600):
                break
            now, hour = data["instant"]["details"], data["next_1_hours"]
            symbol = hour["summary"]["symbol_code"]
            if not isinstance(symbol, str):
                raise Invalid("記号が字ではありません")
            hours.append([
                t,
                number(now["air_temperature"], -100, 70, "気温"),
                number(now["cloud_area_fraction"], 0, 100, "雲の量"),
                number(now["wind_speed"], 0, 150, "風速"),
                number(now["wind_from_direction"], 0, 360, "風向"),
                symbol,
                number(hour["details"]["precipitation_amount"], 0, 1000, "雨量"),
            ])
            value = now.get("relative_humidity")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 110:
                humidity.append(min(value, 100))
            else:
                has_humidity = False
            if len(hours) >= MAX_HOURS:
                break
        if len(hours) < MIN_HOURS:
            raise Invalid("1時間ごとの予報が足りません")
        return {"updated": parse_time(meta["updated_at"]),
                "lat": number(lat, -90, 90, "lat"), "lon": number(lon, -180, 180, "lon"),
                "alt": None if alt is None else number(alt, -500, 9000, "標高"),
                "hours": hours, "rh": humidity if has_humidity else None}
    except Invalid:
        raise
    except Exception as e:
        raise Invalid("応答の形が違います: %s" % type(e).__name__) from e


def covers(record, now):
    """今の時刻から先の予報が、まだ足りるか。"""
    return bool(record) and record["hours"][0][T] <= now and record["hours"][-1][T] >= now + (MIN_HOURS - 1) * 3600


def _http_date(headers, name, default):
    try:
        return email.utils.parsedate_to_datetime(headers[name]).timestamp()
    except (KeyError, TypeError, ValueError):
        return default


class Stats:
    def __init__(self):
        self.requests = self.not_modified = self.cached = self.failed = 0
        self.alert = False   # 持ち主に知らせる(429・403・廃止予定)


def fetch_all(places, cache, get=http_get, sleep=time.sleep, now_fn=time.time, log=print,
              jitter=0, clock=time.monotonic):
    """id → 記録。cache は書き換える。取りに行かない・行けない地点は、置き場の記録を使う。"""
    stats = Stats()
    saved = cache.setdefault("places", {})
    hold = cache.get("hold") or {}
    stopped = hold.get("agent") == USER_AGENT and hold.get("until", 0) > now_fn()
    if stopped:
        log("MET に断られた後なので、%d 分は問い合わせません" % ((hold["until"] - now_fn()) // 60 + 1))
        stats.alert = True
    else:
        cache.pop("hold", None)

    result, failures, start = {}, 0, clock()
    for place in places:
        pid, url = place["id"], request_url(place)
        entry = saved.get(pid)
        if not isinstance(entry, dict) or entry.get("url") != url:
            entry = None
        now = now_fn()
        record = entry.get("data") if entry else None
        due = entry is None or now >= max(entry["exp"], entry["chk"] + MIN_REFETCH_SEC)
        if due and not stopped and clock() - start < DEADLINE_SEC:
            headers = {}
            # 湿度を足す前に取った記録は、304 だと湿度が無いままになるので、丸ごと取り直す(間隔は同じ)
            if covers(record, now) and entry.get("lm") and "rh" in record:
                headers["If-Modified-Since"] = entry["lm"]
            if jitter and not stats.requests:
                sleep(random.uniform(0, jitter))  # 毎回同じ時刻に集まらないように
            status, found, body = None, {}, b""
            for attempt in (1, 2):
                sleep(RETRY_WAIT if attempt == 2 else REQUEST_INTERVAL)
                stats.requests += 1
                try:
                    status, found, body = get(url, headers)
                except (OSError, ValueError, zlib.error, http.client.HTTPException) as e:
                    status = None
                    log("%s: 取得に失敗: %s" % (pid, type(e).__name__))
                if status is not None and status < 500:
                    break
            now = now_fn()
            if status in (429, 403):
                wait = HOLD_429_SEC if status == 429 else HOLD_403_SEC
                try:
                    wait = max(wait, min(int(found.get("retry-after", 0)), 86400))
                except ValueError:
                    pass
                cache["hold"] = {"until": now + wait, "agent": USER_AGENT}
                stopped = stats.alert = True
                stats.failed += 1
                log("MET が %d を返したので、問い合わせを止めます" % status)
            elif status is None or status >= 500:
                stats.failed += 1
                failures += 1
                if failures >= MAX_FAILURES:
                    stopped = True
                    log("失敗が続くので、今回は残りを問い合わせません")
            else:
                failures = 0
                answered = {"url": url, "chk": now, "exp": _http_date(found, "expires", now),
                            "lm": entry.get("lm") if entry else None,
                            "ok": entry.get("ok", 0) if entry else 0, "data": record}
                if status == 304 and headers:
                    stats.not_modified += 1
                    answered["ok"] = now
                elif status in (200, 203):
                    if status == 203:  # 廃止予定か試験中の版
                        stats.alert = True
                        log("MET が 203 を返しました(使っている版が廃止予定)。説明を確かめてください")
                    try:
                        answered["data"] = extract(body)
                        answered["ok"] = now
                        answered["lm"] = found.get("last-modified")
                    except Invalid as e:
                        stats.failed += 1
                        log("%s を飛ばします: %s" % (pid, e))
                else:
                    stats.failed += 1
                    log("%s: HTTP %s" % (pid, status))
                saved[pid] = entry = answered
                record = entry["data"]
        elif not due:
            stats.cached += 1
        if record and now - entry.get("ok", 0) < CACHE_MAX_SEC \
                and now - record["updated"] < MODEL_MAX_AGE_SEC:
            result[pid] = record
    return result, stats


def load_cache(path):
    """置き場を読む。無い・こわれている時は空。"""
    try:
        with gzip.open(path, "rb") as f:
            cache = json.loads(f.read(20_000_000))
        if cache.get("v") != 1:
            return {"v": 1}
        places = cache.get("places", {})
        for pid in list(places):
            e = places[pid]
            try:
                number(e["chk"], 0, 1 << 40, "chk")
                number(e["exp"], 0, 1 << 40, "exp")
                number(e.get("ok", 0), 0, 1 << 40, "ok")
                if e["data"] is not None:
                    number(e["data"]["updated"], 0, 1 << 40, "updated")
                    if not e["data"]["hours"] or any(len(r) != 7 for r in e["data"]["hours"]):
                        raise Invalid("記録の形が違います")
            except Exception:
                del places[pid]
        return cache
    except Exception:
        return {"v": 1}


def save_cache(path, cache):
    cache["v"] = 1
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with gzip.open(path + ".tmp", "wb") as f:
        f.write(json.dumps(cache, separators=(",", ":")).encode("ascii"))
    os.replace(path + ".tmp", path)
