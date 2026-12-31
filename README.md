# sora-weather-feed

世界の約160地点の天気を1時間ごとにまとめ、GitHub Pages で1つの JSON として配る見本です。VRChat ワールドの String Loading で読める大きさ(約40KB)にしてあります。Python の標準ライブラリと GitHub 公式の Actions だけで動きます。

## 使い方

1. このリポジトリを自分の **公開** リポジトリへ写す
2. Settings → Pages → Build and deployment → Source を **GitHub Actions** にする
3. Actions タブ → publish → **Run workflow**
4. `https://<ユーザー名>.github.io/<リポジトリ名>/weather.json` を開いて確かめる

地点は `places.json` を書き換えます(`id` は英小文字・数字・`_`)。

## 決まり

- 天気データは [Open-Meteo](https://open-meteo.com/) の無料枠です。**非商用のみ**、出典の表記が必要です([利用条件](https://open-meteo.com/en/terms)、[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/))。データを表示する場所の近くに `Weather data by Open-Meteo.com` を出し、9種類へ変換している事も書いてください
- 1地点は 1.5 回と数えられます。160地点 = 1回の更新で240回、1日24回で約5,800回(上限は1日10,000・月300,000)。地点や変数を増やす時は計算し直してください(1日の上限から、約190地点まで)
- 上限は送信元 IP ごとです。GitHub の実行機の IP は他の人と共有なので、他の人の分で断られる事がありえます。断られた時は前の配信が残ります
- 定期実行は遅れたり抜けたりします。公開リポジトリは60日動きが無いと止まります。止まった時は Actions タブで **Enable workflow** を押してください
- 独自ドメインへ転送される Pages は、VRChat の信頼済み URL(`*.github.io`)から外れます

## 値の意味

- `made` 配信を作った時刻、`t` その地点の値の時刻(どれも UTC の秒)
- `w` 天候: 0=不明 1=晴れ 2=晴れ時々曇り 3=曇り 4=霧 5=しとしと雨 6=大雨 7=雷雨 8=霙 9=雪
- `c` 雲の量(%)、`p` 降水の強さ(mm/時)、`tc` 気温(℃)
- `ws` `wd` 地上10mの風の速さ(m/s)と向き、`ls` `ld` 上空約1.5km、`hs` `hd` 上空約9km
- **風向は「吹いてくる方角」**(0=北、90=東)。物が流れる向きはその反対です
- `f0` 予報の最初の時刻。`fw`(天候) `fc`(気温)は `f0` から1時間おきに16個
- 上空の風は無い事があります。項目は今後も足す事があるので、**知らない項目は無視**してください。意味が変わる時だけ `v` を上げます

検査: `python3 -m unittest discover -s tests`

---

# sora-weather-feed (English)

A sample that publishes the weather of about 160 places as one small JSON file (about 40 KB) on GitHub Pages, updated hourly. Small enough for VRChat String Loading. Python standard library and official GitHub Actions only.

**Setup:** copy into your own public repository → Settings → Pages → Source: **GitHub Actions** → Actions → publish → **Run workflow** → open `https://<user>.github.io/<repo>/weather.json`. Edit `places.json` to change places.

**Terms:** data comes from the free [Open-Meteo](https://open-meteo.com/) API: **non-commercial use only**, attribution required (CC BY 4.0). Show `Weather data by Open-Meteo.com` next to the data and say it is converted to 9 weather types. One place costs 1.5 API calls (about 5,800 per day for 160 places; limit 10,000). Limits are per IP, and GitHub runners share IPs; if a request is refused, the previous file stays. Scheduled runs can be late or dropped, and stop after 60 days without repository activity (press **Enable workflow**).

**Values:** times are Unix seconds (UTC). `w`: 0 unknown, 1 sunny, 2 partly cloudy, 3 cloudy, 4 fog, 5 light rain, 6 heavy rain, 7 thunderstorm, 8 sleet, 9 snow. `c` cloud %, `p` mm/h, `tc` °C. Wind in m/s: `ws`/`wd` 10 m, `ls`/`ld` ~1.5 km, `hs`/`hd` ~9 km (upper winds may be missing). **Wind direction is where the wind comes from** (0 = north, 90 = east). `fw`/`fc`: 16 hourly forecasts starting at `f0`. Ignore unknown keys; `v` changes only on breaking changes.
