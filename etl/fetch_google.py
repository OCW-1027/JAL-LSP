"""Google Flights から今後 N 日分・全路線の JAL グループ便の最新時刻と参考最安運賃を取得.

出力: live.json.gz
  {"fetched_at": ISO, "days": {"2027-01-20": {"HND-OKA": {"JL901": ["06:20", "09:20", 14350], ...},
                                              "AAA-BBB": null (取得失敗)}}}
GitHub Actions (update-live.yml) が毎日実行し、live-data ブランチに置く。JAL サイトにはアクセスしない。

使い方: python etl/fetch_google.py --days 14 --out out/live.json.gz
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=21)
    ap.add_argument("--start", default=None, help="YYYY-MM-DD (既定: 今日 JST)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--out", default="out/live.json.gz")
    a = ap.parse_args()

    jst = timezone(timedelta(hours=9))
    start = date.fromisoformat(a.start) if a.start else datetime.now(jst).date()
    days = {}
    total = fail = 0
    t0 = time.time()
    for i in range(a.days):
        d = start + timedelta(days=i)
        keys = sorted({(d.isoformat(), o, f["destination"])
                       for o, fl in flights_by_origin(d).items() for f in fl})
        if not keys:
            continue
        got = fares.fetch_many(keys, workers=a.workers)
        # 失敗分はもう一度だけ (少し間をあけて)
        retry = [k for k, v in got.items() if v is None]
        if retry:
            time.sleep(5)
            for k in retry:
                fares._cache.pop(k, None)
            got.update(fares.fetch_many(retry, workers=2))
        day = {}
        for (_, o, dd), v in got.items():
            day[f"{o}-{dd}"] = None if v is None else {k: [r["dep"], r["arr"], r["price"]] for k, r in v.items()}
        days[d.isoformat()] = day
        n_fail = sum(1 for v in day.values() if v is None)
        total += len(keys)
        fail += n_fail
        print(f"{d} routes={len(keys)} failed={n_fail} elapsed={time.time() - t0:.0f}s", flush=True)

    if not days or fail > total * 0.5:
        print(f"too many failures ({fail}/{total}) — keep previous data")
        sys.exit(1)
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    payload = {"fetched_at": datetime.now(jst).strftime("%Y-%m-%d %H:%M"), "days": days}
    with gzip.open(a.out, "wt", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    print(f"saved {a.out} ({os.path.getsize(a.out) // 1024} KB) days={len(days)} routes={total} failed={fail}")


if __name__ == "__main__":
    main()
