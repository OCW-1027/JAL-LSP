"""Google Flights から JAL グループ便の「最新時刻」と「参考最安運賃」を取得する。

- JAL サイトには一切アクセスしない。
- 1区間 (日付・出発・到着) = 1クエリ。Google の結果は「おすすめ」「その他」の2リストに
  分かれているため両方を読む (fast-flights 標準パーサーは片方しか読まない)。
- 便名 (数字部分) で駅探の時刻表と突き合わせるので、取り違えがない。
- プロセス内 TTL キャッシュ (全ユーザー共有) で Google への問い合わせを最小化。
"""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

try:
    import fast_flights as ff
    from fast_flights.fetcher import fetch_flights_html
    from selectolax.lexbor import LexborHTMLParser
    AVAILABLE = True
except Exception:  # ライブラリ未導入でもアプリは動く
    ff = None
    AVAILABLE = False

# Google 上のコード: JL=JAL, NU=JTA, JC=JAC, BC=スカイマーク (JTA/SKY コードシェア)
# 提携便 (JAL便名のコードシェア) は Google では運航会社の便名でしか出ない → 時刻で突合
KEEP_CARRIERS = {"JL", "NU", "JC", "XM", "BC", "JH", "MZ", "OC"}
PREFIX_TO_CODES = {"JAL": ("JL", "JC", "NU", "XM"), "JTA": ("NU", "JL"), "SKY": ("BC",), "RAC": ("JL", "NU")}
PARTNER_CODES = ("JH", "MZ", "OC")      # FDA / 天草エアライン / ORC
PARTNER_TOLERANCE_MIN = 15
TTL_SEC = 30 * 60

_cache: dict[tuple[str, str, str], tuple[float, dict | None]] = {}
_lock = threading.Lock()


def fno_key(flight_no: str) -> str:
    """'JAL0605' / 'JL605' / '605' → '605'."""
    m = re.search(r"(\d+)", str(flight_no))
    return str(int(m.group(1))) if m else str(flight_no)


def _hhmm(v) -> str | None:
    if not v:
        return None
    v = list(v) + [None, None]
    return "%02d:%02d" % (v[0] or 0, v[1] or 0)


def _query(day: str, o: str, d: str) -> dict[str, dict]:
    """{'JL605': {carrier, dep, arr, price}, ...}。結果が無い日は {}。"""
    q = ff.create_query(
        flights=[ff.FlightQuery(date=day, from_airport=o, to_airport=d, max_stops=0)],
        trip="one-way", language="ja", currency="JPY")
    html = fetch_flights_html(q)
    node = LexborHTMLParser(html).css_first(r"script.ds\:1")
    if node is None:
        raise RuntimeError("no data script")
    raw = node.text().split("data:", 1)[1].rsplit(",", 1)[0]
    if "errorHasStatus" in raw[-40:]:
        raise RuntimeError("google returned error status")
    data = json.loads(raw)
    out: dict[str, dict] = {}
    for idx in (2, 3):  # 2=おすすめ, 3=その他
        blk = data[idx] if len(data) > idx else None
        if not blk or not blk[0]:
            continue
        for k in blk[0]:
            fl = k[0]
            if not fl or len(fl[2]) != 1:
                continue
            sf = fl[2][0]
            if sf[3] != o or sf[6] != d:
                continue
            info = sf[22] if len(sf) > 22 and sf[22] else None
            if not info:
                continue
            carrier, num = info[0], fno_key(info[1])
            if carrier not in KEEP_CARRIERS:
                continue
            num = f"{carrier}{num}"
            price = k[1][0][1] if k[1] and k[1][0] and len(k[1][0]) > 1 else None
            rec = {"carrier": carrier, "dep": _hhmm(sf[8]), "arr": _hhmm(sf[10]), "price": price}
            cur = out.get(num)
            # 同じ便番号が複数 (運航会社名義と JL 名義など) → 最安を採用
            if cur is None or (price is not None and (cur["price"] is None or price < cur["price"])):
                out[num] = rec
    return out


def route_flights(day: str | date, o: str, d: str, retries: int = 3) -> dict[str, dict] | None:
    """取得失敗は None。"""
    if not AVAILABLE:
        return None
    day = day.isoformat() if isinstance(day, date) else str(day)
    key = (day, o, d)
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < TTL_SEC:
            return hit[1]
    result = None
    for i in range(retries):
        try:
            result = _query(day, o, d)
            break
        except Exception:  # 一時的な失敗が多いので少し待って再試行
            if i < retries - 1:
                time.sleep(0.7 * (i + 1))
    with _lock:
        # 失敗 (None) は 2分だけ覚えて連打を防ぐ
        _cache[key] = (now if result is not None else now - TTL_SEC + 120, result)
    return result


def fetch_many(keys, workers: int = 4, deadline: float | None = None) -> dict[tuple[str, str, str], dict | None]:
    """keys: iterable of (day_iso, origin, dest) → {key: {便番号: rec} | None}.

    deadline (秒) を過ぎても終わらない区間は None (未確認) として返す (画面が固まらないように)。
    """
    from concurrent.futures import wait
    keys = list(dict.fromkeys(keys))
    if not keys:
        return {}
    ex = ThreadPoolExecutor(max_workers=workers)
    futs = {ex.submit(route_flights, *k): k for k in keys}
    done, _ = wait(futs, timeout=deadline)
    out = {k: None for k in keys}
    for f in done:
        try:
            out[futs[f]] = f.result()
        except Exception:
            pass
    ex.shutdown(wait=deadline is None, cancel_futures=True)
    return out


def _to_min(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def match_flight(fl: dict | None, flight_no: str, tt_dep: str):
    """駅探の1便を Google の結果と突合 → (rec | None, status).

    status: ok (便名一致) / partner (提携便を時刻で一致) / notlisted (Google に無い) / unknown (取得失敗)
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
    return None, "notlisted"


def lookup(fmap: dict, day_iso: str, o: str, d: str, flight_no: str, tt_dep: str = "00:00"):
    return match_flight(fmap.get((day_iso, o, d)), flight_no, tt_dep)
