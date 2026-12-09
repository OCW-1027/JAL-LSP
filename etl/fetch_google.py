"""Google Flights から全路線の JAL グループ便の最新時刻と参考最安運賃を取得.

出力: live.json.gz
  {"fetched_at": "YYYY-MM-DD HH:MM",
   "days": {"2027-01-20": {"HND-OKA": {"JL901": ["06:20", "09:20", 14350], ...},
                           "AAA-BBB": null (取得失敗)}},
   "day_fetched": {"2027-01-20": "YYYY-MM-DD HH:MM"}}

取得範囲 (GitHub Actions update-live.yml が毎日実行、live-data ブランチに置く):
  - 今日から --days 日 (既定 21日) は毎日すべて取得
  - それ以降 --far-days 日目 (既定 90日目) までは 3日に1回ずつ順番に取得 (--slice auto)
  - --budget-min を超えたら残りの日は前回値のまま保存 (1日ごとに途中保存もする)
  - 前回のファイル (--prev) とマージ: 今回取得しなかった日・取得失敗した路線は前回の値を残す
JAL サイトにはアクセスしない。

使い方: python etl/fetch_google.py --prev prev/live.json.gz --out out/live.json.gz
"""
import argparse
import gzip
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from engine import fares  # noqa: E402
from engine.data import flights_by_origin  # noqa: E402


def load_prev(path):
    if not path or not os.path.exists(path):
        return {}, {}
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            d = json.load(f)
        return d.get("days", {}), d.get("day_fetched", {})
    except Exception as e:
        print(f"prev file unreadable: {e}")
        return {}, {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=21, help="毎日すべて取得する日数")
    ap.add_argument("--far-days", type=int, default=90, help="ここまでを3日に1回ずつ取得")
    ap.add_argument("--slice", default="auto", help="auto / 0 / 1 / 2 / all (遠い日のどの組を取るか)")
    ap.add_argument("--start", default=None, help="YYYY-MM-DD (既定: 今日 JST)")
    ap.add_argument("--skip", type=int, default=0, help="今日から N 日目より前は取得しない (遠い日だけ取りたいとき)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--prev", default=None)
    ap.add_argument("--out", default="out/live.json.gz")
    ap.add_argument("--budget-min", type=float, default=0,
                    help="この分数を超えたら残りの日は前回値のまま保存して終了 (0=無制限)")
    a = ap.parse_args()

    jst = timezone(timedelta(hours=9))
    now = datetime.now(jst)
    start = date.fromisoformat(a.start) if a.start else now.date()
    stamp = now.strftime("%Y-%m-%d %H:%M")
    prev_days, prev_fetched = load_prev(a.prev)

    sl = (start.toordinal() % 3) if a.slice == "auto" else (None if a.slice == "all" else int(a.slice))
    targets = []
    for i in range(max(a.far_days, a.days)):
        d = start + timedelta(days=i)
        if i < a.skip:
            continue
        if i < a.days or sl is None or d.toordinal() % 3 == sl:
            targets.append(d)
    print(f"start={start} skip={a.skip} near={a.days}d far≤{a.far_days}d slice={a.slice}->{sl} targets={len(targets)}", flush=True)

    days, fetched = {}, {}
    # 前回分のうち今日以降の日を引き継ぐ
    for k, v in prev_days.items():
        if k >= start.isoformat():
            days[k] = v
            if k in prev_fetched:
                fetched[k] = prev_fetched[k]

    def save():
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        payload = {"fetched_at": stamp, "days": dict(sorted(days.items())), "day_fetched": fetched}
        tmp = a.out + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, a.out)

    total = fail = 0
    t0 = time.time()
    for n, d in enumerate(targets):
        if a.budget_min and time.time() - t0 > a.budget_min * 60:
            print(f"time budget {a.budget_min:.0f} min reached — {len(targets) - n} days keep previous data", flush=True)
            break
        keys = sorted({(d.isoformat(), o, f["destination"])
                       for o, fl in flights_by_origin(d).items() for f in fl})
        if not keys:
            continue
        got = fares.fetch_many(keys, workers=a.workers)
        retry = [k for k, v in got.items() if v is None]
        if retry:  # 失敗分はもう一度だけ (少し間をあけて)
            time.sleep(5)
            for k in retry:
                fares._cache.pop(k, None)
            got.update(fares.fetch_many(retry, workers=2))
        old = days.get(d.isoformat(), {}) or {}
        day = {}
        for (_, o, dd), v in got.items():
            r = f"{o}-{dd}"
            if v is None:
                day[r] = old.get(r)          # 失敗 → 前回の値 (無ければ null)
            else:
                day[r] = {k: [x["dep"], x["arr"], x["price"]] for k, x in v.items()}
        days[d.isoformat()] = day
        fetched[d.isoformat()] = stamp
        n_fail = sum(1 for v in got.values() if v is None)
        total += len(keys)
        fail += n_fail
        print(f"{d} routes={len(keys)} failed={n_fail} elapsed={time.time() - t0:.0f}s", flush=True)
        if total and fail <= total * 0.5:
            save()  # 途中で打ち切られても、ここまでの分は残る

    if not days or (total and fail > total * 0.5):
        print(f"too many failures ({fail}/{total}) — keep previous data")
        sys.exit(1)
    save()
    print(f"saved {a.out} ({os.path.getsize(a.out) // 1024} KB) days={len(days)} queried={total} failed={fail}")


if __name__ == "__main__":
    main()
