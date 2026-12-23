"""JAL グループ便の「最新時刻」と「参考運賃」を Kiwi.com の公開検索サービスから取得する。

2026-12-16 に Google Flights のページ構造が変わり、検索結果がページに含まれなくなったため、
Kiwi.com が公開している検索サービス (https://mcp.kiwi.com ・登録不要) に切り替えた。

- JAL サイトには一切アクセスしない。
- 利用者が検索したときだけ問い合わせる (全路線の一括取得はしない)。同時4件まで・3時間キャッシュ。
- JAL/JTA/RAC/JAC・提携便 (FDA/ORC/AMX) とも JAL 便名で返るので、便名で突き合わせる。
- Kiwi の販売価格には一定の上乗せがあるため、MARKUP で割って JAL 運賃の目安に直す
  (12路線・64価格で検証: 1.1285 で割ると 75% が JAL の運賃段階と誤差 0.4% 以内で一致)。
"""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, timedelta

from .data import flights_by_origin
from .mcpclient import MAX_PARALLEL, Service

MARKUP = 1.1285
PAGE_MAX = 15            # 1回の検索で返る最大件数 (安い順に15件)
CHUNK_MAX_DAYS = 7
TTL_SEC = 3 * 3600
TRUNC = "__trunc__"      # 15件で打ち切られた日 (高い便が欠けている) の目印

PREFIX_TO_CODES = {"JAL": ("JL", "JC", "NU", "XM"), "JTA": ("NU", "JL"), "SKY": ("BC",), "RAC": ("NU", "JL")}
PARTNER_CODES = ("JH", "MZ", "OC")      # 復元データ (Google) では提携便が運航会社の便名で入っている
PARTNER_TOLERANCE_MIN = 15

_cache: dict[tuple[str, str, str], tuple[float, dict | None]] = {}
_lock = threading.Lock()
KIWI = Service("https://mcp.kiwi.com/")


def fno_key(flight_no: str) -> str:
    """'JAL0605' / 'JL605' / '605' → '605'."""
    m = re.search(r"(\d+)", str(flight_no))
    return str(int(m.group(1))) if m else str(flight_no)


def jal_estimate(kiwi_price) -> int | None:
    """Kiwi の販売価格 → JAL 運賃の目安 (10円単位)."""
    return int(round(kiwi_price / MARKUP, -1)) if kiwi_price else None


def _dmy(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def kiwi_call(args: dict) -> list[dict]:
    """search-flight を1回呼ぶ → itineraries (失敗は例外)."""
    return KIWI.call("search-flight", args, "itineraries")["itineraries"]


def _day_flights(day: date, o: str, d: str) -> list[dict]:
    return [f for f in flights_by_origin(day).get(o, []) if f["destination"] == d]


def _airlines(day: date, o: str, d: str) -> str:
    sky = any(f["flight_no"].startswith("SKY") for f in _day_flights(day, o, d))
    return "JL,NU,BC" if sky else "JL,NU"


def _query(o: str, d: str, start: date, end: date, hours: tuple[int, int] | None = None) -> tuple[dict, int]:
    """直行便を検索 → ({日付: {'JL605': rec}}, 件数)。"""
    args = {"flyFrom": o, "flyTo": d, "departureDate": _dmy(start), "currency": "JPY",
            "max_sector_stopovers": 0, "select_airlines": _airlines(start, o, d), "sort": "date"}
    if end > start:
        args["departureDateTo"] = _dmy(end)
    if hours:
        args["dtime_from"], args["dtime_to"] = hours
    its = kiwi_call(args)
    out: dict[str, dict] = {}
    for it in its:
        sg = it["outbound"]["segments"]
        if len(sg) != 1 or sg[0]["from"] != o or sg[0]["to"] != d:
            continue
        s = sg[0]
        m = re.match(r"([A-Z0-9]{2})0*(\d+)$", s["flightNumber"])
        if not m:
            continue
        k, p = m.group(1) + m.group(2), it.get("price")
        rec = {"carrier": m.group(1), "dep": s["departureTime"][11:16], "arr": s["arrivalTime"][11:16],
               "price": jal_estimate(p), "raw": int(round(p)) if p else None}
        day = out.setdefault(s["departureTime"][:10], {})
        if k not in day or (rec["price"] and (day[k]["price"] is None or rec["price"] < day[k]["price"])):
            day[k] = rec
    return out, len(its)


def _put(key, val):
    with _lock:
        _cache[key] = (time.time(), val)


def cached(key, full: bool = False):
    """キャッシュにあれば (True, 値)。full=True なら打ち切られた日は無いものとして扱う."""
    with _lock:
        hit = _cache.get(key)
    if not hit or time.time() - hit[0] >= TTL_SEC:
        return False, None
    if full and hit[1] and TRUNC in hit[1]:
        return False, None
    return True, hit[1]


def _fetch_group(o: str, d: str, days: list[date], full: bool):
    """連続した days をまとめて取得してキャッシュへ。15件に達したら1日ずつ (full なら時間帯も分けて) 取り直す."""
    try:
        got, n = _query(o, d, days[0], days[-1])
        if n >= PAGE_MAX and len(days) > 1:
            for x in days:
                _fetch_group(o, d, [x], full)
            return
        if n >= PAGE_MAX:
            iso = days[0].isoformat()
            cur = got.setdefault(iso, {})
            if full:
                for h in ((0, 13), (13, 23)):
                    more, _ = _query(o, d, days[0], days[0], h)
                    for k, r in more.get(iso, {}).items():
                        if k not in cur or (r["price"] or 9e9) < (cur[k]["price"] or 9e9):
                            cur[k] = r
            else:
                cur[TRUNC] = {}
        for x in days:
            _put((x.isoformat(), o, d), got.get(x.isoformat(), {}))
    except Exception:
        pass            # 失敗は記録しない (次の試行・次の検索で取り直す)


def _groups(keys):
    """(日付, 出発, 到着) を「1回の検索で15件に収まる連続日」にまとめる。渡された順を優先順とする."""
    by: dict[tuple[str, str], list[date]] = {}
    for x, o, d in keys:
        by.setdefault((o, d), []).append(date.fromisoformat(x))
    order = {k: i for i, k in enumerate(keys)}
    out = []
    for (o, d), days in by.items():
        days = sorted(set(days))
        cur: list[date] = []
        cnt = 0
        for x in days:
            n = max(len(_day_flights(x, o, d)), 1)
            if cur and (x - cur[-1] != timedelta(days=1) or cnt + n > PAGE_MAX - 2 or len(cur) >= CHUNK_MAX_DAYS):
                out.append((o, d, cur))
                cur, cnt = [], 0
            cur.append(x)
            cnt += n
        if cur:
            out.append((o, d, cur))
    out.sort(key=lambda g: min(order[(x.isoformat(), g[0], g[1])] for x in g[2]))
    return out


def fetch_many(keys, deadline: float | None = None, full: bool = False) -> dict[tuple[str, str, str], dict | None]:
    """keys: (day_iso, origin, dest) の列 (先頭ほど優先) → {key: {便番号: rec} | None(未取得)}.

    deadline (秒) を過ぎたら途中で返す。取れた分はキャッシュに残るので、次の検索は続きから。
    """
    keys = list(dict.fromkeys(keys))
    end = time.time() + (deadline if deadline is not None else 600)
    need = None
    for _ in range(3):                   # 一時的な失敗は残り時間のあいだ取り直す
        before, need = need if _ else None, [k for k in keys if not cached(k, full)[0]]
        if not need or time.time() >= end - 1 or (before is not None and len(need) == len(before)):
            break                        # 全部取れた・時間切れ・1件も進まない (サービス停止中)
        ex = ThreadPoolExecutor(max_workers=MAX_PARALLEL)
        futs = [ex.submit(_fetch_group, o, d, days, full) for o, d, days in _groups(need)]
        wait(futs, timeout=max(end - time.time(), 0.1))
        ex.shutdown(wait=False, cancel_futures=True)
    return {k: cached(k)[1] for k in keys}


def _to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def match_flight(fl: dict | None, flight_no: str, tt_dep: str):
    """駅探の1便を取得結果と突合 → (rec | None, status).

    status: ok (便名一致) / partner (提携便を時刻で一致) / notlisted (掲載なし) /
            more (15件の打ち切りで未確認) / unknown (取得失敗)
    """
    if fl is None:
        return None, "unknown"
    m = re.match(r"[A-Z]+", str(flight_no))
    prefix = m.group(0) if m else "JAL"
    n = fno_key(flight_no)
    for c in PREFIX_TO_CODES.get(prefix, ("JL",)):
        rec = fl.get(f"{c}{n}")
        if rec:
            return rec, "ok"
    t = _to_min(tt_dep)
    best = None
    for k, rec in fl.items():
        if k[:2] in PARTNER_CODES and rec.get("dep"):
            diff = abs(_to_min(rec["dep"]) - t)
            if diff <= PARTNER_TOLERANCE_MIN and (best is None or diff < best[0]):
                best = (diff, rec)
    if best:
        return best[1], "partner"
    return None, ("more" if TRUNC in fl else "notlisted")
