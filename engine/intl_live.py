"""国際線: lastminute.com の公開検索サービスから JAL 直行便の時刻と参考運賃を取得.

- 国際線は駅探の時刻表が無いので、検索結果そのものを便一覧として使う。JAL サイトにはアクセスしない。
  (国内線で使う Kiwi.com には JAL 国際線がほとんど載っていないため、別のサービスを使う)
- 都市コード (TYO, SEL など) はそのまま1回で検索できる。
- 運賃はエコノミーの最安値のみ。ユーロ等で返るので当日の為替 (欧州中央銀行) で円換算する。
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, timedelta

from .mcpclient import MAX_PARALLEL, USER_AGENT, Service

LASTMINUTE = Service("https://mcp.lastminute.com/mcp", timeout=40)
TTL_SEC = 3 * 3600
TTL_FAIL_SEC = 60
MAX_RESULTS = 20
_cache: dict = {}
_lock = threading.Lock()


def _hit(key):
    with _lock:
        h = _cache.get(key)
    return (True, h[1]) if h and time.time() < h[0] else (False, None)


def _put(key, val, ttl=TTL_SEC):
    with _lock:
        _cache[key] = (time.time() + (ttl if val is not None else TTL_FAIL_SEC), val)


def _rate(cur: str) -> float:
    """1 cur = ? 円 (欧州中央銀行の参照レート・1日キャッシュ)。取れなければ例外."""
    if cur == "JPY":
        return 1.0
    ok, v = _hit(("fx", cur))
    if not ok or not v:
        req = urllib.request.Request(f"https://api.frankfurter.dev/v1/latest?base={cur}&symbols=JPY",
                                     headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=10) as r:
            v = float(json.loads(r.read())["rates"]["JPY"])
        _put(("fx", cur), v, 24 * 3600)
    return v


def _search(o: str, d: str, out_day: date, ret_day: date | None = None) -> list[dict]:
    a = {"departure": o, "arrival": d, "start_date": out_day.isoformat(),
         "end_date": ret_day.isoformat() if ret_day else "", "airlines_include": "JL", "max_stops": "0",
         "language": "en", "max_results": MAX_RESULTS, "sort": "price"}
    if ret_day:
        a["return_max_stops"] = "0"
    res = LASTMINUTE.call("search_flights", a, "flights")
    if res.get("success") is False:
        raise RuntimeError("search failed")
    return res["flights"]


def _leg(leg: dict) -> dict | None:
    """JAL 運航の直行便なら便情報を返す。4桁便名は他社運航のコードシェアなので除く."""
    fl = leg.get("flights") or []
    m = re.match(r"JL0*(\d+)$", fl[0]) if len(fl) == 1 else None
    if not m or int(m.group(1)) >= 1000:
        return None
    dep, arr = leg["departure"], leg["arrival"]
    return {"flight_no": f"JL{m.group(1)}", "o": leg["from"], "d": leg["to"],
            "dep_time": dep[11:16], "arr_time": arr[11:16],
            "plus_days": (date.fromisoformat(arr[:10]) - date.fromisoformat(dep[:10])).days, "status": "ok"}


def _yen(f: dict) -> int | None:
    return int(round(f["total_price"] * _rate(f["currency"]), -1)) if f.get("total_price") else None


def _fetch_day(o: str, d: str, day: date):
    key = ("ow", o, d, day.isoformat())
    try:
        got: dict[tuple, dict] = {}
        for f in _search(o, d, day):
            r = _leg(f["legs"][0]) if len(f["legs"]) == 1 else None
            if not r:
                continue
            r["price"] = _yen(f)
            k = (r["flight_no"], r["o"], r["d"])
            if k not in got or (r["price"] or 9e9) < (got[k]["price"] or 9e9):
                got[k] = r
        _put(key, sorted(got.values(), key=lambda r: r["dep_time"]))
    except Exception:
        _put(key, None)


def intl_schedules(reqs, deadline: float = 50) -> list[dict[str, list[dict] | None]]:
    """reqs = [(出発, 到着, 開始日, 日数), ...] (都市コード可)
    → 同じ順の {日付: 便リスト(o, d つき) | None(取得できず)}。選んだ日に近い順に取得."""
    jobs = sorted((j, i) for i, (o, d, start, n) in enumerate(reqs) for j in range(n)
                  if not _hit(("ow", o, d, (start + timedelta(days=j)).isoformat()))[0])
    if jobs:
        ex = ThreadPoolExecutor(max_workers=MAX_PARALLEL)
        futs = [ex.submit(_fetch_day, reqs[i][0], reqs[i][1], reqs[i][2] + timedelta(days=j)) for j, i in jobs]
        wait(futs, timeout=deadline)
        ex.shutdown(wait=False, cancel_futures=True)
    return [{(start + timedelta(days=j)).isoformat():
             _hit(("ow", o, d, (start + timedelta(days=j)).isoformat()))[1] for j in range(n)}
            for o, d, start, n in reqs]


def intl_roundtrip(o: str, d: str, out_day: date, ret_day: date) -> int | None:
    """往復検索での最安 (往復とも JAL 運航の直行便)。往復運賃は片道×2 よりかなり安いことが多い。"""
    key = ("rt", o, d, out_day.isoformat(), ret_day.isoformat())
    ok, v = _hit(key)
    if not ok:
        try:
            ps = [_yen(f) for f in _search(o, d, out_day, ret_day)
                  if len(f["legs"]) == 2 and all(_leg(x) for x in f["legs"])]
            v = min([p for p in ps if p], default=0)
        except Exception:
            v = None
        _put(key, v)
    return v or None


def intl_lsp(miles: int) -> int:
    """JAL国際線: 1,000区間マイルごとに 5 LSP."""
    return (miles // 1000) * 5
