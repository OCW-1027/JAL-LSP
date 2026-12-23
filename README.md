# JAL LSP Optimizer v2

JAL国内線の乗継ルートを自動探索し、LSP (Life Status Points, 1搭乗=5pt) が多い順に提示する
スケジュール組合せ検索ツール。駅探の時刻表に **検索時に確認した最新時刻・参考運賃** (国内線 Kiwi.com ／ 国際線 lastminute.com の公開検索サービス) を便名で重ねて検索する (JALサイトにはアクセスしない)。

## v2 の変更点

| | v1 | v2 |
|---|---|---|
| 時刻表データ | スクリーンショット→手作業CSV (76路線) | 駅探 JAL時刻表を **自動取得** (約300路線・65空港) |
| 運航日 | 全便「毎日運航」と仮定 | **日付ごとの実スケジュール** (曜日運航・運休を反映) |
| 更新 | 手動 | GitHub Actions が **毎週自動更新** → Streamlit Cloud 再デプロイ |
| DB | SQLite + seed + CSV import | CSV をメモリ読込 (DB廃止) |
| 運賃・最新時刻 | 手入力・Amadeus | 検索のたびに **公開検索サービス** へ便名単位で照会 (3時間キャッシュ)。2026-12 中旬までの保存値を予備に使用 |
| 安さ優先検索 | なし | **LSP単価 (円/LSP) が安いルート** を探索 (同じ経路は安い便の組合せを採用) |
| 区間マイル | 手入力 | JAL公式マイル表 (新路線は推定・注記) |

## 構成

```
app.py                       Streamlit UI (日本語)
engine/mcpclient.py          公開検索サービスの呼び出し (同時4件まで・失敗と0件を区別)
engine/fares.py              国内線運賃: Kiwi.com (販売価格 ÷ 1.1285 = JAL 運賃の目安・便名で突合)
engine/intl_live.py          国際線運賃: lastminute.com (エコノミー・当日の為替で円換算)
engine/live.py               最新時刻・運賃を重ねた検索 + 表示ルートの最新化と乗継の再チェック
etl/check_fares.py           取得元が動いているかの確認 (3区間)
.github/workflows/fare-check.yml   上記を毎朝実行 (失敗すると GitHub からメール)
engine/
  optimizer.py               チェーン探索エンジン (v1と同じアルゴリズム)
  data.py                    data/ の CSV 読込
  miles.py                   区間マイル表 + 推定フォールバック
  rules.py                   MCT / FOP / LSP 定数
etl/fetch_ekitan.py          駅探から日付別時刻表を取得
data/
  flights_by_date.csv        date, flight_no, origin, destination, dep_time, arr_time
  meta.json                  取得日・カバー期間・空港名
  fares_base.json.gz         2026-12 中旬までに取得した運賃の保存値 (最新が取れないときの予備)
.github/workflows/update-timetable.yml   週次自動更新
```

## セットアップ

```bash
pip install -r requirements.txt
python etl/fetch_ekitan.py --days 60      # 初回データ取得 (約15分)
streamlit run app.py
```

Streamlit Community Cloud: リポジトリを接続し `app.py` を指定するだけ。
`data/` はリポジトリに含まれるので、起動時に追加処理は不要。

## 自動更新

`.github/workflows/update-timetable.yml` が毎週月曜 03:00 JST に翌60日分を取得して
`data/` を commit。Streamlit Cloud は push を検知して再デプロイする。

手動実行: GitHub → **Actions** → **update-timetable** → **Run workflow**。

初回のみ: GitHub → Settings → Actions → General → **Workflow permissions** を
**Read and write permissions** にする (bot が commit するため)。

## データ出典と注意

- 運賃は 2026-12-16 まで Google Flights から取得していたが、ページ構造の変更で取得できなくなったため上記に切り替えた。
- 時刻表: [駅探 JAL国内線時刻表](https://ekitan.com/timetable/airplane/domestic/jal) を
  リクエスト間隔をあけて取得。JAL公式サイトにはアクセスしない。
- 公式データではないため、予約前に必ず JAL 公式で運航・乗継可否・運賃を確認すること。
- 区間マイルは JAL 時刻表の固定値。表に無い路線 (FDA コードシェア等) は大圏距離から推定し UI に注記。
- FDA (EMJ) / AMX / ORC コードシェア便は JAL 便名で含まれる。LSP 積算対象かは JAL 規定を確認。
