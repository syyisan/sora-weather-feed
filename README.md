# sora-weather-feed

世界の362地点の天気と風を1時間ごとにまとめ、GitHub Pages で2つの JSON として配る見本です。`weather.json`(天気、約220KB、圧縮で約48KB)と `wind.json`(雲を流すための風、約130〜200KB、圧縮で約40KB)。VRChat ワールドの String Loading で読める大きさです。Python の標準ライブラリと GitHub 公式の Actions だけで動きます。

地点は、陸の面積の約91%(南極を除くと約95%)がどれかの地点から 500km 以内になるように置いています。残るのは主に南極の内陸と、遠い島や細い半島です。

天気は **[MET Norway](https://api.met.no/) の Locationforecast 2.0**(CC BY 4.0)、上空の風と視程(霧の濃さ)は **NOAA の GFS**(米国政府の公有)、地上10mの風は GFS と MET の平均です。どちらも商用でも使えます(条件は下の「決まり」)。

## 使い方

**写して自分で動かす人は、最初に必ず 1 と 2 をしてください。**

1. MET Norway の[利用の決まり](https://api.met.no/doc/TermsOfService)を読んで、了承する。責任を持つ人が自分で読む事が求められています(AI の道具にコードを書かせた場合も同じ)
2. **`tools/common.py` の `USER_AGENT` の1行を、自分の物に変える**(`アプリ名/版 github.com/あなたの名前/リポジトリ名` など、連絡先が分かる物)。そのまま動かしてはいけません。MET Norway は他人の名乗りや架空の名乗りを永久に遮断します。GitHub の上では、`github.com/<持ち主>/…` の持ち主がリポジトリの持ち主と違うと、問い合わせずに失敗します
3. このリポジトリを自分の **公開** リポジトリへ写す
4. Settings → Pages → Build and deployment → Source を **GitHub Actions** にする
5. Actions タブ → publish → **Run workflow**
6. `https://<ユーザー名>.github.io/<リポジトリ名>/weather.json` を開いて確かめる

設定は `tools/common.py` の `USER_AGENT` だけです。地点は `places.json` を書き換えます(`id` は英小文字・数字・`_`。`alt` は無くてよい標高(m)で、MET の地形の標高が大きく違う所だけに書きます)。

## 風の積み上げ(wind.json)

風で流れた距離を、配信の側で積み上げ続けます。全員が同じ値を読むので雲の位置がそろい、今から約3時間先までは前の配信から変えないので、配信を読み替えても飛びません。

- 続きの元は、公開中の `wind.json` と、専用の枝 **`wind-state`**(Actions が毎回1コミットに置き換える)の新しい方です。**この枝は消さないでください**
- 前の物が読めない時は作りません(0 から積み直しません)。天気はそのまま配り、実行は失敗(赤)になります
- こわれて直らない時だけ、Actions → publish → Run workflow で **reset_wind** を入れて作り直します。雲の位置が1回変わります
- 地点の id を変えると、その地点は新しく積み始めます
- 風は GFS(1度の格子、3時間ごと)です。取れない時は、前に取った周期 → 前の `wind.json` の予報のまま → それも残り12時間を切ったら**地上の風からの粗い近似**(低い雲は地上の1.8倍で20度、高い雲は3.5倍で40度回す。北半球は右回り、南半球は左回り)の順に代えます。近似になった実行は失敗(赤)の知らせが出ます。どの場合も、約3時間先までは前の配信から変えません

## 決まり

**出典の表記**(データを表示する場所の近くに出してください。`weather.json` の `src` に同じ内容の英文が入っています)

- `Data from MET Norway`、[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) とそのリンク、**天気を9種類に変えた**事(値は1時間ごとの予報から今の時刻へ寄せています)
- 風(`ws` `wd` `ls` `ld` `hs` `hd` と `wind.json`)は `NOAA GFS`(公有。格子から地点へ寄せ、`wind.json` は積み上げています)
- 霧の濃さ(`gs`)は `NOAA GFS` の視程と、MET の記号・湿度・降水から作っています
- MET Norway や NOAA が、この配信や利用先を認めているように見せないでください。`Yr` の名前やロゴは使えません

**MET Norway への問い合わせ**(`tools/metno.py`。決まりが変わっていないか、時々読み直してください)

- 名乗り(User-Agent)を付け、緯度経度は小数4桁まで、gzip、転送に従います
- 同じ地点は **3時間に1回まで**(北欧以外の決まりに全地点を合わせています。`Expires` がもっと後ならそこまで)。次は `If-Modified-Since` を付けます。実行をまたいで守るため、応答を `actions/cache` に持ちます
- 1件ずつ順に、毎秒4回まで(全体の上限は、写した物全部ではなく名乗りごとに毎秒20回)
- 1時間ごとに動かすと、362地点で1日約2,900回まで(置き場が無い実行は362回、前の取得から3時間たつまでは0回)。1回の実行で問い合わせるのは330秒までで、残った地点は次の回に聞きます。定期実行は、問い合わせの前に0〜90秒の間を置きます
- 429 が返ったら止めて1時間(403 は6時間)控えます。5xx と通信の失敗は1回だけやり直し、5地点続いたらその回はやめます。203(廃止予定)は知らせます
- 取れない地点は、置き場の予報(最後に確かめてから6時間まで)、その後は前に配った値(6時間まで)を使います

**NOAA GFS**: AWS の[公開の置き場](https://registry.opendata.aws/noaa-gfs-bdp-pds/)から、要る項目の所だけを範囲指定で取ります。鍵は要りません。

- 上空の風: 1度の格子の 850hPa と 400hPa。新しい周期(6時間ごと)の時に約45回・約5MB
- 地上の風: 0.25度の格子の 10m。今から24時間先まで取り、新しい周期の時に約21回・約20MB。まわりの4点のうち**陸の点だけ**で地点へ寄せます(4点とも海なら4点全部)
- 視程: 0.25度の格子の地表の値。今から24時間先まで取り、新しい周期の時に約19回・約7MB。風とは別に取るので、どちらかが取れなくても、もう片方は配ります
- 上空の風・地上の風・視程は、合わせて180秒の持ち時間をこの順に使います(それぞれの上限は90・90・60秒)。過ぎたら次の要求は出さず、前に取った周期を使います
- それ以外の回は、どれも0〜3回

**地上の風の出し方**: 速さは、GFS の 10m 風(陸の点)と、MET の風×0.7 の平均です。向きは GFS です。MET の風は、この地点の一覧では実測より強く出ました(特に日本の海沿い)。アメダス・METAR と比べて、この平均が一番近くなりました。GFS の地上の風が取れない時は、MET の風×0.7 だけを使います。

**GitHub**

- 1回の実行は、MET に聞く時で3〜5分ほど(上限18分)。配れない時は前の配信が残ります
- 定期実行は遅れたり抜けたりします。公開リポジトリは60日動きが無いと止まります。止まった時は Actions タブで **Enable workflow** を押してください
- 独自ドメインへ転送される Pages は、VRChat の信頼済み URL(`*.github.io`)から外れます

## 天候の対応

MET の `symbol_code`(末尾の `_day` `_night` `_polartwilight` は区別しません)を9種類にします。

| `w` | 天候 | MET の記号 |
|---|---|---|
| 1 | 晴れ | `clearsky` `fair` |
| 2 | 晴れ時々曇り | `partlycloudy` |
| 3 | 曇り | `cloudy` |
| 4 | 霧 | `fog` |
| 5 | しとしと雨 | `…rain…`(雷の無い物)で、1時間に 7.6mm 未満 |
| 6 | 大雨 | `…rain…`(雷の無い物)で、1時間に 7.6mm 以上 |
| 7 | 雷雨 | 名前に `andthunder` が付く物すべて(霙・雪の雷も) |
| 8 | 霙 | `…sleet…`(雷の無い物) |
| 9 | 雪 | `…snow…`(雷の無い物) |
| 0 | 不明 | 一覧に無い記号(「今」がこれの地点は、今回の値を使いません) |

雨の強さは記号の `light` `heavy` ではなく量で分けます。MET の `heavyrain` は 1mm/時ほどから付くので、そのまま「大雨」にすると意味が変わるためです。記号の一覧は [weathericons](https://github.com/metno/weathericons/blob/main/weather/legend.csv) です。

## 値の意味

- `made` 配信を作った時刻、`t` その地点の値の時刻(どれも UTC の秒)。`t` は作った時刻を15分に切り下げた時刻で、気温・雲は MET の前後の1時間の予報から、風は GFS の前後の3時間ごとの値から寄せ、天候と降水はその1時間の予報です
- `w` 天候: 0=不明 1=晴れ 2=晴れ時々曇り 3=曇り 4=霧 5=しとしと雨 6=大雨 7=雷雨 8=霙 9=雪
- `c` 雲の量(%)、`p` 降水の強さ(mm/時)、`tc` 気温(℃)
- `ws` `wd` 地上10mの風の速さ(m/s)と向き、`ls` `ld` 上空約1.5km、`hs` `hd` 上空約7km
- **風向は「吹いてくる方角」**(0=北、90=東)。物が流れる向きはその反対です
- `kp`(無い事があります): 地磁気の Kp 指数。`t0` 最初の枠の時刻、`step` 3時間、`k` 24個(1日前から2日先。-1 は値なし)。[NOAA SWPC](https://www.swpc.noaa.gov/) の実測と予報(公有)。オーロラの見え方に使います
- `au`(無い事があります): [NOAA SWPC](https://www.swpc.noaa.gov/products/aurora-30-minute-forecast) の OVATION(30〜90分ほど先のオーロラの分布の予報、公有)を縮めた物。元の 65160 点を、北 `n` と南 `s` のそれぞれ地磁気の経度 24 区切り(15度おき、0 は地磁気の極から地理の南極へ向かう向き、東回り)の帯にしています。1区切りは4つの数の並びで、帯の中心の磁気緯度(南も正の値)、赤道側の幅、極側の幅(度。強さが半分になる所まで)、強さ(0〜100。NOAA の「見える見込み」と同じ目盛り)。断面は 強さ×exp(-ln2×(中心からの角度/幅)²)。`t` 予報の時刻、`o` 観測の時刻。地磁気の北極は 80.8N 72.8W。取れない・形がおかしい・予報の時刻が2時間より古い時は出しません(前の値は引き継ぎません)。戻し方の見本は `tools/ovation.py` の `value_at`
- `f0` 予報の最初の時刻。`fw`(天候) `fc`(気温) `fp`(降水の強さ、mm/時)は `f0` から1時間おきに16個。`fp` は雪も水にした量(予報の枠で雪と大雪を分けるため。無い地点もある)
- 次の欄は後で足した物です。今の欄の意味と長さは変えていません。番号は `w` と同じです
  - `fw2` `fc2` 予報の続き8個。`fw2[0]` は `f0` の16時間後から。`fp2` は降水の強さで、`fw2` に雪(9)があるか、降る時間がある時だけ。読む側は `fw` の後ろにつなげます
  - `pw` `pc` 過ぎた時に配った「今」の天候と気温(整数)の4個。`t` を含む時(UTC)が `pw[3]`、その1時間前が `pw[2]` …。予報ではありません。1つの時に2回配った時は初めの値です。配れなかった時・足したばかりの地点は `pw` が 0、`pc` が null。`pp` はその降水の強さで、`pw` に雪(9)があるか、降った枠がある時だけ
  - 過ぎた枠の出し方(見本は `tools/reader.py` の `timeline`): その土地の時計の区切り T について、T を含む時の値。まだ無ければ1時間前の値。どちらも無ければ出しません
- `rh` 地上2mの相対湿度(%)、`rh3` 予報の湿度を3時間おきに4個(`rh3[k]` は `f0 + k*3時間`。`fc[3k]` と同じ時刻)。後で足した欄で、無い事があります。MET の値をそのまま整数にした物で、氷点下でも水に対する値と見ています(MET の説明には書かれていません)
- `xs` 雲量・降る物・雷。**1時間1字**で 29字(`[0..3]` = 過ぎた4時間で `pw` と同じ枠、`[4]` = 今、`[5..28]` = `fw` に `fw2` を続けた物。予報の続きが無い時は21字)。後で足した欄で、無い事があります
  - 読み方: `n = 字の番号; if n > 92: n -= 1; v = n - 35`。`雲量 = v % 11`(0〜10 の10分量)、`q = v // 11`、`降る物 = q % 4`(0なし 1雨 2霙 3雪)、`雷 = q // 4`。JSON で逃がす `\` は使いません
  - `!` はその枠の値が無い印(足す前の配信から引き継いだ過ぎた枠・知らない記号)。`pw` `w` `fw` から作ってください。`xs` が無い地点も同じです
  - `xs` がある地点では、量の欄(`p` `fp` `fp2` `pp`)が無ければ 0 です
- `gs` 霧の濃さ。`xs` と同じ枠の字で `0`〜`8`。**全部 0 の地点には欄がありません**(欄が無く、天候が霧(4)の枠は 4)
  - 段: 0=なし(視程10km以上) 1=5〜10km 2=2〜5km 3=1〜2km 4=500m〜1km 5=200〜500m 6=100〜200m 7=50〜100m 8=50m未満
  - MET の記号が霧なら 4 以上。霧でなくても、雨や雪が 0.1mm/時 未満で湿度 90% 以上なら視程の段。ほかは 0(雨や雪で見えない分と、乾いた煙霧は入れません)。GFS は約25kmの格子なので、谷や川の小さな霧は出ません
- `xs` と `gs` の読み方の見本は `tools/reader.py` の `sky` `fog`
- `fcc` 予報の雲の量(%、整数)。`f0` から1時間おきの**3個**(`fcc[i]` は時刻 `f0 + i*3600` の値)。後で足した欄で、無い事があります。その先の雲の量は `xs` の10分量
- `fwind` 予報の地上の風。1時間おきに24個(`fwind[i]` は `f0 + i*3600`。`fw` に `fw2` を続けた物と同じ並び。予報の続きが無い時は16個)。`pwind` 過ぎた時に配った「今」の風4個(`pw` と同じ並び。無い枠は null)。後で足した欄で、無い事があります
  - 値は **速さ(m/s の整数、99まで)×16 + 16方位**。`v // 16` が速さ、`v % 16` が向き(0=北、4=東、8=南、12=西。`wd` と同じ**吹いて来る方角**で、×22.5 が度)
  - **0 は無風**(0.5m/s 未満)で、向きはありません
  - 出し方は今の `ws` `wd` と同じ(GFS と MET の平均)。見本は `tools/reader.py` の `forecast_wind` `past_wind`
- 上空の風は無い事があります(高い土地の `ls` `ld`、GFS が取れない時の4つ。読む側は下の高さの風で代えます)。項目は今後も足す事があるので、**知らない項目は無視**してください。意味が変わる時だけ `v` を上げます

`wind.json`
- `gen` 積み上げの世代、`t0` 最初の点の時刻、`step` 点の間隔(3時間)、`knots` 風速の区切り(m/s)
- 地点ごとに `b`(積み始め)と、`l`(約1.5km)・`h`(約7km)。`s` 風速(m/s)、`d` 吹いてくる方角(点ごと)、`x` `y` 区切りごとの積み上げ(秒、東と北)
- 雲の速さは読む側が `knots` ごとの値で決めます。位置の式の見本は `tools/reader.py`

検査: `python3 -m unittest discover -s tests`

---

# sora-weather-feed (English)

A sample that publishes the weather and winds of 362 places as two small JSON files on GitHub Pages, updated hourly: `weather.json` (about 220 KB, 48 KB compressed) and `wind.json` (130–200 KB, 40 KB compressed; accumulated wind travel for moving clouds). About 91% of the land area (95% without Antarctica) is within 500 km of a place. Small enough for VRChat String Loading. Python standard library and official GitHub Actions only.

Weather comes from **[MET Norway](https://api.met.no/) Locationforecast 2.0** (CC BY 4.0), upper winds and visibility from **NOAA GFS** (US public domain). Both allow commercial use under the terms below.

**Setup — if you copy this repository, do the first two steps before anything else:**

1. Read and accept the [MET Norway Terms of Service](https://api.met.no/doc/TermsOfService). A human with authority has to do this (also when an AI tool wrote your code).
2. **Change the `USER_AGENT` line in `tools/common.py` to your own** (app/version plus a URL or address where you can be reached). Do not run it unchanged: MET Norway permanently bans impersonated or fake identification. On GitHub, a `github.com/<owner>/…` that does not match the repository owner makes the run fail without sending any request.
3. Copy into your own public repository → Settings → Pages → Source: **GitHub Actions** → Actions → publish → **Run workflow** → open `https://<user>.github.io/<repo>/weather.json`.

That one line is the only setting. Edit `places.json` to change places (`alt`, metres, is optional and only given where MET's terrain height is badly wrong).

**Terms and credit:** show `Data from MET Norway` with a link to [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), say the data is converted to 9 weather types (and interpolated to the current time), and credit `NOAA GFS` for winds and fog. `src` in `weather.json` carries this text. Do not imply endorsement by MET Norway or NOAA, and do not use the name or logo of Yr.

**Requests** (`tools/metno.py`): identified User-Agent, at most 4 decimals, gzip, redirects; each place at most **once per 3 hours** (and never before `Expires`), then with `If-Modified-Since`; responses are kept between runs with `actions/cache`. Sequential, at most 4 per second. Hourly runs make at most about 2,900 MET requests a day for 362 places (the limit is 20 per second per application, across all installations). One run asks for at most 330 s; the rest are asked in the next run. 429 stops all requests for 1 hour (403: 6 hours); 5xx and network errors are retried once, and 5 failing places in a row end the run. If a place cannot be fetched, the saved forecast (up to 6 h after MET last confirmed it) and then the previously published value (up to 6 h) are used. GFS is read from the [public AWS bucket](https://registry.opendata.aws/noaa-gfs-bdp-pds/) with range requests: upper winds from the 1° grid (about 45 requests, 5 MB per new 6-hourly cycle) and 10 m winds from the 0.25° grid using land points only (up to 24 h ahead, about 21 requests, 20 MB); 0–3 requests otherwise. Surface wind speed is the mean of the GFS 10 m land-point wind and MET's wind times 0.7 (MET read stronger than station observations, especially on Japanese coasts); direction is GFS. Without GFS, MET times 0.7 is used alone. Visibility is read from the same 0.25° files (up to 24 h ahead, about 19 requests, 7 MB per cycle), separately from the winds. The three GFS downloads (upper, surface, visibility, in this order) share 180 s (caps 90, 90 and 60 s); after that no further request is made and the last fetched cycle is used. A run that asks MET takes about 3–5 minutes (limit 18). Scheduled runs can be late or dropped, and stop after 60 days without repository activity (press **Enable workflow**).

**Weather types:** `clearsky`/`fair` → 1; `partlycloudy` → 2; `cloudy` → 3; `fog` → 4; any `…rain…` → 5, or 6 from 7.6 mm/h (MET's `heavyrain` starts around 1 mm/h, so the symbol's light/heavy is ignored); anything with `andthunder` → 7; other `…sleet…` → 8; other `…snow…` → 9; unknown symbols → 0.

**When GFS is unavailable:** the last fetched cycle is used, then the forecast already in `wind.json`; when less than 12 hours of it remain, `wind.json` continues from a rough estimate based on 10 m winds (and the run is marked failed). `weather.json` then omits `ls`/`ld`/`hs`/`hd`.

**Values:** times are Unix seconds (UTC). `w`: 0 unknown, 1 sunny, 2 partly cloudy, 3 cloudy, 4 fog, 5 light rain, 6 heavy rain, 7 thunderstorm, 8 sleet, 9 snow. `c` cloud %, `p` mm/h, `tc` °C. Wind in m/s: `ws`/`wd` 10 m, `ls`/`ld` ~1.5 km, `hs`/`hd` ~7 km (upper winds may be missing). **Wind direction is where the wind comes from** (0 = north, 90 = east). `kp` (optional): geomagnetic Kp index from NOAA SWPC (public domain), `t0`, `step` 3 h, `k` 24 values from 1 day back to 2 days ahead (-1 = none). `au` (optional): the NOAA SWPC OVATION aurora forecast (public domain) reduced from 65,160 grid points to a band in 24 magnetic longitudes (15° steps, 0 = from the geomagnetic pole toward the geographic south pole, eastward) for the north (`n`) and south (`s`). Four numbers per longitude: magnetic latitude of the band centre (positive in both hemispheres), equatorward half width, poleward half width (degrees, to half strength) and strength (0–100, NOAA's scale). Cross-section: strength × exp(−ln2 × (distance / width)²). `t` forecast time, `o` observation time. North geomagnetic pole 80.8N 72.8W. Omitted when it cannot be fetched, is malformed or its forecast time is more than 2 hours old (previous values are not carried over). See `value_at` in `tools/ovation.py`. `fw`/`fc`/`fp`: 16 hourly forecasts starting at `f0` (weather, °C, precipitation in mm/h; snow is counted as water). `fp` may be missing. Added later, without changing the fields above: `fw2`/`fc2` continue the forecast with 8 more hours (`fw2[0]` is 16 h after `f0`; `fp2` only when `fw2` has snow or any precipitation); `pw`/`pc` are the "now" weather and °C that were published in past hours (`pw[3]` is the UTC hour containing `t`, `pw[2]` the hour before, and so on; the first value published in an hour is kept; 0 / null where nothing was published; `pp`, mm/h, only when `pw` has snow or any precipitation). They are past published values, never filled from the forecast. See `timeline` in `tools/reader.py`. `xs` (added later): cloud cover, precipitation type and thunder, **one character per hour**, 29 characters: 0–3 the past four hours (same slots as `pw`), 4 now, 5–28 `fw` followed by `fw2` (21 when there is no continuation). Decode: `n = ord(c); if n > 92: n -= 1; v = n - 35; cloud = v % 11` (tenths), `q = v // 11`, `type = q % 4` (0 none, 1 rain, 2 sleet, 3 snow), `thunder = q // 4`. `!` means no value for that slot (use `w`/`pw`/`fw`). Where `xs` exists, a missing amount field means 0. `gs`: fog level `0`–`8` in the same slots (visibility ≥10 km, 5–10, 2–5, 1–2 km, 500 m–1 km, 200–500, 100–200, 50–100, <50 m); omitted when all zero (then a fog-weather slot counts as 4). It is at least 4 for MET's fog symbol, otherwise the GFS visibility band only when precipitation is under 0.1 mm/h and humidity at least 90 %, else 0. The GFS grid is about 25 km, so local valley or river fog is missed. See `sky` and `fog` in `tools/reader.py`. `fcc` (added later): forecast cloud cover in %, **3 hourly values** (`fcc[i]` is at `f0` + i hours); may be missing. Later hours are in `xs` (tenths). `fwind` (added later): forecast 10 m wind, 24 hourly values (`fwind[i]` is at `f0` + i hours, same order as `fw` followed by `fw2`; 16 when there is no continuation). `pwind`: the wind published in past hours, 4 values in the same slots as `pw` (null where none). Each value is **speed in whole m/s (max 99) × 16 + a 16-point direction** (`v % 16`: 0 = N, 4 = E; where the wind comes from, as `wd`); **0 means calm** (under 0.5 m/s, no direction). Computed like `ws`/`wd`. See `forecast_wind` and `past_wind` in `tools/reader.py`. `rh`: relative humidity at 2 m (%), and `rh3`: 4 forecast values every 3 hours (`rh3[k]` is at `f0` + 3k hours, the same time as `fc[3k]`). Both were added later and may be missing. They are MET's values rounded; we take them to be relative to water also below freezing (MET's documentation does not say). Ignore unknown keys; `v` changes only on breaking changes.

**wind.json:** every reader gets the same cloud position, and values up to about 3 hours ahead never change between files, so clouds do not jump. The accumulation continues from the published file or the `wind-state` branch (rewritten by the workflow; **do not delete it**). If neither can be read, it is not rebuilt from zero; use **Run workflow → reset_wind** only if it is broken for good. Cloud speed per wind speed is chosen by the reader; see `tools/reader.py`.
