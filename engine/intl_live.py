"""国際線: Skiplagged の公開検索サービスから JAL 直行便の時刻と参考運賃を取得.

- 国際線は駅探の時刻表が無いので、検索結果そのものを便一覧として使う。JAL サイトにはアクセスしない。
  (国内線で使う Kiwi.com には JAL 国際線がほとんど載っていないため、別のサービスを使う)
- 通常の直行便だけを対象にし、途中降機 (hidden city)・別々の航空券の組合せは除外する。
- 1回の検索に数秒かかるので、選んだ日に近い順に取得し、時間切れの日は None で返す
  (取れた日は3時間キャッシュされ、次の検索は続きから)。
"""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, timedelta

from .mcpclient import Service

SOURCE = Service("https://mcp.skiplagged.com/mcp", timeout=40, parallel=2)
SEATS = {"economy": "エコノミー", "premium": "プレミアムエコノミー", "business": "ビジネス", "first": "ファースト"}
TTL_SEC = 3 * 3600
_cache: dict = {}
_lock = threading.Lock()


def source_refused() -> bool:
    return SOURCE.refused


def _hit(key):
    with _lock:
        h = _cache.get(key)
    return (True, h[1]) if h and time.time() - h[0] < TTL_SEC else (False, None)


def _put(key, val):
    with _lock:
        _cache[key] = (time.time(), val)


def _search(os_: tuple, ds: tuple, day: date, seat: str, ret: date | None = None) -> list[dict]:
    a = {"origin": os_[0], "destination": ds[0], "departureDate": day.isoformat(), "currency": "JPY",
         "fareClass": seat, "maxStops": "none", "preferredAirlines": ["JL"], "sort": "price", "limit": 50,
         "includeHiddenCity": False, "includeVirtualInterlining": False}
    if len(os_) > 1:
        a["additionalOrigins"] = list(os_[1:3])
    if len(ds) > 1:
        a["additionalDestinations"] = list(ds[1:3])
    if ret:
        a["returnDate"] = ret.isoformat()
    return SOURCE.call("sk_flights_search", a, "flights", tries=2)["flights"]


def _flight(f: dict, os_: tuple, ds: tuple) -> dict | None:
    """JAL 運航の直行便なら便情報を返す。4桁便名は他社運航のコードシェアなので除く."""
    m = re.search(r"trip=JL0*(\d+)$", f.get("id", ""))
    dep, arr = f["departure"], f["arrival"]
    if not m or int(m.group(1)) >= 1000 or f.get("layovers") or dep["airport"] not in os_ or arr["airport"] not in ds:
        return None
    a, b = dep["dateTime"], arr["dateTime"]
    p = f.get("price") or {}
    return {"flight_no": f"JL{m.group(1)}", "o": dep["airport"], "d": arr["airport"],
            "dep_time": a[11:16], "arr_time": b[11:16],
            "plus_days": (date.fromisoformat(b[:10]) - date.fromisoformat(a[:10])).days, "status": "ok",
            "price": int(round(p["amount"], -1)) if p.get("currency") == "JPY" and p.get("amount") else None}


def _fetch_day(os_, ds, day: date, seat: str):
    try:
        got: dict[tuple, dict] = {}
        for f in _search(os_, ds, day, seat):
            r = _flight(f, os_, ds)
            if not r:
                continue
            k = (r["flight_no"], r["o"], r["d"])
            if k not in got or (r["price"] or 9e9) < (got[k]["price"] or 9e9):
                got[k] = r
        _put(("ow", os_, ds, day.isoformat(), seat), sorted(got.values(), key=lambda r: r["dep_time"]))
    except Exception:
        pass            # 失敗は記録しない (次の検索で取り直す)


def intl_schedules(reqs, seat: str = "economy", deadline: float = 60) -> list[dict[str, list[dict] | None]]:
    """reqs = [((出発空港, …), (到着空港, …), 開始日, 日数), ...]
    → 同じ順の {日付: 便リスト(o, d つき) | None(取得できず)}。選んだ日に近い順に取得."""
    end, before = time.time() + deadline, None
    for _ in range(3):
        jobs = sorted((j, i) for i, (o, d, start, n) in enumerate(reqs) for j in range(n)
                      if not _hit(("ow", o, d, (start + timedelta(days=j)).isoformat(), seat))[0])
        while SOURCE.resting and not SOURCE.refused and time.time() < end - 2:
            time.sleep(0.5)
        if not jobs or jobs == before or SOURCE.refused or time.time() >= end - 2:
            break
        before = jobs
        ex = ThreadPoolExecutor(max_workers=2)
        futs = [ex.submit(_fetch_day, reqs[i][0], reqs[i][1], reqs[i][2] + timedelta(days=j), seat) for j, i in jobs]
        wait(futs, timeout=end - time.time())
        ex.shutdown(wait=False, cancel_futures=True)
    return [{(start + timedelta(days=j)).isoformat():
             _hit(("ow", o, d, (start + timedelta(days=j)).isoformat(), seat))[1] for j in range(n)}
            for o, d, start, n in reqs]


def intl_roundtrip(o: str, d: str, out_day: date, ret_day: date, seat: str = "economy") -> int | None:
    """往復検索での最安 (往路は JAL 運航便・往復とも直行便)。片道×2 よりかなり安いことが多い。"""
    key = ("rt", o, d, out_day.isoformat(), ret_day.isoformat(), seat)
    ok, v = _hit(key)
    if not ok:
        try:
            fl = [_flight(f, (o,), (d,)) for f in _search((o,), (d,), out_day, seat, ret_day)]
            v = min([r["price"] for r in fl if r and r["price"]], default=0)
            _put(key, v)
        except Exception:
            v = None
    return v or None


def intl_lsp(miles: int) -> int:
    """JAL国際線: 1,000区間マイルごとに 5 LSP."""
    return (miles // 1000) * 5
