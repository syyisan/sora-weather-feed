# sora-weather-feed

世界の約160地点の天気と風を1時間ごとにまとめ、GitHub Pages で2つの JSON として配る見本です。`weather.json`(天気、約40KB)と `wind.json`(雲を流すための風、約60〜90KB)。VRChat ワールドの String Loading で読める大きさです。Python の標準ライブラリと GitHub 公式の Actions だけで動きます。

## 使い方

1. このリポジトリを自分の **公開** リポジトリへ写す
2. Settings → Pages → Build and deployment → Source を **GitHub Actions** にする
3. Actions タブ → publish → **Run workflow**
4. `https://<ユーザー名>.github.io/<リポジトリ名>/weather.json` を開いて確かめる

地点は `places.json` を書き換えます(`id` は英小文字・数字・`_`)。

## 風の積み上げ(wind.json)

風で流れた距離を、配信の側で積み上げ続けます。全員が同じ値を読むので雲の位置がそろい、今から約3時間先までは前の配信から変えないので、配信を読み替えても飛びません。

- 続きの元は、公開中の `wind.json` と、専用の枝 **`wind-state`**(Actions が毎回1コミットに置き換える)の新しい方です。**この枝は消さないでください**
- 前の物が読めない時は作りません(0 から積み直しません)。天気はそのまま配り、実行は失敗(赤)になります
- こわれて直らない時だけ、Actions → publish → Run workflow で **reset_wind** を入れて作り直します。雲の位置が1回変わります
- 地点の id を変えると、その地点は新しく積み始めます

## 決まり

- 天気データは [Open-Meteo](https://open-meteo.com/) の無料枠です。**非商用のみ**、出典の表記が必要です([利用条件](https://open-meteo.com/en/terms)、[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/))。データを表示する場所の近くに `Weather data by Open-Meteo.com` を出し、9種類へ変換している事も書いてください
- 1地点は 1.5 回と数えられます(風を含む)。160地点 = 1回の更新で240回、1日24回で約5,800回(上限は1日10,000・月300,000)。地点や変数を増やす時は計算し直してください(1日の上限から、約190地点まで)
- 上限は送信元 IP ごとです。GitHub の実行機の IP は他の人と共有なので、他の人の分で断られる事がありえます。断られた時は前の配信が残ります
- 定期実行は遅れたり抜けたりします。公開リポジトリは60日動きが無いと止まります。止まった時は Actions タブで **Enable workflow** を押してください
- 独自ドメインへ転送される Pages は、VRChat の信頼済み URL(`*.github.io`)から外れます

## 値の意味

- `made` 配信を作った時刻、`t` その地点の値の時刻(どれも UTC の秒)
- `w` 天候: 0=不明 1=晴れ 2=晴れ時々曇り 3=曇り 4=霧 5=しとしと雨 6=大雨 7=雷雨 8=霙 9=雪
- `c` 雲の量(%)、`p` 降水の強さ(mm/時)、`tc` 気温(℃)
- `ws` `wd` 地上10mの風の速さ(m/s)と向き、`ls` `ld` 上空約1.5km、`hs` `hd` 上空約7km
- **風向は「吹いてくる方角」**(0=北、90=東)。物が流れる向きはその反対です
- `kp`(無い事があります): 地磁気の Kp 指数。`t0` 最初の枠の時刻、`step` 3時間、`k` 24個(1日前から2日先。-1 は値なし)。[NOAA SWPC](https://www.swpc.noaa.gov/) の実測と予報(公有)。オーロラの見え方に使います
- `f0` 予報の最初の時刻。`fw`(天候) `fc`(気温)は `f0` から1時間おきに16個
- 上空の風は無い事があります。項目は今後も足す事があるので、**知らない項目は無視**してください。意味が変わる時だけ `v` を上げます

`wind.json`
- `gen` 積み上げの世代、`t0` 最初の点の時刻、`step` 点の間隔(3時間)、`knots` 風速の区切り(m/s)
- 地点ごとに `b`(積み始め)と、`l`(約1.5km)・`h`(約7km)。`s` 風速(m/s)、`d` 吹いてくる方角(点ごと)、`x` `y` 区切りごとの積み上げ(秒、東と北)
- 雲の速さは読む側が `knots` ごとの値で決めます。位置の式の見本は `tools/reader.py`

検査: `python3 -m unittest discover -s tests`

---

# sora-weather-feed (English)

A sample that publishes the weather and winds of about 160 places as two small JSON files on GitHub Pages, updated hourly: `weather.json` (about 40 KB) and `wind.json` (60–90 KB, accumulated wind travel for moving clouds). Small enough for VRChat String Loading. Python standard library and official GitHub Actions only.

**Setup:** copy into your own public repository → Settings → Pages → Source: **GitHub Actions** → Actions → publish → **Run workflow** → open `https://<user>.github.io/<repo>/weather.json`. Edit `places.json` to change places.

**Terms:** data comes from the free [Open-Meteo](https://open-meteo.com/) API: **non-commercial use only**, attribution required (CC BY 4.0). Show `Weather data by Open-Meteo.com` next to the data and say it is converted to 9 weather types. One place costs 1.5 API calls (about 5,800 per day for 160 places; limit 10,000). Limits are per IP, and GitHub runners share IPs; if a request is refused, the previous file stays. Scheduled runs can be late or dropped, and stop after 60 days without repository activity (press **Enable workflow**).

**Values:** times are Unix seconds (UTC). `w`: 0 unknown, 1 sunny, 2 partly cloudy, 3 cloudy, 4 fog, 5 light rain, 6 heavy rain, 7 thunderstorm, 8 sleet, 9 snow. `c` cloud %, `p` mm/h, `tc` °C. Wind in m/s: `ws`/`wd` 10 m, `ls`/`ld` ~1.5 km, `hs`/`hd` ~7 km (upper winds may be missing). **Wind direction is where the wind comes from** (0 = north, 90 = east). `kp` (optional): geomagnetic Kp index from NOAA SWPC (public domain), `t0`, `step` 3 h, `k` 24 values from 1 day back to 2 days ahead (-1 = none). `fw`/`fc`: 16 hourly forecasts starting at `f0`. Ignore unknown keys; `v` changes only on breaking changes.

**wind.json:** every reader gets the same cloud position, and values up to about 3 hours ahead never change between files, so clouds do not jump. The accumulation continues from the published file or the `wind-state` branch (rewritten by the workflow; **do not delete it**). If neither can be read, it is not rebuilt from zero; use **Run workflow → reset_wind** only if it is broken for good. Cloud speed per wind speed is chosen by the reader; see `tools/reader.py`.
