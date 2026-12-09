"""国際線: Google Flights から JAL 直行便 (JL 運航) の時刻と参考最安運賃を取得.

国際線は駅探の時刻表が無いので、Google Flights の結果そのものを便一覧として使う。
JAL サイトにはアクセスしない。プロセス内 30分キャッシュ。
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from .fares import AVAILABLE, _hhmm

if AVAILABLE:
    import fast_flights as ff
    from fast_flights.fetcher import fetch_flights_html
    from selectolax.lexbor import LexborHTMLParser

SEATS = {"economy": "エコノミー", "premium-economy": "プレミアムエコノミー", "business": "ビジネス", "first": "ファースト"}
TTL_SEC = 30 * 60
_cache: dict = {}
_lock = threading.Lock()


def _fetch(flights, seat: str, trip: str):
    q = ff.create_query(flights=flights, trip=trip, seat=seat, language="ja", currency="JPY")
    node = LexborHTMLParser(fetch_flights_html(q)).css_first(r"script.ds\:1")
    if node is None:
        raise RuntimeError("no data script")
    raw = node.text().split("data:", 1)[1].rsplit(",", 1)[0]
    return json.loads(raw)


def _parse(data, o: str, d: str, day: date) -> list[dict]:
    out: dict[str, dict] = {}
    for idx in (2, 3):
        blk = data[idx] if len(data) > idx else None
        if not blk or not blk[0]:
            continue
        for k in blk[0]:
            fl = k[0]
            if not fl or len(fl[2]) != 1:
                continue
            sf = fl[2][0]
            info = sf[22] if len(sf) > 22 and sf[22] else None
            if not info or info[0] != "JL" or sf[3] != o or sf[6] != d:
                continue
            price = k[1][0][1] if k[1] and k[1][0] and len(k[1][0]) > 1 else None
            plus = 0
            try:
                ad = sf[21] if len(sf) > 21 else None   # [20]=出発日, [21]=到着日
                if ad:
                    plus = (date(*ad[:3]) - day).days
            except Exception:
                plus = 0
            no = f"JL{int(info[1])}"
            rec = {"flight_no": no, "dep_time": _hhmm(sf[8]), "arr_time": _hhmm(sf[10]),
                   "plus_days": plus, "price": price, "status": "ok"}
            cur = out.get(no)
            if cur is None or (price is not None and (cur["price"] is None or price < cur["price"])):
                out[no] = rec
    return sorted(out.values(), key=lambda r: r["dep_time"] or "")


def _cached(key, fn, retries=3):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < TTL_SEC:
            return hit[1]
    result = None
    for i in range(retries):
        try:
            result = fn()
            break
        except Exception:
            if i < retries - 1:
                time.sleep(1.2 * (i + 1))   # Google が一時的にエラーを返すことがあるので間をあける
    with _lock:
        _cache[key] = (now if result is not None else now - TTL_SEC + 120, result)
    return result


def intl_day(o: str, d: str, day: date, seat: str = "economy") -> list[dict] | None:
    """その日の JAL 直行便 (片道最安)。取得失敗は None、便なしは []。"""
    if not AVAILABLE:
        return None
    return _cached(("ow", o, d, day.isoformat(), seat), lambda: _parse(
        _fetch([ff.FlightQuery(date=day.isoformat(), from_airport=o, to_airport=d, max_stops=0)], seat, "one-way"),
        o, d, day))


def intl_schedule(o: str, d: str, start: date, ndays: int, seat: str = "economy") -> dict[str, list[dict] | None]:
    days = [start + timedelta(days=i) for i in range(ndays)]
    with ThreadPoolExecutor(max_workers=4) as ex:
        vals = list(ex.map(lambda x: intl_day(o, d, x, seat), days))
    return {x.isoformat(): v for x, v in zip(days, vals)}


def intl_pair_has_jal(o: str, d: str, day: date, seat: str = "economy") -> bool:
    """都市コード検索用: この空港の組合せに JAL 直行便があるか (数日を試す)."""
    for off in (0, 1, 3, 7):
        r = intl_day(o, d, day + timedelta(days=off), seat)
        if r:
            return True
    return False


def intl_roundtrip(o: str, d: str, out_day: date, ret_day: date, seat: str = "economy") -> int | None:
    """Google の往復検索での最安 (往路=JAL直行便)。往復運賃は片道×2 よりかなり安いことが多い。"""
    if not AVAILABLE:
        return None

    def run():
        data = _fetch([ff.FlightQuery(date=out_day.isoformat(), from_airport=o, to_airport=d, max_stops=0),
                       ff.FlightQuery(date=ret_day.isoformat(), from_airport=d, to_airport=o, max_stops=0)],
                      seat, "round-trip")
        ps = [r["price"] for r in _parse(data, o, d, out_day) if r["price"]]
        return min(ps) if ps else 0
    v = _cached(("rt", o, d, out_day.isoformat(), ret_day.isoformat(), seat), run)
    return v or None


def intl_lsp(miles: int) -> int:
    """JAL国際線: 1,000区間マイルごとに 5 LSP."""
    return (miles // 1000) * 5
